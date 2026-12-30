"""Offline migration into a fresh directory. No partial database is published."""

import json
import tempfile
from pathlib import Path

from .archive import audit, stage
from .backup import restore, validate_db
from .graph_index import build as build_graph
from .legacy import migrate
from .profiles import import_profiles
from .projection import capture_mapping, rebuild
from .protocol import SCHEMA
from .retrieval import build_index
from .storage import connect
from .vectors import publish


def convert(file, space, destination, password=None, expected=None):
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        folder = Path(tmp)
        source = folder / "old" / space
        if not space.isascii() or not space.replace("-", "").replace("_", "").isalnum():
            raise ValueError("invalid space id")
        source.parent.mkdir()
        info = restore(file, source, space, password, expected)
        if info["mode"] != "full" or info["database"] or not info["messages"]:
            raise ValueError("Expected complete Node space backup with messages")
        target = folder / "new"
        report = build_space(source, target, {"backup": info})
        if destination.exists():
            raise FileExistsError(destination)
        target.rename(destination)
        return report


def build_space(source, target, initial=None):
    report = dict(initial or {})
    space = source.name
    target.mkdir()
    db = target / "memory.sqlite"
    migrate(source, db)
    stage(source, db)
    report["profiles"] = import_profiles(source, db)
    root = source / "legacy/data/memory-vec"
    if (root / "normalizer/entities.json").is_file():
        report["projection"] = rebuild(db, capture_mapping(source, db))
    elif any(
        (root / f).is_file()
        for f in (
            "facts/slots.jsonl",
            "consolidate/events.jsonl",
            "manual/revisions.jsonl",
        )
    ):
        raise ValueError("Missing entity mapping for archived memory")
    if (root / "vector-active.json").is_file():
        report["vectors"] = publish(source, db)
    with connect(db, space) as con:
        con.executescript(SCHEMA)
        build_index(con)
        report["graph"] = build_graph(con)
        report["streams"] = audit(con)
        report["messages"] = con.execute("SELECT count(*) FROM messages").fetchone()[0]
        if report["messages"] != report["streams"].get("journals/messages"):
            raise ValueError("Message count mismatch")
    validate_db(db, space)
    (target / "migration.json").write_text(
        json.dumps(report, indent=2), encoding="utf8"
    )
    return report
