"""V1 time-bound assertions, conversation tasks and role-private notes."""

import json
from collections import defaultdict
from functools import partial

from . import experiences
from .archive import trace
from .messages import scope, string
from .state import ProtocolError, check, timestamp
from .storage import digest

TIME = "temporal-memory"
ROLE = "role-notes"
TASK = "continuity-tasks"
KINDS = ("day", "thought", "concern")
DAYS = ("planned", "occurred", "fictional")


def millis(n):
    return type(n) is int and abs(n) < 2**53


def context(stream, p):
    s = scope(p.get("scope"))
    ctx = {"chatKey": s["kind"] + ":" + s["id"]}
    if stream in (ROLE, experiences.STREAM):
        ctx["roleId"] = string(p.get("roleId"))
    if stream == TIME:
        ctx["actorId"] = string(p.get("actorId"))
    return ctx


def matches(row, ctx):
    return all(row.get(k) == v for k, v in ctx.items())


def evidence(db, chat, mid):
    rows = trace(db, "messages", mid)
    if rows and rows[0]["role"] == "user" and context(TASK, rows[0])["chatKey"] == chat:
        return rows[0]


def records(db, stream):
    for (raw,) in db.execute(
        "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (stream,)
    ):
        yield json.loads(raw)["data"]


def temporal(db, p, op):
    ctx = context(TIME, p)
    ctx["attribute"] = string(p.get("attribute"), 80)
    mid = string(p.get("messageId"))
    m = evidence(db, ctx["chatKey"], mid)
    check(m and m["actorId"] == ctx["actorId"], "INVALID_EVIDENCE")
    action = p.get("action", "assert")
    check(action in ("assert", "retract"))
    data = {
        **ctx,
        "id": op,
        "action": action,
        "statedAt": m["timestamp"],
        "sourceRef": {"type": "message", "id": mid, "chatKey": ctx["chatKey"]},
    }
    if action == "assert":
        value = string(p.get("value"), 500)
        check(value in m["text"], "INVALID_EVIDENCE")
        at = p.get("effectiveAt")
        check(at is None or millis(at))
        data.update(value=value, effectiveAt=at)
        if p.get("exception") is True:
            data["exception"] = True
        expires = p.get("expiresAt")
        if expires is not None:
            check(
                millis(expires) and expires > (at if at is not None else m["timestamp"])
            )
            data["expiresAt"] = expires
    else:
        target = string(p.get("targetId"))
        row = db.execute(
            "SELECT raw FROM journals WHERE stream=? AND operation=?", (TIME, target)
        ).fetchone()
        check(row)
        old = json.loads(row[0])["data"]
        check(
            matches(old, ctx)
            and old["action"] == "assert"
            and old["statedAt"] <= m["timestamp"]
            and old["sourceRef"]["id"] != mid
        )
        data["targetId"] = target
    return data


def effective(r):
    return r["effectiveAt"] if r["effectiveAt"] is not None else r["statedAt"]


def timeline(db, p, ctx, unresolved=None):
    all_attrs = p.get("allAttributes") is True
    if not all_attrs:
        ctx["attribute"] = string(p.get("attribute"), 80)
    view = p.get("view", "current")
    check(view in ("current", "history"))
    groups = defaultdict(list)
    for row in records(db, TIME):
        if matches(row, ctx):
            groups[row["attribute"]].append(row)
    items = []
    now = timestamp()
    for attr, rows in groups.items():
        removed = {r["targetId"] for r in rows if r["action"] == "retract"}
        assertions = [r for r in reversed(rows) if r["action"] == "assert"]
        assertions.sort(key=lambda r: (effective(r), r["statedAt"]), reverse=True)
        if view == "current":
            # Resolve first, then retract. A correction must not revive an older value.
            assertions = [
                r
                for r in assertions
                if not r.get("exception")
                and effective(r) <= now
                and r.get("expiresAt", now + 1) > now
            ][:1]
        for r in assertions:
            ref = r["sourceRef"]
            m = evidence(db, ctx["chatKey"], ref["id"])
            if r["id"] in removed or not m or m["actorId"] != ctx["actorId"]:
                if unresolved is not None and view == "current":
                    unresolved.add(attr)
                continue
            item = {
                k: r[k]
                for k in (
                    "id",
                    "value",
                    "statedAt",
                    "effectiveAt",
                    "exception",
                    "expiresAt",
                )
                if k in r
            }
            item["sourceRefs"] = [ref]
            if all_attrs:
                item["attribute"] = attr
            items.append(item)
    if all_attrs:
        items.sort(key=lambda r: r["statedAt"], reverse=True)
    return {"items": items}


def day(p):
    at = p.get("at")
    check(p.get("dayKind") in DAYS and millis(at) and 0 <= at <= 8640000000000000)
    return {"at": at, "dayKind": p["dayKind"]}


