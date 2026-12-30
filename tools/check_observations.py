"""Compare historical time queries with the original engine using isolated copies."""

import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from vec_memory import observations as obs
from vec_memory.archive import trace
from vec_memory.storage import SCHEMA, connect, digest, insert_message

JS = """
import fs from 'node:fs';
import {pathToFileURL} from 'node:url';
const {openObservations}=await import(pathToFileURL(process.argv[1]));
const {messages,requests}=JSON.parse(fs.readFileSync(0,'utf8'));
const log=openObservations(process.argv[2],id=>messages[id]);
console.log(JSON.stringify(requests.map(([scope,q])=>log.query(scope,q,q.asOf))));
"""


def check(file, module):
    space = file.stem
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA + obs.SCHEMA)
    messages = {}
    scopes = {}
    keys = set()
    delivered = set()
    rows = []
    with connect(file, space, readonly=True) as source:
        for row in source.execute(
            "SELECT * FROM journals WHERE stream IN ('observations','reminder-deliveries') ORDER BY stream,seq"
        ):
            db.execute("INSERT INTO journals VALUES(?,?,?,?,?,?)", row)
            if row[0] == "reminder-deliveries":
                delivered.add(row[2])
                continue
            rows.append(row[-1])
            data = json.loads(row[-1])["data"]
            r = data["record"]
            if r["operation"] != "put":
                continue
            scopes[data["chatKey"]] = r["payload"]["scope"]
            keys.add(digest([data["chatKey"], r["key"], r["revision"]]))
            for ref in r["references"]:
                mid = ref["key"]["id"]
                if mid not in messages and (found := trace(source, "messages", mid)):
                    messages[mid] = found[0]
                    insert_message(db, found[0], digest(found[0]))
    assert rows and not delivered - keys
    checked = 0
    for raw in rows:
        data = json.loads(raw)["data"]
        chat, r = data["chatKey"], data["record"]
        key = digest([chat, r["key"], r["revision"]])
        if key not in delivered:
            continue
        # Replay just this revision at its due time, with and without its old delivery.
        db.execute("SAVEPOINT isolated")
        db.execute(
            "DELETE FROM journals WHERE stream='observations' AND raw<>?", (raw,)
        )
        at = max(obs.instant(r["recordedAt"]), r["payload"]["dueAt"])
        assert obs.reserve_due(db, space, chat, at, "test") is None
        db.execute(
            "DELETE FROM journals WHERE stream='reminder-deliveries' AND operation=?",
            (key,),
        )
        assert obs.reserve_due(db, space, chat, at, "test") is not None
        db.execute("ROLLBACK TO isolated")
        db.execute("RELEASE isolated")
        checked += 1
    assert checked == len(delivered)
    now = (
        max(
            obs.instant(json.loads(row)["data"]["record"]["recordedAt"]) for row in rows
        )
        + 1
    )
    requests = []
    for s in scopes.values():
        for params in (
            {},
            {"status": "cancelled"},
            {"operation": "count"},
            {"order": "dueAt", "status": "planned", "direction": "desc"},
        ):
            q = {"asOf": now, "limit": 50, **params}
            while True:
                requests.append([s, q])
                offset = obs.query(db, s, q)["nextOffset"]
                if offset is None:
                    break
                q = {**q, "offset": offset}
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "observations.jsonl"
        log.write_bytes(b"".join(row.rstrip() + b"\n" for row in rows))
        result = subprocess.run(
            ["node", "--input-type=module", "-e", JS, str(module.resolve()), str(log)],
            input=json.dumps({"messages": messages, "requests": requests}).encode(),
            capture_output=True,
            check=True,
        )
    expected = json.loads(result.stdout)
    for (s, q), want in zip(requests, expected, strict=True):
        output = {"ok": True, **obs.query(db, s, q)}
        if output != want:
            raise RuntimeError([key for key in want if output.get(key) != want[key]])
    print(
        space,
        {
            "revisions": len(rows),
            "evidence": len(messages),
            "queries": len(expected),
            "deliveryKeys": len(delivered),
        },
    )


if __name__ == "__main__":
    for file in sys.argv[2:]:
        check(Path(file), Path(sys.argv[1]))
