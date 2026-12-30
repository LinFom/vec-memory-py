from datetime import datetime

from .storage import digest, insert_message


def string(v, size=200):
    if not isinstance(v, str) or not v.strip() or len(v.encode("utf-16-le")) > 2 * size:
        raise ValueError("invalid string")
    return v.strip()


def scope(v):
    if not isinstance(v, dict) or v.get("kind") not in (
        "private",
        "group",
        "game",
        "channel",
    ):
        raise ValueError("invalid scope")
    return {"kind": v["kind"], "id": string(v.get("id"), 180)}


def normalize(raw):
    m = {
        k: string(raw.get(k))
        for k in ("messageId", "actorId", "conversationId", "role")
    }
    ts = raw.get("timestamp")
    if isinstance(ts, str):
        ts = int(datetime.fromisoformat(ts).timestamp() * 1000)
    body = raw.get("text")
    if (
        type(ts) not in (int, float)
        or not 0 < ts < 2**53
        or m["role"] not in ("user", "assistant", "system", "tool")
        or not isinstance(body, str)
        or len(body.encode("utf-16-le", "surrogatepass")) > 200000
    ):
        raise ValueError("invalid message")
    m.update(scope=scope(raw.get("scope")), timestamp=ts, text=body)
    if "mentions" in raw:
        items = raw["mentions"]
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError("invalid mentions")
        m["mentions"] = [
            string(x.get("actorId") if isinstance(x, dict) else x) for x in items
        ]
    if raw.get("replyTo") is not None:
        m["replyTo"] = string(raw["replyTo"])
    return m


def ingest(db, messages, reminder_zone=None):
    from .capture import capture
    from .state import ProtocolError

    counts = {"written": 0, "replayed": 0, "rejected": 0}
    results = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        for raw in messages:
            raw = raw if isinstance(raw, dict) else {}
            try:
                m = normalize(raw)
                fp = digest(m)
            except (ValueError, OverflowError, OSError):
                results.append(
                    {
                        "messageId": raw.get("messageId"),
                        "status": "invalid",
                        "code": "INVALID_MESSAGE",
                        "error": "invalid message",
                    }
                )
                continue
            mid = m["messageId"]
            old = db.execute(
                "SELECT fingerprint FROM messages WHERE id=?", (mid,)
            ).fetchone()
            if not old:
                insert_message(db, m, fp)
                db.execute("INSERT INTO jobs VALUES(?,'pending')", (mid,))
                results.append({"messageId": mid, "status": "accepted"})
            elif old[0] == fp:
                results.append({"messageId": mid, "status": "duplicate"})
            else:
                results.append(
                    {
                        "messageId": mid,
                        "status": "conflict",
                        "code": "MESSAGE_CONFLICT",
                        "error": "messageId already used",
                    }
                )
            if reminder_zone and results[-1]["status"] != "conflict":
                try:
                    outcome = capture(db, m, reminder_zone)
                    if outcome:
                        counts[outcome] += 1
                except (ProtocolError, ValueError, OverflowError, OSError):
                    counts["rejected"] += 1
    statuses = [r["status"] for r in results]
    return {
        "ok": True,
        "accepted": statuses.count("accepted"),
        "duplicates": statuses.count("duplicate"),
        "rejected": statuses.count("conflict") + statuses.count("invalid"),
        "results": results,
        "reminderCapture": counts,
    }
