"""V1 time-qualified observations and evidence-backed reminder delivery."""

import json
import re
from contextlib import nullcontext
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .archive import trace
from .messages import scope, string
from .state import ProtocolError, check, timestamp
from .storage import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations(op TEXT PRIMARY KEY, fingerprint TEXT, chat TEXT, record TEXT);
CREATE INDEX IF NOT EXISTS observations_chat ON observations(chat);
CREATE TABLE IF NOT EXISTS reminders(key TEXT PRIMARY KEY, receipt TEXT,item TEXT,expires INTEGER, delivered INTEGER);
"""
STATUSES = ("observed", "planned", "completed", "cancelled")
HOUR = 3600000


def valid(ok):
    check(ok, "INVALID_OBSERVATION")


def instant(v):
    if type(v) is int and 0 <= v <= 8640000000000000:
        return v
    valid(
        isinstance(v, str)
        and re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d{1,3})?)?(?:Z|[+-]\d\d:\d\d)", v
        )
    )
    return round(datetime.fromisoformat(v).timestamp() * 1000)


def iso(at):
    return (
        datetime.fromtimestamp(at / 1000, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def records(db, chat):
    # Journals precede native operations. Keep deletes in order for as-of reads.
    for (raw,) in db.execute(
        "SELECT raw FROM journals WHERE stream='observations' ORDER BY seq"
    ):
        data = json.loads(raw)["data"]
        if data["chatKey"] == chat:
            yield data["record"]
    for (row,) in db.execute(
        "SELECT record FROM observations WHERE chat=? ORDER BY rowid", (chat,)
    ):
        yield json.loads(row)


def evidence(db, mid, s, now):
    rows = trace(db, "messages", mid)
    if (
        rows
        and rows[0]["scope"] == s
        and rows[0]["role"] == "user"
        and rows[0]["timestamp"] <= now
    ):
        return rows[0]
    return None


def observe(db, body, *, imported=False):
    op = string(body.get("operationId"))
    s = scope(body.get("scope"))
    chat = s["kind"] + ":" + s["id"]
    fp = digest(body)
    nested = db.in_transaction
    with nullcontext() if nested else db:
        if not nested:
            db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            """SELECT fingerprint,record FROM observations WHERE op=?
           UNION ALL SELECT fingerprint,json_extract(cast(raw as text),'$.data.record') FROM journals
           WHERE stream='observations' AND operation=?""",
            (op, op),
        ).fetchone()
        if old:
            if old[0] != fp:
                raise ProtocolError(
                    "OPERATION_CONFLICT", "Observation operation changed", 409
                )
            row = json.loads(old[1])
            return {k: row[k] for k in ("revision", "key", "recordedAt")} | {
                "replayed": True
            }
        r = body.get("record")
        valid(
            isinstance(r, dict)
            and r.get("protocol") == "vec-memory/record@1"
            and r.get("kind") == "vec-memory.observation"
            and r.get("operation") == "put"
            and r.get("schemaVersion") in (1, 2)
            and (imported or "recordedAt" not in r)
            and "extensions" not in r
        )
        k = r.get("key")
        valid(isinstance(k, dict))
        key = {"namespace": string(k.get("namespace"), 256), "id": string(k.get("id"))}
        latest = None
        for previous in records(db, chat):
            if previous["key"] == key:
                latest = previous
        if r.get("revision") != (latest["revision"] + 1 if latest else 1):
            raise ProtocolError("OBSERVATION_CONFLICT", "Unexpected revision", 409)
        if latest and latest["operation"] == "delete":
            raise ProtocolError("OBSERVATION_DELETED", "Observation deleted", 409)
        p = r.get("payload")
        valid(isinstance(p, dict) and p.get("status") in STATUSES)
        now = instant(r.get("recordedAt")) if imported else timestamp()
        if imported and latest:
            valid(now >= instant(latest["recordedAt"]))
        payload = {
            "scope": s,
            "subject": string(p.get("subject")),
            "predicate": string(p.get("predicate"), 100),
            "status": p["status"],
            "amount": None,
        }
        if latest:
            valid(
                all(
                    latest["payload"][field] == payload[field]
                    for field in ("subject", "predicate")
                )
            )
        for field in ("effectiveFrom", "effectiveUntil", "occurredAt", "dueAt"):
            payload[field] = (
                instant(p[field])
                if p.get(field) is not None
                else (now if field == "effectiveFrom" else None)
            )
        valid(
            payload["effectiveUntil"] is None
            or payload["effectiveUntil"] > payload["effectiveFrom"]
        )
        amount = p.get("amount")
        if amount is not None:
            valid(
                isinstance(amount, dict)
                and type(amount.get("value")) is int
                and abs(amount["value"]) < 2**53
            )
            payload["amount"] = {
                "unit": string(amount.get("unit"), 60),
                "value": amount["value"],
            }
        refs = r.get("references")
        valid(isinstance(refs, list) and 1 <= len(refs) <= 20)
        texts = []
        sources = []
        for ref in refs:
            valid(
                isinstance(ref, dict)
                and isinstance(ref.get("key"), dict)
                and ref["key"].get("namespace") == key["namespace"]
                and ref.get("relation") == "vec-memory.evidence"
                and ref.get("revision") == 1
            )
            mid = string(ref["key"].get("id"))
            msg = evidence(db, mid, s, now)
            valid(msg)
            texts.append(msg["text"])
            sources.append(
                {
                    "key": {"namespace": key["namespace"], "id": mid},
                    "revision": 1,
                    "relation": "vec-memory.evidence",
                }
            )
        if r["schemaVersion"] == 2:
            if "duePrecision" in p:
                valid(
                    p["duePrecision"] in ("day", "minute")
                    and payload["dueAt"] is not None
                )
                zone = string(p.get("timeZone", "UTC"))
                try:
                    ZoneInfo(zone)
                except ZoneInfoNotFoundError:
                    valid(False)
                payload.update(duePrecision=p["duePrecision"], timeZone=zone)
            if "reminder" in p:
                reminder = p["reminder"]
                valid(
                    isinstance(reminder, dict) and type(reminder.get("enabled")) is bool
                )
                label = string(reminder.get("label"), 160)
                valid(any(label in t for t in texts))
                payload["reminder"] = {"enabled": reminder["enabled"], "label": label}
        result = {"key": key, "revision": r["revision"], "recordedAt": iso(now)}
        value = (
            {
                field: r[field]
                for field in ("protocol", "schemaVersion", "kind", "operation")
            }
            | result
            | {"payload": payload, "references": sources}
        )
        db.execute(
            "INSERT INTO observations VALUES(?,?,?,?)",
            (op, fp, chat, json.dumps(value)),
        )
        return result


def query(db, s, q):
    valid(isinstance(q, dict))
    chat = s["kind"] + ":" + s["id"]
    asof = instant(q.get("asOf", timestamp()))
    effective = instant(q.get("effectiveAt", asof))
    op = q.get("operation", "list")
    unit = string(q.get("unit"), 60) if op == "sum" else None
    status = q.get("status") or ("planned" if q.get("due") else None)
    order = q.get("order", "dueAt" if q.get("due") else "occurredAt")
    direction = q.get("direction", "asc")
    offset, limit = q.get("offset", 0), q.get("limit", 20)
    valid(
        op in ("count", "list", "sum")
        and (status is None or status in STATUSES)
        and order in ("dueAt", "occurredAt", "effectiveFrom")
        and direction in ("asc", "desc")
        and type(offset) is int
        and offset >= 0
        and type(limit) is int
        and 1 <= limit <= 50
    )
    ranges = {}
    for key in ("due", "occurred"):
        if q.get(key) is not None:
            interval = q[key]
            valid(isinstance(interval, dict))
            lo, hi = instant(interval.get("from")), instant(interval.get("to"))
            valid(lo < hi)
            ranges[key + "At"] = (lo, hi)
    filters = {
        k: string(q[k], 100 if k == "predicate" else 200)
        for k in ("subject", "predicate")
        if q.get(k) is not None
    }
    active = {}
    for r in records(db, chat):
        if instant(r["recordedAt"]) <= asof and (
            r["operation"] == "delete" or r["payload"]["effectiveFrom"] <= effective
        ):
            active[(r["key"]["namespace"], r["key"]["id"])] = r
    rows = []
    missing = invalid = total = 0
    for r in active.values():
        if r["operation"] == "delete":
            continue
        p = r["payload"]
        if (
            p.get("effectiveUntil") is not None and effective >= p["effectiveUntil"]
        ) or any(p.get(k) != v for k, v in filters.items()):
            continue
        if (p["status"] != status if status else p["status"] == "cancelled") or any(
            p.get(k) is None or not lo <= p[k] < hi for k, (lo, hi) in ranges.items()
        ):
            continue
        if not r.get("references") or not all(
            evidence(db, ref["key"]["id"], s, asof) for ref in r["references"]
        ):
            missing += 1
            continue
        if op == "sum":
            amount = p.get("amount")
            if not amount or amount["unit"] != unit:
                invalid += 1
            else:
                total += amount["value"]
        rows.append(r)

    def sort_key(row):
        v = row["payload"].get(order)
        return (
            v is None,
            (v or 0) * (-1 if direction == "desc" else 1),
            row["key"]["namespace"],
            row["key"]["id"],
        )

    rows.sort(key=sort_key)
    aggregate = None
    if not missing and not invalid:
        aggregate = {"count": len(rows), "sum": str(total)}.get(op)
    return {
        "mode": "observations",
        "coverage": "recorded-observations",
        "asOf": asof,
        "effectiveAt": effective,
        "operation": op,
        "aggregate": aggregate,
        "unit": unit,
        "matches": len(rows) + missing,
        "missingEvidence": missing,
        "invalidAmounts": invalid,
        "records": rows[offset : offset + limit],
        "nextOffset": offset + limit if offset + limit < len(rows) else None,
    }


def reserve_due(db, space, chat, now, receipt):
    kind, sid = chat.split(":", 1)
    page = {
        "asOf": now,
        "due": {"from": max(0, now - 26 * HOUR), "to": now + HOUR},
        "limit": 50,
    }
    while True:
        result = query(db, {"kind": kind, "id": sid}, page)
        for r in result["records"]:
            p = r["payload"]
            if r["schemaVersion"] != 2 or not p.get("reminder", {}).get("enabled"):
                continue
            due = p["dueAt"]
            if p.get("duePrecision") == "day":
                zone = ZoneInfo(p["timeZone"])
                day = datetime.fromtimestamp(due / 1000, zone).date()
                if day != datetime.fromtimestamp(now / 1000, zone).date():
                    continue
                when = str(day) + "（" + p["timeZone"] + "，仅日期）"
            else:
                if due < now - 6 * HOUR:
                    continue
                when = iso(due)
            key = digest([chat, r["key"], r["revision"]])
            if db.execute(
                """SELECT 1 FROM journals WHERE stream='reminder-deliveries' AND operation=?
                UNION ALL SELECT 1 FROM reminders WHERE key=? AND (delivered IS NOT NULL OR expires>?)""",
                (key, key, now),
            ).fetchone():
                continue
            local = "observation:" + digest([r["key"], r["revision"]])
            item = space + ":" + local
            db.execute(
                "INSERT OR REPLACE INTO reminders VALUES(?,?,?,?,NULL)",
                (key, receipt, item, now + 60000),
            )
            return {
                "id": item,
                "spaceId": space,
                "localId": local,
                "layer": "observation",
                "text": "到期事项（" + when + "）：" + p["reminder"]["label"],
                "sourceRefs": [
                    {"type": "message", "id": ref["key"]["id"], "chatKey": chat}
                    for ref in r["references"]
                ],
            }
        if result["nextOffset"] is None:
            return None
        page["offset"] = result["nextOffset"]
