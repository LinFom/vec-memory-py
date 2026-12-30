"""Consolidation coverage for immutable imported logs and incremental Python jobs."""

import hashlib
import json
from bisect import bisect_right

from .messages import scope
from .state import check

STATE = "consolidation-state"
SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_messages(id TEXT PRIMARY KEY,chat TEXT,stamp INTEGER,kind TEXT);
CREATE INDEX IF NOT EXISTS processed_range ON processed_messages(chat,stamp);
CREATE TABLE IF NOT EXISTS repairs(chat TEXT,start INTEGER,end INTEGER,through INTEGER,PRIMARY KEY(chat,start,end));
"""


def import_state(db, root):
    file = root / "consolidate/state.json"
    if not file.is_file():
        return
    raw = file.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("chats"), dict):
        raise TypeError("Invalid consolidation state")
    for row in data["chats"].values():
        if (
            not isinstance(row, dict)
            or any(
                type(row.get(k, 0)) is not int
                for k in ("lastTs", "freshTs", "freshFrom")
            )
            or not isinstance(row.get("repairs", {}), dict)
        ):
            raise ValueError("Invalid consolidation cursor")
    sha = hashlib.sha256(raw).hexdigest()
    old = db.execute(
        "SELECT checksum FROM archive_files WHERE kind=?", (STATE,)
    ).fetchone()
    if old and old[0] != sha:
        raise ValueError("Consolidation state changed")
    if not old:
        db.execute("INSERT INTO archive VALUES(?,1,?,?)", (STATE, STATE, raw))
        db.execute("INSERT INTO archive_files VALUES(?,?)", (STATE, sha))


def cursor(db, chat):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='archive'").fetchone():
        row = db.execute(
            "SELECT raw FROM archive WHERE kind=? AND line=1", (STATE,)
        ).fetchone()
        if row:
            return json.loads(row[0])["chats"].get(chat, {})
    return {}


def bounds(p):
    start, end = p.get("from"), p.get("to")
    check(
        type(start) is int
        and type(end) is int
        and -(2**53) < start < end < 2**53
        and end - start <= 604800000
    )
    return start, end


def inspect(db, p, *, include_ids=False):
    s = scope(p.get("scope"))
    chat = s["kind"] + ":" + s["id"]
    start, end = bounds(p)
    if not db.in_transaction:
        db.execute("BEGIN")
    old = cursor(db, chat)
    last = old.get("lastTs", 0)
    fresh = old.get("freshTs", 0)
    repair = old.get("repairs", {}).get(f"{start}-{end}", 0)
    repaired = db.execute(
        "SELECT through FROM repairs WHERE chat=? AND start=? AND end=?",
        (chat, start, end),
    ).fetchone()
    repair = max(repair, repaired[0] if repaired else 0)
    windows = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='archive'").fetchone():
        for (raw,) in db.execute("SELECT raw FROM archive WHERE kind='events'"):
            event = json.loads(raw)
            if (
                event.get("chatKey") == chat
                and event.get("toTs", -1) >= start
                and event.get("fromTs", end) < end
            ):
                windows.append((event["fromTs"], event["toTs"]))
    for (raw,) in db.execute(
        "SELECT refs FROM reflections WHERE chat=? AND kind='event' AND stamp>=?",
        (chat, start),
    ):
        refs = json.loads(raw)
        if refs and (lo := min(r["fromTs"] for r in refs)) < end:
            windows.append((lo, max(r["toTs"] for r in refs)))
    starts = []
    ends = []
    for lo, hi in sorted(windows):
        starts.append(lo)
        ends.append(max(ends[-1], hi) if ends else hi)
    n = pending = eligible = 0
    ids = []
    for mid, at, done in db.execute(
        """SELECT m.id,m.time,p.kind FROM messages m
        LEFT JOIN journals j ON j.stream='messages' AND j.seq=m.seq
        LEFT JOIN processed_messages p ON p.id=m.id AND p.chat=?
        WHERE m.scope_kind=? AND m.scope_id=? AND m.time>=? AND m.time<?
        AND coalesce(json_extract(cast(m.payload as text),'$.role'),json_extract(cast(j.raw as text),'$.data.message.role'))='user'
        ORDER BY m.time,m.rowid""",
        (chat, s["kind"], s["id"], start, end),
    ):
        n += 1
        if done:
            continue
        if at > last:
            if not old.get("freshFrom", fresh + 1) <= at <= fresh:
                pending += 1
            continue
        i = bisect_right(starts, at) - 1
        if at > repair and (i < 0 or ends[i] < at):
            eligible += 1
            if include_ids:
                ids.append(mid)
    report = {
        "messages": n,
        "events": len(windows),
        "pending": pending,
        "eligible": eligible,
        "repairedThrough": repair,
        "cursor": last,
        "freshCursor": fresh,
    }
    if include_ids:
        report["ids"] = ids
    return report
