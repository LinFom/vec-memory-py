"""Import identity and private state once, retaining an immutable copy for auditing."""

import hashlib
import json

from .protocol import SCHEMA
from .state import normalize_slot, timestamp
from .storage import connect


def import_profiles(source, target):
    files = [
        source / "input/entities.json",
        source / "working-state.json",
        *sorted((source / "role-memory").glob("lessons-*.json")),
    ]
    with connect(target, source.name) as db, db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS originals(path TEXT PRIMARY KEY,checksum TEXT,raw BLOB)"
        )
        for f in files:
            if not f.is_file():
                continue
            rel = f.relative_to(source).as_posix()
            raw = f.read_bytes()
            checksum = hashlib.sha256(raw).hexdigest()
            old = db.execute(
                "SELECT checksum FROM originals WHERE path=?", (rel,)
            ).fetchone()
            if old:
                if old[0] != checksum:
                    raise ValueError("Profile snapshot changed")
                continue
            data = json.loads(raw)
            if rel == "input/entities.json":
                db.executemany(
                    "INSERT INTO entities VALUES(?,?)",
                    [(r["id"], json.dumps(r)) for r in data],
                )
            elif rel == "working-state.json":
                for row in data["slots"]:
                    normalize_slot(row, timestamp())
                db.execute(
                    "INSERT INTO documents VALUES('working-state',?)",
                    (json.dumps(data),),
                )
            else:
                result = lessons_insert(db, f.stem, data)
                if result != data["revision"]:
                    raise ValueError("Invalid lesson revision")
            db.execute("INSERT INTO originals VALUES(?,?,?)", (rel, checksum, raw))
        return {
            "entities": db.execute("SELECT count(*) FROM entities").fetchone()[0],
            "documents": db.execute("SELECT count(*) FROM documents").fetchone()[0],
            "lessons": db.execute("SELECT count(*) FROM lessons").fetchone()[0],
        }


def lessons_insert(db, key, data):
    from .state import revision, validate_lessons

    rows = data["rows"]
    validate_lessons(key, rows)
    rev = revision(rows)
    db.execute(
        "INSERT INTO lessons VALUES(?,?,?,?)", (key, rev, len(rows), json.dumps(rows))
    )
    return rev
