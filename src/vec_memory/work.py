"""Durable v1 jobs. Workers resume from committed children, never from a client retry."""

import json
import sqlite3
from collections import defaultdict
from uuid import uuid4

from . import coverage, reflection
from .messages import scope, string
from .observations import iso
from .retrieval import build_index
from .state import ProtocolError, check, timestamp
from .storage import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS work(
 id TEXT PRIMARY KEY, op TEXT UNIQUE, fingerprint TEXT, kind TEXT, created INTEGER, body TEXT,
 status TEXT, result TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS work_open ON work(status,created);
CREATE TABLE IF NOT EXISTS work_children(parent TEXT,child TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS work_vectors(parent TEXT,encoding TEXT,kind TEXT,id TEXT,
 PRIMARY KEY(parent,encoding,kind,id));
"""


def describe(db, jid):
    row = db.execute(
        "SELECT op,fingerprint,kind,created,body,status,result,error FROM work WHERE id=?",
        (jid,),
    ).fetchone()
    if not row:
        return reflection.describe(db, jid)
    op, fp, kind, created, raw, status, result, error = row
    options = json.loads(raw)
    return {
        "id": jid,
        "type": kind,
        "createdAt": iso(created),
        "fingerprint": fp,
        "options": {
            k: v for k, v in options.items() if k not in ("type", "operationId")
        },
        "status": status,
        **({"operationId": op} if op else {}),
        **({"result": json.loads(result)} if result else {}),
        **({"error": error} if error else {}),
    }


def submit(db, body, enabled, provider, encoder):
    kind = body.get("type")
    check(kind in ("index", "consolidate", "history-lexical"), "INVALID_JOB")
    op = string(body["operationId"]) if "operationId" in body else None
    fp = digest(body)
    if "scope" in body:
        scope(body["scope"])
    if body.get("sharedSpaceIds"):
        raise ProtocolError("FORBIDDEN", "Cross-space jobs disabled", 403)
    if "repair" in body:
        check(
            kind == "consolidate"
            and "scope" in body
            and isinstance(body["repair"], dict),
            "INVALID_JOB",
        )
        coverage.bounds(body["repair"])
    if "reembedEvents" in body:
        check(kind == "index" and type(body["reembedEvents"]) is bool, "INVALID_JOB")
    if "limit" in body:
        check(type(body["limit"]) is int and 1 <= body["limit"] <= 100, "INVALID_JOB")
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT id,fingerprint FROM work WHERE op=?", (op,)).fetchone()
        if old:
            if fp != old[1]:
                raise ProtocolError("OPERATION_CONFLICT", "Job operation conflict", 409)
            jid = old[0]
        else:
            if not enabled:
                raise ProtocolError(
                    "WORKER_DISABLED", "Background processing disabled", 503
                )
            if kind == "consolidate" and not provider:
                raise ProtocolError("LLM_UNCONFIGURED", "Model unavailable")
            if kind == "index" and (
                not encoder
                or not encoder.index_kinds
                or (body.get("reembedEvents") and "event" not in encoder.index_kinds)
            ):
                raise ProtocolError(
                    "EMBED_UNCONFIGURED", "Enable the requested document indexing first"
                )
            jid = str(uuid4())
            db.execute(
                "INSERT INTO work VALUES(?,?,?,?,?,?,'queued',NULL,NULL)",
                (jid, op, fp, kind, timestamp(), json.dumps(body)),
            )
        return {"jobId": jid, "job": describe(db, jid)}


def chat_of(p):
    if "scope" in p:
        s = scope(p["scope"])
        return s["kind"] + ":" + s["id"]


def windows(db, p):
    chat = chat_of(p)
    excluded = {
        mid
        for (
            mid,
        ) in db.execute("""SELECT j.value FROM analysis_jobs a,json_each(a.ids) j
      WHERE a.kind!='relations' AND a.status IN ('queued','running')""")
    }
    if "repair" in p:
        report = coverage.inspect(
            db,
            {"scope": p["scope"], **{k: p["repair"][k] for k in ("from", "to")}},
            include_ids=True,
        )
        for mid in report["ids"]:
            if mid not in excluded:
                conv = db.execute(
                    "SELECT conversation FROM messages WHERE id=?", (mid,)
                ).fetchone()[0]
                yield chat, conv, mid
        return
    rooms = (
        [chat.split(":", 1)]
        if chat
        else db.execute("SELECT DISTINCT scope_kind,scope_id FROM messages")
    )
    for kind, sid in rooms:
        room = kind + ":" + sid
        cursor = coverage.cursor(db, room)
        fresh = cursor.get("freshTs", 0)
        for mid, conv in db.execute(
            """SELECT m.id,m.conversation FROM messages m LEFT JOIN journals j ON j.stream='messages' AND j.seq=m.seq
            WHERE m.scope_kind=? AND m.scope_id=? AND m.time>? AND m.time<=? AND m.time NOT BETWEEN ? AND ?
            AND NOT EXISTS (SELECT 1 FROM processed_messages x WHERE x.id=m.id)
            AND coalesce(json_extract(cast(m.payload as text),'$.role'),json_extract(cast(j.raw as text),'$.data.message.role'))='user'
            ORDER BY m.time,m.rowid""",
            (
                kind,
                sid,
                cursor.get("lastTs", 0),
                timestamp(),
                cursor.get("freshFrom", fresh + 1),
                fresh,
            ),
        ):
            if mid not in excluded:
                yield room, conv, mid


def prepare(db, jid, p, encoder):
    if p["type"] == "consolidate":
        groups = defaultdict(list)
        limit = p.get("limit", 8)

        def enqueue(room, ids):
            child = reflection.enqueue(db, "consolidate", room, ids, {"parent": jid})
            db.execute("INSERT INTO work_children VALUES(?,?)", (jid, child))

        for room, conv, mid in windows(db, p):
            batch = groups[room, conv]
            batch.append(mid)
            if len(batch) == 20:
                enqueue(room, batch)
                batch.clear()
                limit -= 1
                if not limit:
                    break
        for (room, _), batch in groups.items():
            if limit and batch:
                enqueue(room, batch)
                limit -= 1
    else:
        if not encoder or not encoder.index_kinds:
            raise ValueError("Missing encoder")
        chat = chat_of(p)
        for kind in encoder.index_kinds:
            if kind == "message":
                query = """SELECT m.id,m.scope_kind||':'||m.scope_id AS room,m.actor FROM messages m
                LEFT JOIN journals j ON j.stream='messages' AND j.seq=m.seq
                WHERE coalesce(json_extract(cast(m.payload as text),'$.role'),json_extract(cast(j.raw as text),'$.data.message.role'))='user' AND trim(m.body)!=''"""
            elif kind == "event":
                query = (
                    "SELECT id,chat AS room,actor FROM reflections WHERE kind='event'"
                )
            else:
                continue
            db.execute(
                f"""INSERT OR IGNORE INTO document_vectors(encoding,kind,id,chat,actor,retry_at,attempts)
                SELECT ?,?,v.id,v.room,v.actor,0,0 FROM ({query}) v WHERE (? IS NULL OR v.room=?)""",
                (encoder.encoding, kind, chat, chat),
            )
            if kind == "event" and p.get("reembedEvents"):
                db.execute(
                    "UPDATE document_vectors SET attempts=0,retry_at=-1,error=NULL WHERE encoding=? AND kind=? AND (? IS NULL OR chat=?)",
                    (encoder.encoding, kind, chat, chat),
                )
            db.execute(
                "UPDATE document_vectors SET attempts=0,retry_at=-1,error=NULL WHERE encoding=? AND kind=? AND (vector IS NULL OR retry_at!=0) AND attempts>=4 AND (? IS NULL OR chat=?)",
                (encoder.encoding, kind, chat, chat),
            )
            db.execute(
                "INSERT INTO work_vectors SELECT ?,encoding,kind,id FROM document_vectors WHERE encoding=? AND kind=? AND (vector IS NULL OR retry_at!=0) AND (? IS NULL OR chat=?)",
                (jid, encoder.encoding, kind, chat, chat),
            )
    db.execute("UPDATE work SET status='running' WHERE id=?", (jid,))


def advance(db, jid, p, encoder):
    if p["type"] == "consolidate":
        rows = db.execute(
            """SELECT a.status,a.position,a.accepted,a.rejected FROM analysis_jobs a JOIN work_children w ON w.child=a.id WHERE w.parent=?""",
            (jid,),
        ).fetchall()
        if any(r[0] in ("running", "queued") for r in rows):
            return 0
        failed = sum(r[0] != "completed" for r in rows)
        result = {
            "processed": len(rows) - failed,
            "failedWindows": failed,
            "messages": sum(r[1] for r in rows),
            "accepted": sum(r[2] for r in rows),
            "rejected": sum(r[3] for r in rows),
        }
        if not failed and "repair" in p:
            start, end = coverage.bounds(p["repair"])
            last = db.execute(
                """SELECT max(m.time) FROM work_children w JOIN analysis_jobs a ON a.id=w.child JOIN json_each(a.ids) x JOIN messages m ON m.id=x.value WHERE w.parent=?""",
                (jid,),
            ).fetchone()[0]
            if (
                last
                and not coverage.inspect(
                    db, {"scope": p["scope"], "from": start, "to": end}
                )["eligible"]
            ):
                db.execute(
                    "INSERT OR REPLACE INTO repairs VALUES(?,?,?,?)",
                    (chat_of(p), start, end, last),
                )
    else:
        if (
            not encoder
            or db.execute(
                "SELECT 1 FROM work_vectors WHERE parent=? AND (encoding!=? OR kind NOT IN (SELECT value FROM json_each(?)))",
                (jid, encoder.encoding, json.dumps(encoder.index_kinds)),
            ).fetchone()
        ):
            raise ValueError("Encoding changed")
        n, done, failed = db.execute(
            """SELECT count(*),count(v.vector) FILTER (WHERE v.retry_at=0),count(*) FILTER (WHERE (v.vector IS NULL OR v.retry_at!=0) AND (v.attempts>=4 OR v.id IS NULL))
            FROM work_vectors w LEFT JOIN document_vectors v USING(encoding,kind,id) WHERE w.parent=?""",
            (jid,),
        ).fetchone()
        if n > done + failed:
            return 0
        result = {"processed": done, "failed": failed}
    db.execute(
        "UPDATE work SET status=?,result=?,error=? WHERE id=?",
        (
            "failed" if failed else "completed",
            json.dumps(result),
            "PROCESSING_FAILED" if failed else None,
            jid,
        ),
    )
    return 1


def tick(db, encoder):
    row = db.execute(
        """SELECT id,status,body FROM work WHERE status IN ('running','queued') ORDER BY created,rowid LIMIT 1"""
    ).fetchone()
    if not row:
        return 0
    jid, status, raw = row
    p = json.loads(raw)
    try:
        if p["type"] == "history-lexical":
            build_index(db)
            with db:
                db.execute(
                    "UPDATE work SET status='completed',result=? WHERE id=?",
                    (
                        json.dumps(
                            {
                                "indexed": db.execute(
                                    "SELECT count(*) FROM messages"
                                ).fetchone()[0]
                            }
                        ),
                        jid,
                    ),
                )
        else:
            if (
                status == "running"
                and p["type"] == "consolidate"
                and db.execute(
                    "SELECT 1 FROM work_children w JOIN analysis_jobs a ON a.id=w.child WHERE w.parent=? AND a.status IN ('running','queued')",
                    (jid,),
                ).fetchone()
            ):
                return 0
            with db:
                db.execute("BEGIN IMMEDIATE")
                if status == "queued":
                    prepare(db, jid, p, encoder)
                return advance(db, jid, p, encoder)
    except (sqlite3.Error, ValueError, KeyError, TypeError, ProtocolError) as exc:
        with db:
            db.execute(
                "UPDATE work SET status='failed',error=? WHERE id=?",
                (type(exc).__name__, jid),
            )
    return 1
