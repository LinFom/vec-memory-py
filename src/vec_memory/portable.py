"""Streaming, space-bound evidence bundle transfer. Publish only after validation."""

import hashlib
import json
import re
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from .logical import KINDS, export_logical, restore_logical
from .messages import normalize, string
from .observations import instant, iso, observe
from .protocol import SCHEMA
from .retrieval import build_index
from .state import timestamp
from .storage import connect, digest, insert_message, js_json

MESSAGE = "vec-memory.message"
OBS = "vec-memory.observation"
RECORD = "vec-memory/record@1"
BUNDLE = "vec-memory/bundle@1"
LIMIT = 8 * 1024 * 1024


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


@contextmanager
def staging(destination):
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp) / "new"
        root.mkdir()
        yield root
        if destination.exists():
            raise FileExistsError(destination)
        root.rename(destination)


def stream(db, namespace, include, roles):
    for (
        payload,
        raw,
    ) in db.execute("""SELECT m.payload,j.raw FROM messages m LEFT JOIN journals j
          ON j.stream='messages' AND j.seq=m.seq ORDER BY m.rowid"""):
        m = json.loads(payload) if payload else json.loads(raw)["data"]["message"]
        yield {
            "protocol": RECORD,
            "kind": MESSAGE,
            "key": {"namespace": namespace, "id": m["messageId"]},
            "schemaVersion": 1,
            "operation": "put",
            "revision": 1,
            "recordedAt": None,
            "payload": m,
        }
    if include:
        for (raw,) in db.execute(
            "SELECT raw FROM journals WHERE stream='observations' ORDER BY seq"
        ):
            yield json.loads(raw)["data"]["record"]
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='observations'"
        ).fetchone():
            for (raw,) in db.execute("SELECT record FROM observations ORDER BY rowid"):
                yield json.loads(raw)
        yield from export_logical(db, namespace, roles)


def export_bundle(file, space, destination, namespace, include=False, roles=False):
    require(string(namespace, 256) == namespace, "Invalid namespace")
    relative = "records/messages.ndjson"
    with staging(destination) as root, connect(file, space, readonly=True) as db:
        db.execute("BEGIN")
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='portable_origin'"
        ).fetchone():
            require(
                db.execute("SELECT namespace FROM portable_origin").fetchone()
                in (None, (namespace,)),
                "Origin changed",
            )
        (root / "records").mkdir()
        sha = hashlib.sha256()
        count = size = 0
        with (root / relative).open("xb") as handle:
            for r in stream(db, namespace, include, roles):
                require(
                    r["key"]["namespace"] == namespace, "Observation namespace mismatch"
                )
                line = js_json(r) + b"\n"
                require(len(line) <= LIMIT, "Record too large")
                sha.update(line)
                size += handle.write(line)
                count += 1
        result = {
            "protocol": BUNDLE,
            "bundleId": str(uuid.uuid4()),
            "createdAt": iso(timestamp()),
            "sourceSpace": space,
            "profile": "evidence",
            "datasets": [
                {"kind": MESSAGE, "status": "complete"},
                {"kind": OBS, "status": "complete"}
                if include
                else {"kind": OBS, "status": "omitted", "reason": "Messages only"},
                *[
                    {"kind": k, "status": "complete"}
                    if include and (roles or k != "vec-memory.role-note")
                    else {
                        "kind": k,
                        "status": "omitted",
                        "reason": "Outside export scope",
                    }
                    for k in KINDS
                ],
            ],
            "assets": [],
            "requiredCapabilities": [],
            "segments": [
                {
                    "file": relative,
                    "sha256": sha.hexdigest(),
                    "bytes": size,
                    "records": count,
                }
            ],
        }
        (root / "manifest.json").write_bytes(js_json(result) + b"\n")
        return result


