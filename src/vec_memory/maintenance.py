"""Single-process maintenance for the space owned by this service."""

import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse

from .backup import backup, read_archive, restore
from .legacy import checksum
from .storage import connect
from .vectors import VectorIndex, matrix_path

PREFIX = "/api/v1/admin/backups"


class Maintenance:
    def __init__(self):
        self.lock = threading.Condition()
        self.active = 0
        self.paused = False
        self.tasks = threading.Lock()
        self.status = {"active": False, "percent": None}

    @contextmanager
    def use(self):
        with self.lock:
            available = not self.paused
            if available:
                self.active += 1
        try:
            yield available
        finally:
            if available:
                with self.lock:
                    self.active -= 1
                    self.lock.notify_all()

    @contextmanager
    def exclusive(self):
        with self.lock:
            self.paused = True
        try:
            with self.lock:
                if not self.lock.wait_for(lambda: self.active == 0, timeout=60):
                    raise HTTPException(503, "Space still serving requests")
            yield
        finally:
            with self.lock:
                self.paused = False

    @contextmanager
    def task(self, action):
        if not self.tasks.acquire(blocking=False):
            raise HTTPException(409, "Another backup operation is active")
        started = time.monotonic()
        self.status = {
            "active": True,
            "action": action,
            "phase": "start",
            "percent": None,
        }

        def update(phase, done, total):
            self.status = {
                "active": True,
                "action": action,
                "phase": phase,
                "done": done,
                "total": total,
                "percent": round(done * 100 / total, 1) if total else None,
                "elapsedMs": round(1000 * (time.monotonic() - started)),
            }

        try:
            yield update
            self.status = {
                "active": False,
                "action": action,
                "phase": "complete",
                "percent": 100,
            }
        except Exception as e:
            self.status = {
                "active": False,
                "action": action,
                "phase": "failed",
                "error": type(e).__name__,
            }
            if isinstance(e, (ValueError, OSError)):
                raise HTTPException(
                    400, "Backup validation or file operation failed"
                ) from e
            raise
        finally:
            self.tasks.release()


def preserve_roles(file, space, snapshot):
    # A backup without private notes must not erase live private documents.
    with connect(file, space, readonly=True) as live, snapshot:
        for table in ("lessons", "documents"):
            rows = live.execute(f"SELECT * FROM {table}")
            marks = ",".join("?" for _ in rows.description)
            snapshot.executemany(
                f"INSERT OR REPLACE INTO {table} VALUES({marks})", rows
            )
        if live.execute(
            "SELECT 1 FROM sqlite_master WHERE name='originals'"
        ).fetchone():
            snapshot.execute(
                "CREATE TABLE IF NOT EXISTS originals(path TEXT PRIMARY KEY,checksum TEXT,raw BLOB)"
            )
            snapshot.executemany(
                "INSERT OR REPLACE INTO originals VALUES(?,?,?)",
                live.execute(
                    "SELECT * FROM originals WHERE path LIKE 'role-memory/%' OR path='working-state.json'"
                ),
            )
        if live.execute(
            "SELECT 1 FROM sqlite_master WHERE name='frozen_prefix'"
        ).fetchone():
            snapshot.execute(
                "CREATE TABLE IF NOT EXISTS frozen_prefix(stream TEXT PRIMARY KEY,last_seq INTEGER)"
            )
            snapshot.executemany(
                "INSERT OR REPLACE INTO frozen_prefix VALUES(?,?)",
                live.execute("SELECT * FROM frozen_prefix WHERE stream='role-notes'"),
            )
        for table in ("journals", "snapshots"):
            rows = live.execute(f"SELECT * FROM {table} WHERE stream='role-notes'")
            marks = ",".join("?" for _ in rows.description)
            snapshot.executemany(
                f"INSERT OR REPLACE INTO {table} VALUES({marks})", rows
            )