def change(db, stream, p, op):
    ctx = context(stream, p)
    new = p.get("id") is None
    eid = op if new else string(p["id"])
    previous = next(
        (r for r in reversed(list(records(db, stream))) if r["id"] == eid), None
    )

    if stream == experiences.STREAM:
        return experiences.change(p, ctx, eid, previous, partial(evidence, db))

    def refs(required):
        if not required and p.get("messageId") is None:
            return []
        mid = string(p.get("messageId"))
        check(evidence(db, ctx["chatKey"], mid), "INVALID_EVIDENCE")
        return [{"id": mid, "type": "message", "chatKey": ctx["chatKey"]}]

    if new:
        if previous:
            raise ProtocolError("ALREADY_EXISTS", "Record exists", 409)
        item = {
            **ctx,
            "id": op,
            "text": string(p.get("text"), 2000),
            "status": "open",
            "revision": 1,
        }
        if stream == ROLE and p.get("kind") is not None:
            check(p["kind"] in KINDS)
            item["kind"] = p["kind"]
            if p["kind"] == "day":
                item.update(day(p))
        item["sourceRefs"] = refs(stream == TASK or item.get("dayKind") == "occurred")
        return item
    if not previous or not matches(previous, ctx):
        raise ProtocolError("NOT_FOUND", "Record not found", 404)
    if (
        type(p.get("expectedRevision")) is not int
        or previous["revision"] != p["expectedRevision"]
        or previous["status"] != "open"
    ):
        raise ProtocolError("STALE_REVISION", "Reload open record", 409)
    item = {**previous, "revision": previous["revision"] + 1}
    if stream == ROLE and p.get("dayKind") is not None:
        check(
            previous.get("dayKind") == "planned"
            and p["dayKind"] == "occurred"
            and p.get("status") is None
        )
        new_refs = refs(True)
        item.update(
            day(p),
            sourceRefs=[
                r for r in previous["sourceRefs"] if r["id"] != new_refs[0]["id"]
            ]
            + new_refs,
        )
    else:
        check(p.get("status") in ("completed", "cancelled"))
        item["status"] = p["status"]
    return item


def query(db, stream, p):
    ctx = context(stream, p)
    if stream == TIME:
        return timeline(db, p, ctx)
    latest = {r["id"]: r for r in records(db, stream)}.values()
    if stream == experiences.STREAM:
        return experiences.query(p, ctx, latest, partial(evidence, db))
    status = p.get("status", "open")
    check(status in ("open", "completed", "cancelled", "all"))
    kind = p.get("kind", "thought") if stream == ROLE else None
    check(stream != ROLE or kind in KINDS)
    if kind == "day":
        start, end = p.get("from"), p.get("to")
        check(
            p.get("dayKind") in (*DAYS, None)
            and (start is None or millis(start))
            and (end is None or millis(end))
            and (start is None or end is None or start < end)
        )
    items = []
    for r in latest:
        if (
            not matches(r, ctx)
            or (status != "all" and r["status"] != status)
            or (kind and r.get("kind", "thought") != kind)
        ):
            continue
        if kind == "day" and (
            (p.get("dayKind") and r["dayKind"] != p["dayKind"])
            or (start is not None and r["at"] < start)
            or (end is not None and r["at"] >= end)
        ):
            continue
        if all(evidence(db, ctx["chatKey"], ref["id"]) for ref in r["sourceRefs"]):
            items.append(r)
    if kind == "day":
        items.sort(key=lambda r: r["at"])
    return {"items": items}


def write(db, stream, p):
    from .logical import append

    op = string(p.get("operationId"))
    with db:
        db.execute("BEGIN IMMEDIATE")
        data = temporal(db, p, op) if stream == TIME else None
        fp = digest(data if data is not None else p)
        old = db.execute(
            "SELECT fingerprint,raw FROM journals WHERE stream=? AND operation=?",
            (stream, op),
        ).fetchone()
        if old:
            if old[0] != fp:
                raise ProtocolError("OPERATION_CONFLICT", "Operation changed", 409)
            return {**json.loads(old[1])["result"], "replayed": True}
        if data is None:
            data = change(db, stream, p, op)
        result = {"ok": True, "id": data["id"]}
        if stream != TIME:
            result["revision"] = data["revision"]
        if stream == experiences.STREAM:
            result["status"] = data["status"]
        append(db, stream, op, fp, data, result)
        return result


def validate_import(db, stream, op, data, result):
    """Rebuild each revision with the live write rules before publishing a bundle."""
    kind, sep, sid = data["chatKey"].partition(":")
    check(sep and string(op) == op)
    p = {"scope": {"kind": kind, "id": sid}}
    receipt = {"ok": True, "id": data["id"]}
    if stream == TIME:
        p.update(data, messageId=data["sourceRef"]["id"])
        expected = temporal(db, p, op)
    else:
        if stream == ROLE:
            p["roleId"] = data["roleId"]
        refs = data["sourceRefs"]
        if refs:
            p["messageId"] = refs[-1]["id"]
        if data["revision"] == 1:
            p.update(
                text=data["text"],
                kind=data.get("kind"),
                dayKind=data.get("dayKind"),
                at=data.get("at"),
            )
        else:
            p.update(id=data["id"], expectedRevision=data["revision"] - 1)
            if data["status"] == "open" and data.get("dayKind") == "occurred":
                p.update(dayKind="occurred", at=data["at"])
            else:
                p.update(status=data["status"])
        expected = change(db, stream, p, op)
        receipt["revision"] = expected["revision"]
    check(digest(data) == digest(expected) and digest(receipt) == digest(result))
