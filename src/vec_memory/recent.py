"""Evidence-bound short term memories and usage receipts."""

import json
from collections import defaultdict

import httpx

from .archive import trace
from .incremental import scores
from .logical import append
from .messages import scope, string
from .state import ProtocolError, check, timestamp
from .storage import digest

OWNER = "space-owner"
STREAM = "recent-memory"
COOLDOWN = 1800000


def chat_of(body):
    s = scope(body.get("scope"))
    return s["kind"] + ":" + s["id"]


def write(db, body):
    body = {**body, "project": OWNER}
    request = string(body.get("operationId"), 160)
    op = "write:" + digest([OWNER, request])
    fp = digest(body)
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT fingerprint,raw FROM journals WHERE stream=? AND operation=?",
            (STREAM, op),
        ).fetchone()
        if old:
            if old[0] != fp:
                raise ProtocolError("OPERATION_CONFLICT", "Operation changed", 409)
            return {**json.loads(old[1])["result"], "replayed": True}
        chat = chat_of(body)
        ids = body.get("evidenceIds")
        tags = body.get("tags", [])
        check(
            isinstance(ids, list)
            and 1 <= len(ids) <= 4
            and all(isinstance(i, str) for i in ids)
        )
        check(isinstance(tags, list) and len(tags) <= 8)
        refs = []
        for mid in dict.fromkeys(ids):
            matches = trace(db, "messages", mid)
            check(
                matches
                and matches[0]["role"] == "user"
                and chat_of(matches[0]) == chat
                and matches[0]["conversationId"] == chat,
                "INVALID_EVIDENCE",
            )
            m = matches[0]
            refs.append(
                {
                    "type": "message",
                    "id": mid,
                    "chatKey": chat,
                    "actorId": m["actorId"],
                    "fromTs": m["timestamp"],
                    "excerpt": m["text"].strip()[:96],
                }
            )
        key = "recent:" + digest([OWNER, chat, request])[:32]
        record = {
            "id": key,
            "kind": "record",
            "project": OWNER,
            "chatKey": chat,
            "title": string(body.get("title"), 100),
            "detail": string(body.get("detail"), 600),
            "tags": [string(t, 32) for t in tags],
            "sourceRefs": refs,
            "at": timestamp(),
        }
        result = {"ok": True, "id": key, "saved": True}
        append(db, STREAM, op, fp, record, result)
        return result


def state(db):
    docs = {}
    uses = defaultdict(list)
    for (raw,) in db.execute(
        "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (STREAM,)
    ):
        d = json.loads(raw)["data"]
        if d["kind"] == "record" and d["project"] == OWNER:
            docs[d["id"]] = d
        elif d["kind"] == "use":
            uses[d["id"]].append(d["at"])
    return docs, uses


def use(db, key, now, *, promoted=False):
    docs, uses = state(db)
    if (not promoted and key not in docs) or (
        uses[key] and now - max(uses[key]) < COOLDOWN
    ):
        return False
    data = {"kind": "use", "id": key, "at": now}
    fp = digest(data)
    append(db, STREAM, "use:" + fp, fp, data, {"ok": True})
    return True


def hits(db, chat, query, limit, actors=(), semantic=None):
    if not query.strip():
        return []
    docs, uses = state(db)
    now = timestamp()
    found = []
    for key, row in docs.items():
        if row["chatKey"] != chat or (
            actors and not any(ref["actorId"] in actors for ref in row["sourceRefs"])
        ):
            continue
        last = max(uses[key], default=row["at"])
        strength = 10 ** (
            -max(0, now - last) / (86400000 * 30 * (1 + 0.4 * len(uses[key])))
        )
        if strength < 0.1 and semantic is None:
            continue
        values = [row["title"], row["detail"], *row["tags"]]
        score = sum(
            weight
            for weight, value in zip(
                [2, 1] + [1] * len(row["tags"]), values, strict=True
            )
            if query.casefold() in value.casefold()
        )
        if semantic is not None:
            score = semantic.get(key, 0) * (0.85 + 0.15 * strength)
        else:
            score *= strength
        if score:
            found.append(
                {
                    "id": key,
                    "layer": "recent",
                    "text": row["title"] + "：" + row["detail"],
                    "title": row["title"],
                    "detail": row["detail"],
                    "score": score,
                    "sourceRefs": row["sourceRefs"],
                }
            )
    return sorted(found, key=lambda r: -r["score"])[:limit]


