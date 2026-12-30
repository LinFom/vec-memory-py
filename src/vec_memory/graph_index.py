"""Disposable graph summaries over an immutable prefix. Late replies are resolved on read."""

import json
from collections import Counter

from .archive import trace
from .workspace import key

DAY = 86400000


def stream(db, chat, after=0):
    sql = """SELECT m.id,m.scope_kind,m.scope_id,m.actor,m.time,m.payload,j.raw
         FROM messages m LEFT JOIN journals j ON j.stream='messages' AND j.seq=m.seq WHERE m.rowid>?"""
    args = [after]
    if chat:
        sql += " AND m.scope_kind=? AND m.scope_id=?"
        args.extend(chat.split(":", 1))
    for mid, kind, sid, actor, at, payload, raw in db.execute(
        sql + " ORDER BY m.rowid", args
    ):
        m = json.loads(payload) if payload else json.loads(raw)["data"]["message"]
        yield mid, kind + ":" + sid, actor, at, m


def target(db, room, rid):
    rows = trace(db, "messages", rid)
    if rows and rows[0]["role"] == "user" and key(rows[0]["scope"]) == room:
        return rows[0]["actorId"]


def summarize(db, chat, after):
    groups = {}
    counts = Counter()
    pending = []

    def add(room, actor, other, mid, at):
        if other == actor:
            return
        k = (room, actor, other, int(at // DAY))
        if k not in groups:
            groups[k] = [0, at, at, []]
        r = groups[k]
        r[0] += 1
        r[1] = min(r[1], at)
        r[2] = max(r[2], at)
        if len(r[3]) < 8:
            r[3].append(mid)

    for mid, room, actor, at, m in stream(db, chat, after):
        counts[room] += 1
        if m["role"] != "user":
            continue
        add(room, actor, None, mid, at)
        targets = set(m.get("mentions", []))
        if m.get("replyTo"):
            other = target(db, room, m["replyTo"])
            if other:
                targets.add(other)
            else:
                pending.append((room, mid, actor, at, m["replyTo"], list(targets)))
        for other in sorted(targets):
            add(room, actor, other, mid, at)
    return groups, counts, pending


def build(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table in ("graph_daily", "graph_pending", "graph_counts", "graph_snapshot"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute(
            "CREATE TABLE graph_daily(chat TEXT,actor TEXT,other TEXT,day INTEGER,n INTEGER,first INTEGER,last INTEGER,refs TEXT)"
        )
        db.execute(
            "CREATE TABLE graph_pending(chat TEXT,mid TEXT,actor TEXT,at INTEGER,rid TEXT,mentions TEXT)"
        )
        db.execute("CREATE TABLE graph_counts(chat TEXT PRIMARY KEY,n INTEGER)")
        db.execute("CREATE TABLE graph_snapshot(tail INTEGER,id TEXT)")
        groups, counts, pending = summarize(db, None, 0)
        db.executemany(
            "INSERT INTO graph_daily VALUES(?,?,?,?,?,?,?,?)",
            (
                (*k, n, first, last, json.dumps(refs))
                for k, (n, first, last, refs) in groups.items()
            ),
        )
        db.execute("CREATE INDEX graph_room ON graph_daily(chat)")
        db.executemany("INSERT INTO graph_counts VALUES(?,?)", counts.items())
        db.executemany(
            "INSERT INTO graph_pending VALUES(?,?,?,?,?,?)",
            ((*row[:-1], json.dumps(row[-1])) for row in pending),
        )
        db.execute(
            "INSERT INTO graph_snapshot SELECT rowid,id FROM messages ORDER BY rowid DESC LIMIT 1"
        )
        return {
            "messages": sum(counts.values()),
            "daily": len(groups),
            "pending": len(pending),
        }


def read(db, chat):
    after = 0
    condition = " WHERE chat=?" if chat else ""
    args = (chat,) if chat else ()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='graph_snapshot'").fetchone():
        marker = db.execute(
            "SELECT tail FROM graph_snapshot JOIN messages m ON m.rowid=tail AND m.id=graph_snapshot.id"
        ).fetchone()
        if marker:
            after = marker[0]
    groups, counts, pending = summarize(db, chat, after)
    count = sum(counts.values())
    unresolved = len(pending)
    if after:
        count += db.execute(
            "SELECT coalesce(sum(n),0) FROM graph_counts" + condition, args
        ).fetchone()[0]
        for room, mid, actor, at, rid, mentions in db.execute(
            "SELECT * FROM graph_pending" + condition, args
        ):
            other = target(db, room, rid)
            if not other:
                unresolved += 1
            elif other != actor and other not in json.loads(mentions):
                k = (room, actor, other, int(at // DAY))
                row = groups.setdefault(k, [0, at, at, []])
                row[0] += 1
                row[1] = min(at, row[1])
                row[2] = max(at, row[2])
                row[3] = [mid, *row[3]][:8]

    def rows():
        if after:
            for room, actor, other, day, n, first, last, refs in db.execute(
                "SELECT * FROM graph_daily" + condition + " ORDER BY rowid", args
            ):
                extra = groups.pop((room, actor, other, day), None)
                evidence = json.loads(refs)
                if extra:
                    n += extra[0]
                    first = min(first, extra[1])
                    last = max(last, extra[2])
                    evidence = (evidence + extra[3])[:8]
                yield room, actor, other, n, first, last, evidence
        for (room, actor, other, _), values in groups.items():
            yield room, actor, other, *values

    return count, unresolved, rows()
