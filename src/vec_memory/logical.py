"""Logical V1 journal records. Receiver assigns its own local hash chain."""

import json
import re

from .archive import trace
from .continuity import validate_import
from .state import check
from .storage import digest

RECENT = "vec-memory.recent-memory"
USE = "vec-memory.recent-memory-use"
CONTINUITY = {
    "vec-memory.temporal-memory": ("temporal-memory", "temporal:"),
    "vec-memory.continuity-task": ("continuity-tasks", "task:"),
    "vec-memory.role-note": ("role-notes", "role-note:"),
}
KINDS = [*CONTINUITY, RECENT, USE]


def append(db, stream, operation, fp, data, result):
    prev = db.execute(
        "SELECT seq,digest FROM journals WHERE stream=? ORDER BY seq DESC LIMIT 1",
        (stream,),
    ).fetchone()
    n, last = prev or (0, "")
    # The source digest applies only to the frozen prefix, never to post-import writes.
    db.execute(
        "CREATE TABLE IF NOT EXISTS frozen_prefix(stream TEXT PRIMARY KEY,last_seq INTEGER)"
    )
    db.execute("INSERT OR IGNORE INTO frozen_prefix VALUES(?,?)", (stream, n))
    row = {
        "version": 1,
        "seq": n + 1,
        "previous": last,
        "operationId": operation,
        "fingerprint": fp,
        "data": data,
        "result": result,
    }
    row["hash"] = digest(row)
    db.execute(
        "INSERT INTO journals VALUES(?,?,?,?,?,?)",
        (
            stream,
            n + 1,
            operation,
            fp,
            row["hash"],
            json.dumps(
                row, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf8", "backslashreplace")
            + b"\n",
        ),
    )


def wrap(namespace, kind, data, operation, fp, result):
    def ref(mid, rel="evidence"):
        return {
            "key": {"namespace": namespace, "id": mid},
            "revision": 1,
            "relation": "vec-memory." + rel,
        }

    if kind in CONTINUITY:
        key = CONTINUITY[kind][1] + data["id"]
        payload = {
            **data,
            "sourceOperation": {"id": operation, "fingerprint": fp, "result": result},
        }
        refs = [ref(r["id"]) for r in data.get("sourceRefs", [])]
        if kind == "vec-memory.temporal-memory":
            refs = [ref(data["sourceRef"]["id"])]
            if data["action"] == "retract":
                refs.append(ref("temporal:" + data["targetId"], "corrects"))
    else:
        key = data["id"] if kind == RECENT else operation
        payload = {
            "data": data,
            "operationId": operation,
            "fingerprint": fp,
            "result": result,
        }
        refs = (
            [ref(r["id"]) for r in data["sourceRefs"]]
            if kind == RECENT
            else [ref(data["id"], "uses")]
        )
    return {
        "protocol": "vec-memory/record@1",
        "kind": kind,
        "schemaVersion": 1,
        "key": {"namespace": namespace, "id": key},
        "revision": data.get("revision", 1),
        "operation": "put",
        "payload": payload,
        "recordedAt": None,
        "references": refs,
    }


def export_logical(db, namespace, roles):
    for kind in KINDS[:-1]:
        if kind == "vec-memory.role-note" and not roles:
            continue
        stream = CONTINUITY[kind][0] if kind in CONTINUITY else "recent-memory"
        for (raw,) in db.execute(
            "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (stream,)
        ):
            row = json.loads(raw)
            data = row["data"]
            if kind == RECENT and not data["id"].startswith("recent:"):
                continue
            yield wrap(
                namespace,
                USE if kind == RECENT and data["kind"] == "use" else kind,
                data,
                row["operationId"],
                row["fingerprint"],
                row["result"],
            )


def restore_logical(db, r, known):
    kind = r["kind"]
    payload = r["payload"].copy()
    if kind in CONTINUITY:
        stream = CONTINUITY[kind][0]
        receipt = payload.pop("sourceOperation")
        op, fp, result = receipt["id"], receipt["fingerprint"], receipt["result"]
        data = payload
        validate_import(db, stream, op, data, result)
    else:
        stream = "recent-memory"
        data, op, fp, result = (
            payload["data"],
            payload["operationId"],
            payload["fingerprint"],
            payload["result"],
        )
        check(data["id"].startswith("recent:") and type(data["at"]) is int)
        if kind == RECENT:
            check(
                data["kind"] == "record"
                and data["project"] == "space-owner"
                and data["id"] == result["id"]
                and re.fullmatch(r"write:[0-9a-f]{64}", op)
            )
            check(
                data["sourceRefs"]
                and data["detail"]
                and data["title"]
                and isinstance(data["tags"], list)
            )
        else:
            check(data["kind"] == "use" and fp == digest(data) and op == "use:" + fp)
    check(result.get("ok") is True and op and re.fullmatch(r"[0-9a-f]{64}", fp))
    check(wrap(r["key"]["namespace"], kind, data, op, fp, result) == r)
    for ref in r["references"]:
        mid = ref["key"]["id"]
        if ref["relation"] != "vec-memory.evidence":
            check((mid, ref["revision"]) in known)
            continue
        rows = trace(db, "messages", mid)
        check(rows and rows[0]["role"] == "user")
        m = rows[0]
        chat = m["scope"]["kind"] + ":" + m["scope"]["id"]
        check(data["chatKey"] == chat)
        if kind == RECENT:
            item = next(x for x in data["sourceRefs"] if x["id"] == mid)
            check(
                item["type"] == "message"
                and item["chatKey"] == chat
                and item["actorId"] == m["actorId"]
                and item["fromTs"] == m["timestamp"]
                and item["excerpt"] == m["text"].strip()[:96]
            )
    marker = (r["key"]["id"], r["revision"])
    check(marker not in known)
    known.add(marker)
    append(db, stream, op, fp, data, result)