def install(app, file, space, secret, gate, activate, backup_folder=None, owner=None):
    def admin(authorization: str = Header("")):
        if not secrets.compare_digest(
            authorization.encode(), ("Bearer " + secret).encode()
        ):
            raise HTTPException(403, "Administrator credential required")

    @app.middleware("http")
    async def isolate(request, call_next):
        if not request.url.path.startswith("/api/v1/spaces/"):
            return await call_next(request)
        with gate.use() as available:
            if not available:
                return JSONResponse(
                    {"ok": False, "code": "SPACE_RESTORING"}, status_code=503
                )
            return await call_next(request)

    router = APIRouter(prefix=PREFIX, dependencies=[Depends(admin)])
    folder = backup_folder or file.parent / (file.name + ".backups")

    def locate(key):
        f = folder / (str(key) + ".vmb")
        if not f.is_file() or f.is_symlink():
            raise HTTPException(404, "Unknown backup")
        return f

    @router.get("/progress")
    def status():
        return {"ok": True, **gate.status}

    @router.post("")
    def create(body: dict):
        if body.get("spaceId") != space or "uploadPath" in body:
            raise HTTPException(400, "Expected local space backup")
        bid = str(uuid.uuid4())
        with gate.task("create") as progress:
            folder.mkdir(exist_ok=True)
            backup(
                file,
                space,
                folder / (bid + ".vmb"),
                body.get("password"),
                mode=body.get("mode", "evidence"),
                include_roles=body.get("includeRoleNotes") is True,
                progress=progress,
            )
        return {"ok": True, "backupId": bid, "download": PREFIX + "/" + bid}

    @router.get("/{bid}")
    def download(bid: uuid.UUID):
        return FileResponse(locate(bid), filename=str(bid) + ".vmb")

    @router.post("/{bid}/preview")
    def preview(bid: uuid.UUID, body: dict):
        with gate.task("inspect"):
            r = read_archive(locate(bid), body.get("password"))
            if r["space"] != space:
                raise HTTPException(403, "Space mismatch")
            return {
                "ok": True,
                "kind": r["kind"],
                "files": r["entries"],
                "totalBytes": r["bytes"],
                "checksum": r["checksum"],
                "sourceSpaceId": space,
                "mode": r["mode"],
                "evidenceOnly": r["mode"] == "evidence",
                "excluded": r["excluded"],
                "automaticTasksSuspendedOnRestore": False,
            }

    @router.post("/{bid}/restore")
    def replace(bid: uuid.UUID, body: dict):
        if (
            body.get("spaceId") != space
            or body.get("owner") != (owner or space)
            or body.get("replace") is not True
        ):
            raise HTTPException(409, "Explicit same-space replacement required")
        if not body.get("expectedChecksum"):
            raise HTTPException(409, "Preview checksum required")
        folder.mkdir(exist_ok=True)
        password = body.get("password")
        with (
            gate.task("restore") as progress,
            tempfile.TemporaryDirectory(dir=folder) as tmp,
        ):
            root = Path(tmp) / "restore"
            archive = locate(bid)
            progress("verify", 0, 0)
            info = restore(archive, root, space, password)
            if info["checksum"] != body["expectedChecksum"]:
                raise HTTPException(409, "Preview checksum changed")
            if not info["database"] or info["mode"] != "full":
                raise HTTPException(409, "Full native snapshot required")
            snap = root / "memory.sqlite"
            with connect(snap, space) as db:
                from .protocol import SCHEMA

                db.executescript(SCHEMA)
                with db:
                    db.execute("DELETE FROM receipts")
                    db.execute("DELETE FROM reminders WHERE delivered IS NULL")
                vectors = VectorIndex(snap, space, db)
                if vectors.info:
                    sha = vectors.info["checksum"]
                    dest = matrix_path(file, sha)
                    if not dest.exists():
                        staged = Path(tmp) / "matrix"
                        shutil.copyfile(matrix_path(snap, sha), staged)
                        staged.rename(dest)
                    if checksum(dest) != sha:
                        raise HTTPException(409, "Vector data mismatch")
                ready = VectorIndex(file, space, db)
                del vectors
                if ready.error not in (None, "not_imported"):
                    raise HTTPException(409, "Vector data not ready")
                with gate.exclusive():
                    progress("rollback", 0, 0)
                    rollback = str(uuid.uuid4())
                    backup(file, space, folder / (rollback + ".vmb"), password)
                    if "role-memory/" in info["excluded"]:
                        preserve_roles(file, space, db)
                    with closing(sqlite3.connect(file)) as target:
                        db.backup(
                            target,
                            pages=2048,
                            progress=lambda status, left, total: progress(
                                "write", total - left, total
                            ),
                        )
                    activate(ready)
            return {
                "ok": True,
                "spaceId": space,
                "rollback": rollback,
                "validated": True,
                "checksum": info["checksum"],
            }

    app.include_router(router)
