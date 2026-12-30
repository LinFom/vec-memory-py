"""Offline importer for immutable DurableLog v1 input snapshots."""

import hashlib
import json

from .storage import connect, digest, insert_message


def checksum(file):
    with file.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def verify(row, n, prev):
    h = row.pop("hash")
    if (
        row["version"] != 1
        or row["seq"] != n
        or row["previous"] != prev
        or not isinstance(row["operationId"], str)
        or not row["operationId"]
        or not isinstance(row["fingerprint"], str)
        or row["result"]["ok"] is not True
        or digest(row) != h
    ):
        raise ValueError("invalid journal chain")
    return h


def stream_name(file):
    return "legacy-subjects" if file.parent.name == "subjects" else file.stem


def load(db, file, batch):
    name = stream_name(file)
    last = db.execute(
        "SELECT seq,digest FROM journals WHERE stream=? ORDER BY seq DESC LIMIT 1",
        (name,),
    ).fetchone()
    start, prev = last or (0, "")
    with file.open("rb") as src:
        for n, raw in enumerate(src, 1):
            if n <= start:
                continue
            try:
                row = json.loads(raw)
                prev = verify(row, n, prev)
                db.execute(
                    "INSERT INTO journals VALUES(?,?,?,?,?,?)",
                    (name, n, row["operationId"], row["fingerprint"], prev, raw),
                )
                if name == "messages":
                    m = row["data"]["message"]
                    if row["operationId"] != digest(m["messageId"]) or row[
                        "fingerprint"
                    ] != digest(m):
                        raise ValueError("message fingerprint")
                    insert_message(db, m, row["fingerprint"], n)
            except Exception as e:
                raise ValueError(f"{name} line {n}: {type(e).__name__}") from e
            if n % batch == 0:
                db.commit()
    db.commit()


def migrate(source, target, batch=5000):
    files = sorted((source / "input").glob("*.jsonl"))
    notes = source / "role-notes.jsonl"
    if notes.is_file():
        if any(f.stem == "role-notes" for f in files):
            raise ValueError("Ambiguous role notes")
        files.append(notes)
    if not any(f.stem == "messages" for f in files):
        raise ValueError("missing input/messages.jsonl")
    subjects = source / "legacy/data/memory-vec/subjects/transactions.jsonl"
    if subjects.is_file():
        files.append(subjects)
    checks = {stream_name(f): checksum(f) for f in files}
    if len(checks) != len(files):
        raise ValueError("Duplicate journal name")
    with connect(target, source.name, init=True) as db:
        old = dict(db.execute("SELECT stream,checksum FROM snapshots"))
        if old and checks != old:
            raise ValueError("snapshot changed, use a fresh target")
        if not old:
            with db:
                if db.execute("SELECT 1 FROM messages").fetchone():
                    raise ValueError("nonempty target")
                db.executemany("INSERT INTO snapshots VALUES(?,?,0)", checks.items())
        for f in files:
            if db.execute(
                "SELECT complete FROM snapshots WHERE stream=?", (stream_name(f),)
            ).fetchone()[0]:
                continue
            with db:
                load(db, f, batch)
                if checksum(f) != checks[stream_name(f)]:
                    raise ValueError("source changed")
                db.execute(
                    "UPDATE snapshots SET complete=1 WHERE stream=?", (stream_name(f),)
                )
            print(
                source.name,
                stream_name(f),
                db.execute(
                    "SELECT max(seq) FROM journals WHERE stream=?", (stream_name(f),)
                ).fetchone()[0],
                flush=True,
            )
