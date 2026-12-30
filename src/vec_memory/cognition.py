"""Local first-person statements. Impressions are derived separately and always cite evidence."""

import asyncio
import json
import logging
import re
import sqlite3
from collections import defaultdict
from contextlib import asynccontextmanager

from .storage import connect, digest

SCHEMA = """
CREATE INDEX IF NOT EXISTS job_status ON jobs(state);
CREATE TABLE IF NOT EXISTS statements(
 message TEXT PRIMARY KEY REFERENCES messages(id),chat TEXT,actor TEXT,topic TEXT,
 value TEXT,at INTEGER,form TEXT);
CREATE INDEX IF NOT EXISTS statement_scope ON statements(chat,actor,topic,at DESC);
CREATE TABLE IF NOT EXISTS impressions(
 chat TEXT,actor TEXT,topic TEXT,at INTEGER,content TEXT,confidence REAL,support TEXT,counter TEXT,
 PRIMARY KEY(chat,actor,topic,at));
"""
NAME = re.compile(
    r"(?:以后|今后|从现在起)?(?:请)?(?:就)?(?:叫我|称呼我为|喊我)([\w·]{1,20}?)(?:吧|就好)?"
)
LIKE = re.compile(
    r"我(?:现在|最近)?(?:真的|很|特别|非常|最)?(不再喜欢|不喜欢|喜欢|讨厌)([\w·]{1,32}?)(?:了)?"
)
HISTORICAL = re.compile("曾经|以前|之前|过去|变化|当时|历史|原来")
ADDRESS = re.compile("称呼|喊我|叫我|叫什|怎么叫|怎么喊")
DAY = 86400000


def extract(content):
    value = content.strip().rstrip("。！!").strip()
    if re.search("是不是|如果|要是|可能|也许|大概|假如|开玩笑|[吗么呢]$", value):
        return None
    name = NAME.fullmatch(value)
    if name and not re.search(
        "起床|帮忙|一下|干嘛|吃饭|回来|过去|干什么|什么|怎么", name[1]
    ):
        return "称呼", name[1], "address"
    pref = LIKE.fullmatch(value)
    if pref and not re.search("还是|但是|不过|以前|曾经|因为|所以|的话", pref[2]):
        return pref[2], pref[1], "preference"
    return None


