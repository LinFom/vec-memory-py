"""Editable person fields and dependency invalidation in one SQLite commit."""

import json

from . import workspace
from .logical import append
from .messages import string
from .state import ProtocolError, check, timestamp
from .storage import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS person_fields(
 id TEXT PRIMARY KEY,chat TEXT,actor TEXT,data TEXT);
CREATE INDEX IF NOT EXISTS person_actor ON person_fields(actor,chat);
"""
STREAM = "person-edits"


def field_id(key, attr):
    return "person:" + digest([key, attr])


def overrides(db):
    result = {}
    for (raw,) in db.execute(
        "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (STREAM,)
    ):
        edit = json.loads(raw)["data"]
        result[edit["id"]] = edit
    return result


def render(base, edit):
    item = base.copy()
    if edit:
        op = edit["op"]
        item.update(
            value=edit.get("value", base["originalValue"]),
            hidden=op == "hide" or (op == "restore" and base["originalValue"] is None),
            operationId=edit["operationId"],
            manualRevision=edit["revision"],
            origin="manual"
            if op != "restore"
            else ("human" if item["humanCreated"] else "machine"),
        )
        item["sourceRefs"] = base["sourceRefs"] + [
            {"type": "manual", "id": edit["operationId"], "chatKey": item["scope"]}
        ]
    item["etag"] = digest(item)
    return item


def persist(db, base, edit):
    item = render(base, edit)
    pid = item["id"]
    db.execute(
        "INSERT OR REPLACE INTO person_fields VALUES(?,?,?,?)",
        (pid, item["scope"], item["accountId"], json.dumps(base)),
    )
    local = "slot:" + pid[7:]
    db.execute("DELETE FROM recalled_history WHERE id=?", (local,))
    if not item["hidden"]:
        attr = item["itemKey"]
        body = (attr + "：" if attr and attr != "整体" else "") + item["value"]
        clean = body.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        db.execute(
            "INSERT INTO recalled_history VALUES(?,?,?,?,?,?,?)",
            (
                local,
                item["scope"],
                item["accountId"],
                "profile",
                clean,
                json.dumps(item["sourceRefs"]),
                0,
            ),
        )


def accounts(state, actor):
    ids = {actor: None}
    while True:
        size = len(ids)
        for link in state["links"].values():
            a, b = link["a"], link["b"]
            if link["active"] and (a in ids or b in ids):
                ids[a] = ids[b] = None
        if len(ids) == size:
            return list(ids)


def claim_base(op, chat, actor, kind, slot, content, refs, rev):
    k = "claim:" + op
    return {
        "id": field_id(k, slot or None),
        "key": k,
        "itemKey": slot or None,
        "scope": chat,
        "accountId": actor,
        "kind": kind,
        "value": content,
        "originalValue": content,
        "editable": True,
        "origin": "manual" if any(r["type"] == "manual" for r in refs) else "machine",
        "humanCreated": any(r["type"] == "manual" for r in refs),
        "hidden": False,
        "conflicts": [],
        "manualRevision": 0,
        "rev": rev,
        "operationId": None,
        "sourceRefs": refs,
        "sourceState": "current",
    }


def fields(db, ids, chat):
    for actor in ids:
        for (raw,) in db.execute(
            "SELECT data FROM person_fields WHERE actor=? AND (? IS NULL OR chat=?)",
            (actor, chat, chat),
        ):
            yield json.loads(raw)
        for op, scope, kind, slot, content, refs, rev in db.execute(
            """SELECT op,chat,kind,slot,content,refs,rev FROM claims c
            WHERE actor=? AND (? IS NULL OR chat=?) AND NOT EXISTS(SELECT 1 FROM claims n
            WHERE n.actor=c.actor AND n.chat=c.chat AND n.kind=c.kind AND n.slot=c.slot AND n.rev>c.rev)""",
            (actor, chat, chat),
        ):
            yield claim_base(
                op, scope, actor, kind, slot, content, json.loads(refs), rev
            )


def dependency(db, pid, chat):
    edits = overrides(db)
    row = db.execute(
        "SELECT data FROM person_fields WHERE id=? AND chat=?", (pid, chat)
    ).fetchone()
    if row:
        return not render(json.loads(row[0]), edits.get(pid))["hidden"]
    ids = [
        r[0]
        for r in db.execute("SELECT DISTINCT actor FROM claims WHERE chat=?", (chat,))
    ]
    return any(
        i["id"] == pid and not render(i, edits.get(pid))["hidden"]
        for i in fields(db, ids, chat)
    )


def people(db, p, admin):
    action = p.get("action")
    if not admin and (p.get("allScopes") or action in ("preview", "revision")):
        raise ProtocolError("FORBIDDEN", "Administrator required", 403)
    chat = None if p.get("allScopes") else workspace.key(p.get("scope"))
    actor = string(p.get("actorId"))
    with db:
        db.execute("BEGIN IMMEDIATE" if action == "revision" else "BEGIN")
        if action == "revision":
            op = string(p.get("operationId"))
            fp = digest({**p, "admin": True})
            old = db.execute(
                """SELECT fingerprint,raw FROM journals WHERE
              (stream=? AND operation=?) OR (stream='correction-intents' AND operation=?)""",
                (STREAM, op, "person:" + digest(op)),
            ).fetchone()
            if old:
                if old[0] != fp:
                    raise ProtocolError("OPERATION_CONFLICT", "Operation changed", 409)
                return {**json.loads(old[1])["result"], "replayed": True}
        state = workspace.load_state(db)
        ids = accounts(state, actor)
        edits = overrides(db)
        bases = {b["id"]: b for b in fields(db, ids, chat)}
        if action not in ("preview", "revision"):
            rows = [render(base, edits.get(pid)) for pid, base in bases.items()]
            return {
                "accounts": ids,
                "profiles": [i for i in rows if i["kind"] == "trait"],
                "impressions": [i for i in rows if i["kind"] != "trait"],
            }
        target = p.get("target")
        check(isinstance(target, dict) and "itemKey" in target)
        pid = field_id(target.get("key"), target["itemKey"])
        if pid not in bases:
            raise ProtocolError("NOT_FOUND", "Item not found in scope", 404)
        base = bases[pid]
        item = render(base, edits.get(pid))
        plan = workspace.preview(state["entries"], pid, person=True)
        token = digest([item["etag"], plan["previewToken"]])
        if action == "preview":
            return {**plan, "item": item, "previewToken": token}
        if p.get("expectedEtag") != item["etag"]:
            raise ProtocolError("STALE_REVISION", "Person item changed", 409)
        if plan["proven"] and p.get("previewToken") != token:
            raise ProtocolError("PREVIEW_REQUIRED", "Preview dependent entries", 409)
        check(p.get("op") in ("replace", "hide", "restore") and item["editable"])
        reason = (
            string(p["reason"], 1000)
            if p.get("reason") is not None
            else "Person source corrected"
        )
        change = {
            "operationId": op,
            "op": p["op"],
            "reason": reason,
            "revision": item["manualRevision"] + 1,
            "target": target,
            "id": pid,
            "at": timestamp(),
            "previous": item,
            "request": p,
        }
        if p["op"] == "replace":
            change["value"] = string(p.get("value"), 4000)
        else:
            check("value" not in p)
        if not base["key"].startswith("claim:"):
            persist(db, base, change)
        if plan["proven"]:
            workspace.retire(state, plan, reason)
            append(
                db,
                "workspace",
                "person-dependents:" + digest(op),
                fp,
                {"state": state},
                {"ok": True, "affected": plan["proven"]},
            )
        result = {"ok": True, "affectedScenes": plan["proven"], "operationId": op}
        append(db, STREAM, op, fp, change, result)
        db.execute("DELETE FROM receipts")
        return result
