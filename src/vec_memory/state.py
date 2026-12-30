"""Private V1 role lessons and working state. Mutations are serialized per database."""

import hashlib
import json
import re
import time
import uuid


class ProtocolError(Exception):
    def __init__(self, code, message, status=400):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


def check(condition, code="INVALID_ARGUMENT"):
    if not condition:
        raise ProtocolError(code, "Invalid protocol data")


def text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def timestamp():
    return time.time_ns() // 1_000_000


def normalize_slot(row, now):
    def valid(t):
        return type(t) is int and 0 < t <= now + 60000

    def require(ok):
        check(ok, "INVALID_WORKING_STATE")

    require(isinstance(row, dict) and valid(row.get("at")))
    key = row.get("key")
    value = row.get("value")
    if key == "thought":
        if value is not None:
            require(
                isinstance(value, dict)
                and valid(value.get("at"))
                and text(value.get("text"), 400)
            )
            value = {"text": value["text"], "at": value["at"]}
    else:
        require(
            isinstance(key, str)
            and re.fullmatch("[a-f0-9]{64}", key)
            and isinstance(value, list)
            and len(value) <= 3
        )
        items = []
        for item in value:
            require(
                isinstance(item, dict)
                and valid(item.get("at"))
                and text(item.get("topic"), 32)
                and text(item.get("text"), 600)
            )
            ids = item.get("ids")
            require(
                isinstance(ids, list)
                and len(ids) <= 4
                and all(
                    isinstance(i, str) and re.fullmatch("-?[0-9]{1,24}", i) for i in ids
                )
            )
            items.append(
                {"key": key, **{k: item[k] for k in ("topic", "text", "at", "ids")}}
            )
        value = items
    return {"key": key, "value": value, "at": row["at"]}


def working_state(db, body):
    updates = body.get("updates", [])
    check(isinstance(updates, list) and len(updates) <= 601, "INVALID_WORKING_STATE")
    with db:
        db.execute("BEGIN IMMEDIATE")
        now = timestamp()
        stored = db.execute(
            "SELECT data FROM documents WHERE key='working-state'"
        ).fetchone()
        state = json.loads(stored[0]) if stored else {"revision": "empty", "slots": []}
        cutoff = now - 7 * 86400000
        slots = {
            s["key"]: s
            for s in state["slots"]
            if s["key"] == "thought" or s["at"] > cutoff
        }
        changed = len(slots) != len(state["slots"])
        for update in updates:
            slot = normalize_slot(update, now)
            key = slot["key"]
            if key in slots and (update.get("seed") or slots[key]["at"] >= slot["at"]):
                continue
            if key != "thought" and slot["at"] <= cutoff:
                continue
            slots[key] = slot
            changed = True
        if changed:
            thought = slots.pop("thought", None)
            values = sorted(slots.values(), key=lambda s: -s["at"])[:600]
            state = {
                "revision": str(uuid.uuid4()),
                "slots": ([thought] if thought else []) + values,
            }
            db.execute(
                "INSERT OR REPLACE INTO documents VALUES('working-state',?)",
                (json.dumps(state),),
            )
        return (
            {"revision": state["revision"]}
            if body.get("revision") == state["revision"]
            else state
        )


def revision(rows):
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode(
        "utf8", "backslashreplace"
    )
    return hashlib.sha256(payload).hexdigest()


def lessons(db, body):
    def require(cond):
        check(cond, "INVALID_ROLE_MEMORY")

    action = body.get("action")
    if action == "list":
        return {
            "entries": {
                k: {"revision": rev, "count": n}
                for k, rev, n in db.execute("SELECT key,revision,n FROM lessons")
            }
        }
    key = body.get("key")
    require(
        isinstance(key, str)
        and re.fullmatch("lessons-(private|group)-[0-9]{1,24}", key)
    )
    with db:
        if action == "replace":
            db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT revision,data FROM lessons WHERE key=?", (key,)
        ).fetchone()
        prev, rows = (old[0], json.loads(old[1])) if old else (None, [])
        require(not old or revision(rows) == prev)
        if action == "read":
            return {"revision": prev, "count": len(rows), "rows": rows}
        require(action == "replace")
        if "expected" not in body or body["expected"] != prev:
            raise ProtocolError("ROLE_MEMORY_CONFLICT", "Role memory changed", 409)
        rows = body.get("rows")
        validate_lessons(key, rows)
        rev = revision(rows)
        if rev != prev:
            db.execute(
                "INSERT OR REPLACE INTO lessons VALUES(?,?,?,?)",
                (key, rev, len(rows), json.dumps(rows)),
            )
        return {"revision": rev, "count": len(rows)}


def validate_lessons(key, rows):
    def require(cond):
        check(cond, "INVALID_ROLE_MEMORY")

    require(re.fullmatch("lessons-(private|group)-[0-9]{1,24}", key))
    require(isinstance(rows, list) and len(rows) <= 200)
    for row in rows:
        require(
            isinstance(row, dict)
            and isinstance(row.get("keys"), list)
            and all(isinstance(row.get(k), str) for k in ("id", "when", "how"))
        )