def refresh_impressions(db, chat, actor, topic):
    # Recompute this one timeline so a late message cannot replace a newer correction.
    rows = db.execute(
        """SELECT message,value,at FROM statements
        WHERE chat=? AND actor=? AND topic=? AND form='preference' ORDER BY at,message""",
        (chat, actor, topic),
    )
    days = {}
    db.execute(
        "DELETE FROM impressions WHERE chat=? AND actor=? AND topic=?",
        (chat, actor, topic),
    )
    for mid, value, at in rows:
        days[int(at // DAY)] = (mid, value)
        # Count at most one independent statement per UTC day within a 30-day window.
        days = {day: item for day, item in days.items() if day > int(at // DAY) - 30}
        support = [i for i, v in days.values() if v == value]
        counter = [i for i, v in days.values() if v != value]
        if len(support) < 2 or len(counter) >= len(support):
            continue
        confidence = round((len(support) + 1) / (len(days) + 2), 3)
        db.execute(
            "INSERT OR REPLACE INTO impressions VALUES(?,?,?,?,?,?,?,?)",
            (
                chat,
                actor,
                topic,
                at,
                f"近期似乎持续{value}{topic}",
                confidence,
                json.dumps(support),
                json.dumps(counter),
            ),
        )


def process(db, batch=64, reflect=False, encoder=None):
    from .incremental import schedule

    if not db.execute("SELECT 1 FROM jobs WHERE state='pending' LIMIT 1").fetchone():
        return 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """SELECT m.id,m.scope_kind,m.scope_id,m.actor,m.time,m.body,m.payload
            FROM jobs j JOIN messages m ON m.id=j.id WHERE j.state='pending'
            ORDER BY j.rowid LIMIT ?""",
            (batch,),
        ).fetchall()
        touched = set()
        windows = defaultdict(list)
        for mid, kind, sid, actor, at, body, payload in rows:
            chat = kind + ":" + sid
            result = (
                extract(body)
                if payload and json.loads(payload)["role"] == "user"
                else None
            )
            if (reflect or encoder) and payload:
                m = json.loads(payload)
                if m["role"] == "user" and m["text"].strip():
                    schedule(db, encoder, "message", mid, chat, actor)
                    if reflect:
                        windows[(chat, m["conversationId"])].append(mid)
            if result:
                topic, value, form = result
                db.execute(
                    "INSERT OR IGNORE INTO statements VALUES(?,?,?,?,?,?,?)",
                    (mid, chat, actor, topic, value, at, form),
                )
                if form == "preference":
                    touched.add((chat, actor, topic))
            db.execute("UPDATE jobs SET state='done' WHERE id=?", (mid,))
        if windows:
            from .reflection import enqueue

            for (room, _), ids in windows.items():
                for start in range(0, len(ids), 20):
                    enqueue(db, "reflection", room, ids[start : start + 20])
        for key in touched:
            refresh_impressions(db, *key)
    return len(rows)


def lifespan_for(file, space, enabled, gate, encoder=None, provider=None):
    from . import incremental, work

    def tick(dense):
        with gate.use() as available:
            if not available:
                return 0
            with connect(file, space) as db:
                if dense == "work":
                    return work.tick(db, encoder)
                if dense == "model":
                    from .reflection import tick as analyze

                    return analyze(db, provider, encoder)
                return (
                    incremental.tick(db, encoder)
                    if dense
                    else process(
                        db,
                        reflect=bool(provider and provider.automatic),
                        encoder=encoder,
                    )
                )

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def worker(dense=False):
            while not stop.is_set():
                try:
                    if await asyncio.to_thread(tick, dense):
                        continue
                except (sqlite3.Error, ValueError):
                    logging.getLogger(__name__).exception("Memory processing failed")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except TimeoutError:
                    pass

        tasks = [asyncio.create_task(worker())] if enabled else []
        if enabled:
            tasks.append(asyncio.create_task(worker("work")))
        if enabled and provider:
            tasks.append(asyncio.create_task(worker("model")))
        if enabled and encoder and (encoder.index_recent or encoder.index_kinds):
            tasks.append(asyncio.create_task(worker(True)))
        try:
            yield
        finally:
            stop.set()
            await asyncio.gather(*tasks)
            for model in (provider, encoder):
                if client := getattr(model, "client", None):
                    client.close()

    return lifespan


def cognition(db, chat, actors, query, limit):
    if not query:
        return []
    history = bool(HISTORICAL.search(query))
    address = bool(ADDRESS.search(query))
    groups = defaultdict(list)
    results = []
    rows = db.execute(
        """SELECT actor,topic,value,at,message,form FROM statements
        WHERE chat=? AND (?=0 OR actor IN (SELECT value FROM json_each(?)))
          AND ((form='address' AND ?=1) OR (form='preference' AND (instr(?,topic)>0 OR ? IN ('喜好','偏好','喜欢什么'))))
        ORDER BY at DESC,message DESC""",
        (chat, len(actors), json.dumps(actors), address, query, query),
    )
    for actor, topic, value, at, mid, form in rows:
        groups[(actor, topic, form)].append((value, at, mid))
    for (actor, topic, form), versions in groups.items():
        if len(results) >= limit:
            break
        latest = versions[0]
        for value, at, mid in versions[:limit] if history else [latest]:
            label = "此前" if mid != latest[2] else "最近一次"
            content = "希望被称呼为" + value if form == "address" else value + topic
            refs = [
                {
                    "type": "message",
                    "id": mid,
                    "reporterId": actor,
                    "chatKey": chat,
                    "fromTs": at,
                    "toTs": at,
                }
            ]
            results.append(
                (
                    "statement:" + mid,
                    "profile",
                    label + "本人表示" + content,
                    refs,
                    {"origin": "self-report", "validFrom": at},
                )
            )
            if len(results) >= limit:
                break
        if form != "preference" or len(results) >= limit:
            continue
        record = db.execute(
            """SELECT content,confidence,support,counter FROM impressions
            WHERE chat=? AND actor=? AND topic=? AND at=?""",
            (chat, actor, topic, latest[1]),
        ).fetchone()
        if record and latest[2] in json.loads(record[2]):
            refs = [
                {
                    "type": "message",
                    "id": i,
                    "chatKey": chat,
                    "reporterId": actor,
                    "stance": stance,
                }
                for stance, ids in zip(("support", "counter"), record[2:], strict=True)
                for i in json.loads(ids)
            ]
            results.append(
                (
                    "impression:" + digest([actor, chat, topic, latest[1]]),
                    "subject",
                    "主观印象：" + record[0],
                    refs,
                    {"origin": "impression", "confidence": record[1]},
                )
            )
    return results
