"""Single loopback entry point for independent local memory worlds."""

import asyncio
import json
import os
import secrets
import shutil
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import registry, settings
from .api import create_app, public_routes
from .maintenance import PREFIX
from .state import ProtocolError
from .storage import connect


@contextmanager
def exclusive(root):
    """OS-held lock is released even after process termination."""
    file = registry.require_local(root / ".python.lock")
    with file.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Service root already in use") from exc
        yield


def bearer(header):
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value or value.strip() != value:
        raise HTTPException(401, "Credential required")
    return registry.hashed(value)


class Worlds:
    def __init__(self, root, models, background):
        self.root = root.resolve(strict=True)
        self.access = registry.load(self.root)
        self.models = models
        self.background = background
        self.lock = asyncio.Lock()
        self.apps = {}
        self.stack = None

    @asynccontextmanager
    async def lifespan(self, app):
        with exclusive(self.root):
            self.access = registry.load(self.root)
            async with AsyncExitStack() as stack:
                self.stack = stack
                try:
                    for sid in self.access["spaces"]:
                        await self.start(sid)
                    yield
                finally:
                    self.apps.clear()
                    self.stack = None

    def build(self, sid, access):
        folder = registry.locate(self.root, sid)
        file = registry.require_local(folder / "memory.sqlite")
        owner = access["spaces"][sid]["owner"]
        backup = registry.require_local(
            registry.require_local(self.root / "backups") / sid
        )
        config = settings.options(
            registry.require_local(folder / "settings.json"), self.models
        )
        return create_app(
            file,
            sid,
            access["projects"][owner]["tokenHash"],
            background=self.background,
            admin_token=access["adminHash"],
            owner=owner,
            backup_folder=backup,
            **config,
        )

    async def start(self, sid):
        if self.stack is None:
            raise HTTPException(503, "Service is not running")
        app = await run_in_threadpool(self.build, sid, self.access)
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        self.apps[sid] = app

    def authorize(self, header, sid=None):
        digest = bearer(header)
        if secrets.compare_digest(digest, self.access["adminHash"]):
            if sid is not None and sid not in self.access["spaces"]:
                raise HTTPException(404, "Unknown space")
            return True
        pid = next(
            (
                k
                for k, v in self.access["projects"].items()
                if secrets.compare_digest(digest, v["tokenHash"])
            ),
            None,
        )
        if not pid:
            raise HTTPException(401, "Invalid credential")
        if sid is None or self.access["spaces"].get(sid, {}).get("owner") != pid:
            raise HTTPException(403, "Access denied")
        return False


class Dispatch:
    """Forward only authenticated requests. Child credentials never come from clients."""

    def __init__(self, app, worlds):
        self.app = app
        self.worlds = worlds

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        parts = path.split("/")
        backup = path == PREFIX or path.startswith(PREFIX + "/")
        space = path.startswith("/api/v1/spaces/") and len(parts) >= 6
        request = Request(scope, receive)
        if len(request.headers.getlist("authorization")) > 1:
            return await JSONResponse(
                {"ok": False, "detail": "Ambiguous credential"}, status_code=401
            )(scope, receive, send)
        if not backup and (not space or parts[5] == "readers"):
            return await self.app(scope, receive, send)
        w = self.worlds
        try:
            values = request.headers.getlist("authorization")
            if len(values) != 1:
                raise HTTPException(401, "One credential required")
            if backup:
                w.authorize(values[0])
                token = w.access["adminHash"]
                suffix = path[len(PREFIX) :].strip("/")
                if suffix == "progress" and scope["method"] == "GET":
                    status = {sid: a.state.gate.status for sid, a in w.apps.items()}
                    current = next(
                        ({"spaceId": s, **v} for s, v in status.items() if v["active"]),
                        {"active": False, "percent": None},
                    )
                    return await JSONResponse(
                        {"ok": True, **current, "spaces": status}
                    )(scope, receive, send)
                if not suffix:
                    if scope["method"] != "POST":
                        raise HTTPException(405, "POST required")
                    raw = await request.body()
                    body = json.loads(raw)
                    sid = body.get("spaceId") if isinstance(body, dict) else None
                    if not isinstance(sid, str) or sid not in w.apps:
                        raise HTTPException(400, "Expected bound spaceId")
                    original = receive
                    sent = False

                    async def replay():
                        nonlocal sent
                        if not sent:
                            sent = True
                            return {
                                "type": "http.request",
                                "body": raw,
                                "more_body": False,
                            }
                        return await original()

                    receive = replay
                else:
                    bid = str(uuid.UUID(suffix.split("/")[0]))
                    matches = [
                        s
                        for s in w.apps
                        if (w.root / "backups" / s / (bid + ".vmb")).is_file()
                    ]
                    if len(matches) != 1:
                        raise HTTPException(404, "Unknown backup")
                    sid = matches[0]
            else:
                sid = parts[4]
                admin = w.authorize(values[0], sid)
                owner = w.access["spaces"][sid]["owner"]
                token = (
                    w.access["adminHash"]
                    if admin
                    else w.access["projects"][owner]["tokenHash"]
                )
            if sid not in w.apps:
                raise HTTPException(503, "Space unavailable")
            headers = [
                (k, v) for k, v in scope["headers"] if k.lower() != b"authorization"
            ]
            headers.append((b"authorization", ("Bearer " + token).encode()))
        except HTTPException as exc:
            return await JSONResponse(
                {"ok": False, "detail": exc.detail}, status_code=exc.status_code
            )(scope, receive, send)
        except (ValueError, TypeError):
            return await JSONResponse(
                {"ok": False, "detail": "Invalid request"}, status_code=400
            )(scope, receive, send)
        await w.apps[sid]({**scope, "headers": headers}, receive, send)


