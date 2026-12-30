import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse

from vec_memory.retrieval import search

from . import (
    continuity,
    coverage,
    diagnostics,
    experiences,
    graph,
    names,
    people,
    recent,
    reflection,
    subjects,
    work,
)
from .cognition import lifespan_for
from .maintenance import Maintenance, install
from .messages import ingest, scope
from .observations import observe
from .protocol import SCHEMA, adopt, entity, recall, remember
from .state import ProtocolError, lessons, working_state
from .storage import connect, digest
from .vectors import VectorIndex
from .workspace import READ, workspace


def create_app(
    file: Path,
    space: str,
    token: str,
    encoder=None,
    *,
    background=True,
    admin_token=None,
    provider=None,
    scene_culture=False,
    reminder_timezone=None,
    backup_folder=None,
    owner=None,
    inject_enabled=True,
    remember_enabled=True,
):
    if not token or not space:
        raise ValueError("space and token required")
    with connect(file, space) as db:
        db.executescript(SCHEMA)
        index = VectorIndex(file, space, db)
    principal = digest([space, token])
    reminder_zone = ZoneInfo(
        reminder_timezone or os.getenv("VEC_REMINDER_TIMEZONE", "UTC")
    )
    gate = Maintenance()
    if admin_token and admin_token == token:
        raise ValueError("Use separate administrator and space tokens")
    workers = lifespan_for(file, space, background, gate, encoder, provider)

    @asynccontextmanager
    async def lifespan(app):
        nonlocal index
        if index is None:
            with connect(file, space, readonly=True) as db:
                index = VectorIndex(file, space, db)
        try:
            async with workers(app):
                yield
        finally:
            # Release numpy's file mapping even while FastAPI still owns route closures.
            index = None

    app = FastAPI(
        lifespan=lifespan,
        title="vec-memory-py · development",
    )
    prefix = "/api/v1/spaces/{sid}"

    def authorize(sid: str, authorization: str = Header("")):
        if not (
            secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode())
            or (
                owner
                and admin_token
                and secrets.compare_digest(
                    authorization.encode(), ("Bearer " + admin_token).encode()
                )
            )
        ):
            raise HTTPException(401, "invalid token")
        if sid != space:
            raise HTTPException(403, "wrong space")

    auth = [Depends(authorize)]

    @app.exception_handler(sqlite3.Error)
    async def unavailable(request, exc):
        return JSONResponse(
            {"ok": False, "code": "STORAGE_UNAVAILABLE"}, status_code=503
        )

    public_routes(app, bool(admin_token), backup_folder is not None)

    @app.exception_handler(ProtocolError)
    async def protocol_error(request, exc):
        return JSONResponse(
            {"ok": False, "error": {"code": exc.code, "message": exc.message}},
            status_code=exc.status,
        )

    def invoke(fn, *args, readonly=False):
        with connect(file, space, readonly=readonly) as db:
            try:
                result = fn(db, *args)
            except ValueError as e:
                raise ProtocolError("INVALID_ARGUMENT", "Invalid input") from e
            return Response(
                json.dumps({"ok": True, **result}), media_type="application/json"
            )

    @app.post(prefix + "/coverage", dependencies=auth)
    def coverage_report(body: dict):
        return invoke(coverage.inspect, body, readonly=True)

    @app.get(prefix + "/status", dependencies=auth)
    def status():
        with connect(file, space, readonly=True) as db:
            db.execute("BEGIN")
            n = db.execute("SELECT count(*) FROM messages").fetchone()[0]
            indexed = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='message_fts'"
                ).fetchone()
            )
            count = (
                db.execute(
                    "SELECT count(*) FROM recent_vectors WHERE encoding=? AND vector IS NOT NULL",
                    (encoder.encoding,),
                ).fetchone()[0]
                if encoder
                else 0
            )
            return {
                "ok": True,
                "messages": n,
                "entities": db.execute("SELECT count(*) FROM entities").fetchone()[0],
                "background": {
                    "enabled": background,
                    "pending": db.execute(
                        "SELECT count(*) FROM jobs WHERE state='pending'"
                    ).fetchone()[0],
                },
                "embeddingConfigured": encoder is not None,
                "llmConfigured": provider is not None,
                "canRebuildHistoryIndex": False,
                "historyIndex": {
                    "sourceRows": n,
                    "format": "sqlite",
                    "encoding": "utf-8",
                    "fts": indexed,
                },
                "recentMemory": {"records": len(recent.state(db)[0]), "indexed": count},
            }

    @app.get(prefix + "/recent-memory/retired")
    def retired(sid: str, authorization: str = Header("")):
        if (
            sid != space
            or not admin_token
            or not secrets.compare_digest(
                authorization.encode(), ("Bearer " + admin_token).encode()
            )
        ):
            raise HTTPException(403, "Administrator credential required")
        return invoke(recent.retired, readonly=True)

    @app.get(prefix + "/readiness", dependencies=auth)
    def readiness():
        with connect(file, space, readonly=True) as db:
            db.execute("SELECT id FROM messages LIMIT 1")
        return {"ok": True, "ready": True, "messageJournal": "ready"}

    @app.put(prefix + "/entities/{key}", dependencies=auth)
    def put_entity(key: str, body: dict):
        return invoke(entity, key, body)

    @app.post(prefix + "/entity-names", dependencies=auth)
    def entity_names(body: dict):
        return invoke(
            names.manage,
            body,
            readonly=body.get("action") == "list" or body.get("dryRun") is True,
        )

    def register_continuity(stream):
        def save_record(body: dict):
            return invoke(continuity.write, stream, body)

        def query_records(body: dict):
            return invoke(continuity.query, stream, body, readonly=True)

        for suffix, fn in (("", save_record), ("/query", query_records)):
            app.add_api_route(
                prefix + "/" + stream + suffix,
                fn,
                methods=["POST"],
                dependencies=auth,
                name=stream + suffix,
            )

    for stream in (
        continuity.TIME,
        continuity.ROLE,
        continuity.TASK,
        experiences.STREAM,
    ):
        register_continuity(stream)

    @app.post(prefix + "/discoveries", dependencies=auth)
    def discover(body: dict):
        return invoke(subjects.write, body)

    @app.get(prefix + "/subjects", dependencies=auth)
    def subject_list(scopeKind: str, scopeId: str, q: str = ""):
        return invoke(
            subjects.read, {"kind": scopeKind, "id": scopeId}, None, q, readonly=True
        )

    @app.get(prefix + "/subjects/{subject_id}", dependencies=auth)
    def subject_detail(subject_id: str, scopeKind: str, scopeId: str):
        return invoke(
            subjects.read, {"kind": scopeKind, "id": scopeId}, subject_id, readonly=True
        )

    @app.post(prefix + "/subjects/{subject_id}/revisions", dependencies=auth)
    def subject_revision(subject_id: str, body: dict):
        return invoke(subjects.write, body, subject_id)

    def access(sid: str, authorization: str = Header("")):
        admin = bool(
            admin_token
            and secrets.compare_digest(
                authorization.encode(), ("Bearer " + admin_token).encode()
            )
        )
        if not admin:
            authorize(sid, authorization)
        elif sid != space:
            raise HTTPException(403, "wrong space")
        return admin

    @app.post(prefix + "/relation-backfill")
    def backfill(body: dict, admin: bool = Depends(access)):
        return invoke(
            reflection.backfill,
            body,
            admin,
            provider is not None and background,
            readonly=body.get("action") == "preview",
        )

    @app.post(prefix + "/jobs")
    def create_job(body: dict, admin: bool = Depends(access)):
        return invoke(work.submit, body, background, provider, encoder)

    @app.get(prefix + "/jobs")
    def jobs(admin: bool = Depends(access)):
        with connect(file, space, readonly=True) as db:
            return {
                "ok": True,
                "jobs": [
                    work.describe(db, r[0])
                    for r in db.execute(
                        """SELECT id,created FROM analysis_jobs WHERE kind!='consolidate' UNION ALL SELECT id,created FROM work ORDER BY created DESC"""
                    )
                ],
            }

    @app.get(prefix + "/jobs/{job_id}")
    def job(job_id: str, admin: bool = Depends(access)):
        with connect(file, space, readonly=True) as db:
            return {"ok": True, "job": work.describe(db, job_id)}

    @app.post(prefix + "/graph")
    def relationships(body: dict, admin: bool = Depends(access)):
        return invoke(graph.project, body, admin, space, readonly=True)

    @app.post(prefix + "/graph-evidence")
    def graph_evidence(body: dict, admin: bool = Depends(access)):
        return invoke(graph.evidence, body, admin, readonly=True)

    @app.post(prefix + "/graph-memories")
    def graph_memories(body: dict, admin: bool = Depends(access)):
        return invoke(graph.memories, body, admin, readonly=True)

    @app.post(prefix + "/relationships")
    def relationship(body: dict, admin: bool = Depends(access)):
        return invoke(
            graph.edit, body, admin, graph.REL, readonly=body.get("action") == "preview"
        )

    @app.post(prefix + "/graph-identity")
    def verify_identity(body: dict, admin: bool = Depends(access)):
        return invoke(graph.edit, body, admin, graph.PROOF)

    @app.post(prefix + "/people")
    def person(body: dict, admin: bool = Depends(access)):
        return invoke(
            people.people, body, admin, readonly=body.get("action") != "revision"
        )

    @app.post(prefix + "/workspace")
    def scenes(body: dict, admin: bool = Depends(access)):
        return invoke(workspace, body, admin, readonly=body.get("action") in READ)

    @app.post(prefix + "/role-memory", dependencies=auth)
    def role(body: dict):
        return invoke(lessons, body, readonly=body.get("action") != "replace")

    @app.post(prefix + "/working-state", dependencies=auth)
    def working(body: dict):
        return invoke(working_state, body)

    @app.post(prefix + "/recent-memory", dependencies=auth)
    def recent_save(body: dict):
        return invoke(recent.write, body)

    @app.post(prefix + "/recent-memory/query", dependencies=auth)
    def recent_query(body: dict):
        return invoke(recent.query, body, encoder, readonly=True)

    @app.post(prefix + "/recent-memory/source", dependencies=auth)
    def recent_source(body: dict):
        return invoke(recent.source, body)

    @app.post(prefix + "/memories", dependencies=auth)
    def save(body: dict):
        if not remember_enabled:
            raise ProtocolError("DISABLED", "Direct memory writing is disabled", 403)
        return invoke(remember, body)

    @app.post(prefix + "/observations", dependencies=auth)
    def post_observation(body: dict):
        return invoke(observe, body)

    @app.post(prefix + "/recall", dependencies=auth)
    def query(body: dict):
        if body.get("purpose") == "automatic" and not inject_enabled:
            return {
                "ok": True,
                "items": [],
                "block": "",
                "receiptId": None,
                "sources": [space],
                "actualMode": {},
                "degraded": {},
            }
        return invoke(
            recall,
            space,
            principal,
            body,
            index,
            encoder,
            scene_culture,
            readonly=bool(body.get("preview") or "observations" in body),
        )

    @app.post(prefix + "/adoptions", dependencies=auth)
    def adoption(body: dict):
        return invoke(adopt, principal, body)

    @app.post(prefix + "/messages", dependencies=auth)
    def post(body: dict):
        items = body.get("messages")
        if not isinstance(items, list) or len(items) > 500:
            raise HTTPException(400, "expected at most 500 messages")
        with connect(file, space) as db:
            result = ingest(db, items, reminder_zone)
            if getattr(encoder, "local_vl", False) and "message" in encoder.index_kinds:
                result["localImageUpload"] = True
            return result

    @app.post(prefix + "/messages/image", dependencies=auth)
    def attach_image(body: dict):
        from .local_vl import attach

        if (
            not getattr(encoder, "local_vl", False)
            or "message" not in encoder.index_kinds
        ):
            raise HTTPException(409, "local image indexing disabled")
        return invoke(attach, encoder, body)

    @app.post(prefix + "/messages/image/read", dependencies=auth)
    def read_image(body: dict):
        if not getattr(encoder, "local_vl", False):
            raise HTTPException(409, "local images disabled")
        keys = ("messageId", "conversationId", "imageSha256")
        if not all(isinstance(body.get(key), str) for key in keys):
            raise HTTPException(400, "invalid image reference")
        with connect(file, space, readonly=True) as db:
            row = db.execute(
                """SELECT i.data FROM message_images i JOIN messages m ON m.id=i.id
                WHERE i.id=? AND m.conversation=? AND i.sha=?""",
                tuple(body[key] for key in keys),
            ).fetchone()
        if not row:
            raise HTTPException(404, "image not found")
        return Response(
            row[0],
            media_type="application/octet-stream",
            headers={"Cache-Control": "no-store"},
        )

    @app.get(prefix + "/doctor", dependencies=auth)
    def inspect():
        with connect(file, space, readonly=True) as db:
            return diagnostics.report(db, space, index, encoder, background, provider)

    @app.post(prefix + "/doctor/preview", dependencies=auth)
    def preview(body: dict):
        return invoke(
            recall,
            space,
            principal,
            {**body, "preview": True, "debug": True},
            index,
            None,
            scene_culture,
            readonly=True,
        )

    @app.post(prefix + "/history-search", dependencies=auth)
    def history(body: dict):
        if body.get("sharedSpaceIds"):
            raise HTTPException(403, "sharing disabled")
        try:
            s = scope(body.get("scope"))
        except ValueError:
            raise HTTPException(400, "invalid scope")
        q = body.get("query")
        if not isinstance(q, str) or not q.strip():
            raise HTTPException(400, "query required")
        with connect(file, space, readonly=True) as db:
            return Response(
                json.dumps(
                    {"items": search(db, s["kind"], s["id"], q)}, ensure_ascii=True
                ),
                media_type="application/json",
            )

    app.state.gate = gate
    if admin_token:

        def activate(new_index):
            nonlocal index
            index = new_index

        install(app, file, space, admin_token, gate, activate, backup_folder, owner)
    return app