def query(db, body, encoder=None):
    chat = chat_of(body)
    q = string(body.get("query"), 600)
    limit = body.get("limit", 4)
    check(type(limit) is int)
    result = {"items": hits(db, chat, q, max(1, min(limit, 8)))}
    if body.get("mode") == "semantic":
        if encoder and not body.get("preview"):
            try:
                match = scores(db, chat, encoder, q, state(db)[0])
                if match is not None:
                    return {
                        "items": hits(
                            db, chat, q, max(1, min(limit, 8)), semantic=match
                        )
                    }
            except (
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                AttributeError,
            ):
                pass
        result["degraded"] = "semantic_unavailable"
    return result


def active_event(db, key, chat):
    rows = trace(db, "events", key.removeprefix("event:"))
    if rows:
        row = rows[-1]
        if (
            row["chatKey"] == chat
            and not row.get("retiredAt")
            and not row.get("supersededBy")
        ):
            return row


def retired(db):
    items = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='archive'").fetchone():
        for (raw,) in db.execute("SELECT raw FROM archive WHERE kind='events'"):
            row = json.loads(raw)
            if row.get("retiredAt") and not row.get("supersededBy"):
                items.append(
                    {
                        "id": "event:" + row["id"],
                        "title": row.get("title"),
                        "text": row.get("summary"),
                        "chatKey": row["chatKey"],
                        "retiredAt": row["retiredAt"],
                    }
                )
    items.sort(key=lambda r: str(r["retiredAt"]), reverse=True)
    return {"items": items[:50]}


def event_refs(row):
    ids = row.get("evidenceIds") or []
    return [
        {
            "type": "message" if ids else "window",
            "id": str(mid),
            "chatKey": row["chatKey"],
            "fromTs": row.get("fromTs"),
            "toTs": row.get("toTs"),
            "matchMethod": "persisted-window",
        }
        for mid in ids or [row.get("windowId") or row["id"]]
    ]


def context_rows(db, chat, ref):
    k, s = chat.split(":", 1)
    if ref["type"] == "window":
        return db.execute(
            """SELECT id,actor,time,body FROM messages WHERE scope_kind=? AND scope_id=?
            AND conversation=? AND time BETWEEN ? AND ? ORDER BY time,rowid LIMIT 13""",
            (k, s, chat, ref["fromTs"], ref["toTs"]),
        ).fetchall()
    pivot = db.execute(
        "SELECT conversation,time,rowid FROM messages WHERE id=? AND scope_kind=? AND scope_id=?",
        (ref["id"], k, s),
    ).fetchone()
    result = []
    if pivot:
        for comparison, order, n in (("<", "DESC", 6), (">=", "ASC", 7)):
            rows = db.execute(
                f"""SELECT id,actor,time,body FROM messages WHERE scope_kind=? AND scope_id=?
                AND conversation=? AND (time,rowid) {comparison} (?,?) ORDER BY time {order},rowid {order} LIMIT ?""",
                (k, s, *pivot, n),
            ).fetchall()
            result.extend(reversed(rows) if order == "DESC" else rows)
    return result


def source(db, body):
    key = string(body.get("id"))
    i = body.get("sourceIndex", 0)
    chat = chat_of(body)
    with db:
        db.execute("BEGIN IMMEDIATE")
        event = key.startswith("event:")
        doc = active_event(db, key, chat) if event else state(db)[0].get(key)
        refs = (
            (event_refs(doc) if event else doc["sourceRefs"])
            if doc and doc["chatKey"] == chat
            else []
        )
        if type(i) is not int or not 0 <= i < len(refs):
            raise ProtocolError("NOT_FOUND", "Memory source not found", 404)
        ref = refs[i]
        messages = [
            {
                "id": mid,
                "actorId": actor,
                "timestamp": at,
                "role": trace(db, "messages", mid)[0]["role"],
                "text": content[:500],
            }
            for mid, actor, at, content in context_rows(db, chat, ref)
        ]
        now = timestamp()
        eligible = not event or (
            doc.get("promotedAt") and now - (doc.get("lastHitAt") or 0) >= COOLDOWN
        )
        return {
            "id": key,
            "source": ref,
            "available": bool(messages),
            "messages": messages,
            "reinforced": bool(messages and eligible)
            and use(db, key, now, promoted=event),
        }
