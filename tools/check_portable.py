"""Round-trip all observation and recent-memory evidence on an isolated subset."""

import json
import subprocess
import tempfile
from pathlib import Path

from vec_memory.archive import trace
from vec_memory.portable import export_bundle, restore_bundle, stream
from vec_memory.protocol import SCHEMA
from vec_memory.storage import connect, digest, insert_message


def check(source):
    space = source.stem
    with tempfile.TemporaryDirectory(dir=source.parent) as tmp:
        root = Path(tmp)
        subset = root / "subset.sqlite"
        bundle = root / "bundle"
        target = root / "restored"
        namespace = "vec-memory.capture"
        with (
            connect(source, space, readonly=True) as db,
            connect(subset, space, init=True) as out,
            out,
        ):
            out.executescript(SCHEMA)
            ids = set()
            for row in db.execute(
                "SELECT * FROM journals WHERE stream IN ('observations','recent-memory') ORDER BY stream,seq"
            ):
                data = json.loads(row[-1])["data"]
                if row[0] == "observations":
                    ids.update(ref["key"]["id"] for ref in data["record"]["references"])
                else:
                    ids.update(ref["id"] for ref in data.get("sourceRefs", []))
                out.execute("INSERT INTO journals VALUES(?,?,?,?,?,?)", row)
            for mid in sorted(ids):
                m = trace(db, "messages", mid)[0]
                insert_message(out, m, digest(m))
            before = list(stream(out, namespace, True, False))
        export_bundle(subset, space, bundle, namespace, True)
        result = restore_bundle(bundle, space, target)
        with connect(target / "memory.sqlite", space, readonly=True) as restored:
            after = list(stream(restored, namespace, True, False))
            assert len(before) == len(after)
            for n, (a, b) in enumerate(zip(before, after, strict=True)):
                if a != b:
                    raise ValueError(
                        f"record mismatch {n} {a['kind']} {set(a) ^ set(b)}"
                    )
        print(space, result)
        subprocess.run(
            ["node", "tools/portable_check.mjs", bundle, str(len(before))], check=True
        )


def check_node():
    from vec_memory.continuity import ROLE, TASK, TIME, write
    from vec_memory.messages import ingest

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        file = root / "db.sqlite"
        msg = {
            "scope": {"kind": "group", "id": "room"},
            "conversationId": "group:room",
            "messageId": "msg-1",
            "actorId": "u",
            "timestamp": 1788880000000,
            "text": "中文、emoji 🐱",
            "role": "user",
        }
        with connect(file, "demo", init=True) as db:
            ingest(db, [msg])
            ctx = {"scope": msg["scope"], "messageId": "msg-1"}
            write(
                db,
                TIME,
                {
                    **ctx,
                    "actorId": "u",
                    "attribute": "language",
                    "value": msg["text"][:2],
                    "operationId": "a",
                },
            )
            write(db, TASK, {**ctx, "operationId": "task", "text": "learn"})
            write(
                db,
                TASK,
                {
                    **ctx,
                    "operationId": "finish",
                    "id": "task",
                    "status": "completed",
                    "expectedRevision": 1,
                },
            )
            write(
                db,
                ROLE,
                {
                    **ctx,
                    "operationId": "role",
                    "roleId": "only",
                    "kind": "day",
                    "dayKind": "planned",
                    "at": 456,
                    "text": "study",
                },
            )
            write(
                db,
                ROLE,
                {
                    **ctx,
                    "operationId": "done",
                    "id": "role",
                    "roleId": "only",
                    "dayKind": "occurred",
                    "at": 789,
                    "expectedRevision": 1,
                },
            )
            before = list(stream(db, "test", True, True))
        export_bundle(file, "demo", root / "python-export", "test")
        subprocess.run(
            ["node", "tools/portable_check.mjs", root / "python-export", "1", root],
            check=True,
        )
        export_bundle(file, "demo", root / "with-notes", "test", True, True)
        subprocess.run(
            [
                "node",
                "tools/portable_check.mjs",
                root / "with-notes",
                str(len(before)),
                root,
                "notes",
            ],
            check=True,
        )
        restore_bundle(root / "node-with-notes", "demo", root / "roundtrip")
        with connect(root / "roundtrip/memory.sqlite", "demo", readonly=True) as db:
            assert trace(db, "messages", "msg-1") == [msg]
            assert list(stream(db, "test", True, True)) == before
        print("Python -> Node restore/export -> Python: PASS")


if __name__ == "__main__":
    check_node()
    for name in ("qq-main", "qq-secondary"):
        check(Path("private") / (name + ".sqlite"))