def public_routes(app, backups, managed=False, embed_origins=()):
    import re
    from urllib.parse import urlsplit

    for origin in embed_origins:
        if (
            not re.fullmatch(
                r"https?://(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::[0-9]{1,5})?",
                origin,
            )
            or urlsplit(origin).port == 0
        ):
            raise ValueError("Invalid console origin")
    ancestors = " ".join(embed_origins) or "'none'"

    @app.get("/standalone.html", include_in_schema=False)
    @app.get("/", include_in_schema=False)
    def console():
        return Response(
            Path(__file__).with_name("console.html").read_bytes(),
            media_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors "
                + ancestors,
            },
        )

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "vec-memory", "protocolVersion": 1}

    @app.get("/api/v1/version")
    def version():
        return {
            "ok": True,
            "protocolVersion": 1,
            "implementationVersion": "0.1.0",
            "implementation": "vec-memory-py",
            "capabilities": [
                *(["backups"] if backups else []),
                *(["spaces"] if managed else []),
                "subjects",
                "discoveries",
                "subject-revisions",
                "relation-backfill",
                "jobs",
                "relationship-graph",
                "relationship-revisions",
                "person-revisions",
                "account-links",
                "scenes",
                "experience-memory",
                continuity.TIME,
                continuity.ROLE,
                continuity.TASK,
                "messages",
                "entities",
                "memories",
                "natural-recall",
                "contextual-recall",
                "recall",
                "adoptions",
                "observations",
                "recent-memory",
                "space-readiness",
                "role-memory",
                "working-state",
            ],
        }
