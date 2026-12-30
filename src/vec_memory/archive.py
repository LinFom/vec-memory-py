"""Lossless staging of legacy data. Raw records never feed live recall."""

import hashlib
import json

from .coverage import import_state
from .legacy import checksum, verify
from .storage import connect

ROOT = "legacy/data/memory-vec/"
FILES = {
    "events": (ROOT + "consolidate/events.jsonl", "id"),
    "slots": (ROOT + "facts/slots.jsonl", "key"),
    "revisions": (ROOT + "manual/revisions.jsonl", "operationId"),
    "evidence": ("imported-source/memory/evidence.jsonl", "id"),
}


def stage(source, target):
    with connect(target, source.name) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS archive(kind TEXT,line INTEGER,identifier TEXT,raw BLOB,PRIMARY KEY(kind,line))"
        )
        db.execute("CREATE INDEX IF NOT EXISTS lookup ON archive(kind,identifier)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS archive_files(kind TEXT PRIMARY KEY, checksum TEXT)"
        )
        import_state(db, source / ROOT)
        for kind, (path, key) in FILES.items():
            file = source / path
            if not file.is_file():
                continue
            expected = checksum(file)
            old = db.execute(
                "SELECT checksum FROM archive_files WHERE kind=?", (kind,)
            ).fetchone()
            if old:
                if old[0] != expected:
                    raise ValueError(f"{kind} source changed")
                continue
            prev = ""
            seen = set()
            h = hashlib.sha256()
            with file.open("rb") as stream:
                for n, line in enumerate(stream, 1):
                    h.update(line)
                    row = json.loads(line)
                    if kind == "revisions":
                        prev = verify(row, n, prev)
                        if row[key] in seen:
                            raise ValueError(f"duplicate revision at {n}")
                        seen.add(row[key])
                    db.execute(
                        "INSERT INTO archive VALUES(?,?,?,?)",
                        (kind, n, row.get(key), line),
                    )
            if h.hexdigest() != expected:
                raise ValueError(f"{kind} changed during import")
            db.execute("INSERT INTO archive_files VALUES(?,?)", (kind, expected))


def audit(db):
    """Recompute file digests from ordered SQLite rows without exposing their contents."""
    totals = {}
    prefixes = (
        dict(db.execute("SELECT stream,last_seq FROM frozen_prefix"))
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='frozen_prefix'"
        ).fetchone()
        else {}
    )
    for table, index, meta, label in [
        ("journals", "seq", "snapshots", "stream"),
        ("archive", "line", "archive_files", "kind"),
    ]:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (meta,)
        ).fetchone():
            continue
        for kind, expected in db.execute(f"SELECT {label},checksum FROM {meta}"):
            h = hashlib.sha256()
            count = 0
            end = prefixes.get(kind) if table == "journals" else None
            if end is not None:
                previous = ""
                for n, (raw,) in enumerate(
                    db.execute(
                        "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (kind,)
                    ),
                    1,
                ):
                    previous = verify(json.loads(raw), n, previous)
                    if n <= end:
                        h.update(raw)
                        count += 1
                if count != end or h.hexdigest() != expected:
                    raise ValueError(f"{kind} byte mismatch")
                totals[f"journals/{kind}"] = count
                continue
            for (line,) in db.execute(
                f"SELECT raw FROM {table} WHERE {label}=? ORDER BY {index}", (kind,)
            ):
                h.update(line)
                count += 1
            if h.hexdigest() != expected:
                raise ValueError(f"{kind} byte mismatch")
            totals[f"{table}/{kind}"] = count
    for stream, end in prefixes.items():
        if f"journals/{stream}" in totals:
            continue
        if end:
            raise ValueError("Missing original stream manifest")
        prev = ""
        count = 0
        for count, (raw,) in enumerate(
            db.execute(
                "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (stream,)
            ),
            1,
        ):
            prev = verify(json.loads(raw), count, prev)
        totals[f"journals/{stream}"] = count
    return totals


def trace(db, stream, identifier):
    """Local inspection of original records only. Never treats an old fact as current."""
    if stream == "messages":
        row = db.execute(
            """SELECT m.payload,j.raw FROM messages m LEFT JOIN journals j
          ON j.stream='messages' AND j.seq=m.seq WHERE m.id=?""",
            (identifier,),
        ).fetchone()
        if not row:
            return []
        return [json.loads(row[0]) if row[0] else json.loads(row[1])["data"]["message"]]
    if stream in FILES:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='archive'"
        ).fetchone():
            return []
        records = db.execute(
            "SELECT line,raw FROM archive WHERE kind=? AND identifier=?",
            (stream, identifier),
        )
        # SQLite otherwise scans every record of this kind to satisfy ORDER BY.
        return [json.loads(raw) for _, raw in sorted(records)]
    else:
        records = db.execute(
            "SELECT raw FROM journals WHERE stream=? AND operation=?",
            (stream, identifier),
        )
    return [json.loads(raw) for (raw,) in records]