def read_segments(root, space):
    root = root.resolve(strict=True)
    manifest = root / "manifest.json"
    require(manifest.resolve(strict=True) == manifest, "Unexpected manifest location")
    meta = json.loads(manifest.read_bytes())
    require(
        meta.get("protocol") == BUNDLE
        and meta.get("profile") in ("full", "evidence")
        and meta.get("sourceSpace") == space,
        "Unsupported bundle or wrong space",
    )
    require(
        meta.get("assets") == [] and meta.get("requiredCapabilities") == [],
        "Unsupported assets or capabilities",
    )
    require(
        isinstance(meta.get("datasets"), list)
        and any(
            row.get("kind") == MESSAGE and row.get("status") != "omitted"
            for row in meta["datasets"]
        ),
        "Missing messages dataset",
    )
    require(isinstance(meta.get("segments"), list), "Missing segments")
    allowed = {d["kind"] for d in meta["datasets"] if d.get("status") != "omitted"}
    require(allowed.issubset({MESSAGE, OBS, *KINDS}), "Unsupported dataset")
    paths = set()
    for entry in meta["segments"]:
        name = entry["file"]
        require(
            re.fullmatch(r"records/[a-z0-9][a-z0-9_-]{0,79}\.ndjson", name)
            and name not in paths,
            "Unsafe or repeated segment",
        )
        paths.add(name)
        file = root / name
        require(
            file.resolve(strict=True) == file and file.is_file(),
            "Unexpected segment location",
        )
        require(
            type(entry["bytes"]) is int
            and type(entry["records"]) is int
            and file.stat().st_size == entry["bytes"],
            "Segment size mismatch",
        )
        sha = hashlib.sha256()
        count = size = 0
        with file.open("rb") as f:
            while line := f.readline(LIMIT + 1):
                require(
                    len(line) <= LIMIT and line.endswith(b"\n") and b"\r" not in line,
                    "Malformed segment line",
                )
                sha.update(line)
                size += len(line)
                count += 1
                r = json.loads(line.decode("utf8"))
                require(
                    r.get("protocol") == RECORD
                    and r.get("kind") in allowed
                    and type(r.get("revision")) is int
                    and r["revision"] > 0
                    and type(r.get("schemaVersion")) is int
                    and "extensions" not in r,
                    "Unsupported record",
                )
                yield r
        require(
            count == entry["records"]
            and size == entry["bytes"]
            and sha.hexdigest() == entry["sha256"],
            "Segment integrity mismatch",
        )


def restore_bundle(source, space, destination):
    with (
        staging(destination) as root,
        connect(root / "memory.sqlite", space, init=True) as db,
    ):
        db.executescript(SCHEMA)
        db.executescript(
            "CREATE TABLE portable_origin(namespace TEXT);CREATE TEMP TABLE deferred(data BLOB);"
        )
        messages = observations = 0
        namespace = None
        with db:
            db.execute("BEGIN IMMEDIATE")
            for r in read_segments(source, space):
                key = r["key"]
                namespace = namespace or string(key["namespace"], 256)
                require(namespace == key["namespace"], "Multiple namespaces")
                if r["kind"] != MESSAGE:
                    db.execute("INSERT INTO deferred VALUES(?)", (js_json(r),))
                    continue
                require(
                    r.get("schemaVersion") == 1
                    and r.get("operation") == "put"
                    and r.get("revision") == 1
                    and not r.get("references"),
                    "Unsupported message version",
                )
                m = normalize(r["payload"])
                require(
                    m == r["payload"] and key["id"] == m["messageId"],
                    "Message not canonical",
                )
                insert_message(db, m, digest(m))
                messages += 1
            if namespace:
                db.execute("INSERT INTO portable_origin VALUES(?)", (namespace,))
            known = set()
            last = {}
            for (raw,) in db.execute("SELECT data FROM deferred ORDER BY rowid"):
                r = json.loads(raw)
                if r["kind"] in KINDS:
                    restore_logical(db, r, known)
                    continue
                oid = r["key"]["id"]
                if r["operation"] == "delete":
                    previous = last.get(oid)
                    require(
                        previous
                        and previous["operation"] == "put"
                        and r["revision"] == previous["revision"] + 1
                        and r["schemaVersion"] in (1, 2)
                        and r["payload"] == {}
                        and not r.get("references")
                        and instant(r["recordedAt"]) >= instant(previous["recordedAt"]),
                        "Invalid deletion",
                    )
                    scope = previous["payload"]["scope"]
                    db.execute(
                        "INSERT INTO observations VALUES(?,?,?,?)",
                        (
                            "portable:" + digest(r),
                            digest(r),
                            scope["kind"] + ":" + scope["id"],
                            json.dumps(r),
                        ),
                    )
                    last[oid] = r
                    observations += 1
                    continue
                require(r["operation"] == "put", "Unsupported observation operation")
                if oid in last:
                    require(
                        last[oid]["payload"].get("scope") == r["payload"]["scope"],
                        "Observation scope changed",
                    )
                last[oid] = r
                observe(
                    db,
                    {
                        "operationId": "portable:" + digest(r),
                        "scope": r["payload"]["scope"],
                        "record": r,
                    },
                    imported=True,
                )
                observations += 1
        build_index(db)
        return {
            "messages": messages,
            "observations": observations,
            "logical": len(known),
            "namespace": namespace,
        }