def create_service(root, *, models=False, background=True, embed_origins=()):
    w = Worlds(root, models, background)
    app = FastAPI(title="vec-memory-py", lifespan=w.lifespan)
    public_routes(app, True, True, embed_origins)
    app.add_middleware(Dispatch, worlds=w)

    @app.exception_handler(ProtocolError)
    async def error(request, exc):
        return JSONResponse(
            {"ok": False, "error": {"code": exc.code, "message": exc.message}},
            status_code=exc.status,
        )

    def admin(authorization: str = Header("")):
        w.authorize(authorization)

    base = "/api/v1/admin"
    auth = [Depends(admin)]

    @app.get(base + "/spaces", dependencies=auth)
    def inventory():
        return {
            "ok": True,
            "spaces": w.access["spaces"],
            "projects": list(w.access["projects"]),
        }

    @app.post(base + "/projects", dependencies=auth)
    async def project(body: dict):
        pid = body.get("projectId")
        async with w.lock:
            w.access, token = await run_in_threadpool(
                registry.add_project, w.root, w.access, pid
            )
        return {"ok": True, "projectId": pid, "token": token}

    @app.post(base + "/spaces", dependencies=auth)
    async def create(body: dict):
        sid = body.get("spaceId")
        async with w.lock:
            if w.stack is None:
                raise HTTPException(503, "Service is not running")
            pending = await run_in_threadpool(
                registry.prepare_space, w.root, w.access, sid, body.get("owner")
            )
            try:
                async with AsyncExitStack() as startup:
                    child = await run_in_threadpool(w.build, sid, pending)
                    await startup.enter_async_context(
                        child.router.lifespan_context(child)
                    )
                    # Publish the binding only after the database and workers are ready.
                    settings.save(w.root / "access.json", pending)
                    w.stack.push_async_callback(startup.pop_all().aclose)
                    w.access, w.apps[sid] = pending, child
            except BaseException:
                shutil.rmtree(registry.locate(w.root, sid))
                raise
        return {"ok": True, "spaceId": sid}

    @app.put(base + "/spaces/{sid}/readers", dependencies=auth)
    @app.put("/api/v1/spaces/{sid}/readers")
    def readers(sid: str, body: dict, authorization: str = Header("")):
        w.authorize(authorization, sid)
        if body.get("projectIds") != []:
            raise ProtocolError(
                "SHARING_DISABLED", "Independent spaces cannot share readers", 403
            )
        return {"ok": True, "spaceId": sid}

    def config(sid):
        if sid not in w.access["spaces"]:
            raise HTTPException(404, "Unknown space")
        return registry.require_local(registry.locate(w.root, sid) / "settings.json")

    @app.get(base + "/spaces/{sid}/settings", dependencies=auth)
    def get_settings(sid: str):
        return {"ok": True, **settings.describe(config(sid)), "modelsEnabled": models}

    @app.put(base + "/spaces/{sid}/settings", dependencies=auth)
    async def change(sid: str, body: dict):
        async with w.lock:
            result = await run_in_threadpool(
                settings.update, config(sid), body.get("patch")
            )
        return {"ok": True, **result}

    original_schema = app.openapi

    def schema():
        if app.openapi_schema is None:
            # Dispatch routes are absent from the root router. Use an isolated
            # template even before the first project is bound.
            with TemporaryDirectory() as directory:
                db = Path(directory) / "schema.sqlite"
                with connect(db, "template", init=True):
                    pass
                template = create_app(
                    db,
                    "template",
                    "placeholder",
                    background=False,
                    admin_token="admin",
                    owner="template",
                )
                child = template.openapi()
                combined = original_schema()
                for path, methods in child["paths"].items():
                    if path.startswith(("/api/v1/spaces/", PREFIX)):
                        combined["paths"][path] = methods
                for kind, definitions in child.get("components", {}).items():
                    combined.setdefault("components", {}).setdefault(kind, {}).update(
                        definitions
                    )
        return app.openapi_schema

    app.openapi = schema
    return app
