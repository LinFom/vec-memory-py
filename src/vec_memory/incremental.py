"""Incremental index of consented recent-memory documents, partitioned by encoding."""

import json

import httpx
import numpy as np

from .state import timestamp
from .storage import digest
from .vectors import unit

SCHEMA = """
CREATE TABLE IF NOT EXISTS message_images(
 id TEXT PRIMARY KEY REFERENCES messages(id),sha TEXT NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS document_vectors(
 encoding TEXT,kind TEXT,id TEXT,chat TEXT,actor TEXT,source TEXT,vector BLOB,retry_at INTEGER,attempts INTEGER,error TEXT,
 PRIMARY KEY(encoding,kind,id));
CREATE INDEX IF NOT EXISTS pending_vectors ON document_vectors(encoding,retry_at) WHERE vector IS NULL;
CREATE INDEX IF NOT EXISTS chat_vectors ON document_vectors(encoding,chat,actor);
CREATE TABLE IF NOT EXISTS recent_vectors(
 encoding TEXT,id TEXT,chat TEXT,source TEXT,vector BLOB,retry_at INTEGER,
 PRIMARY KEY(encoding,id));
CREATE INDEX IF NOT EXISTS recent_chat ON recent_vectors(encoding,chat);
"""


def document(row):
    return "\n".join([row["title"], row["detail"], *row["tags"]])


def pending(db, encoder):
    now = timestamp()
    for (raw,) in db.execute(
        "SELECT raw FROM journals WHERE stream='recent-memory' ORDER BY seq"
    ):
        row = json.loads(raw)["data"]
        if row["kind"] != "record" or row["project"] != "space-owner":
            continue
        old = db.execute(
            "SELECT source,vector IS NOT NULL,retry_at FROM recent_vectors WHERE encoding=? AND id=?",
            (encoder.encoding, row["id"]),
        ).fetchone()
        content = document(row)
        fp = digest(content)
        if old and old[0] == fp and (old[1] or old[2] > now):
            continue
        yield row, fp, content


def tick(db, encoder):
    item = next(pending(db, encoder), None) if encoder.index_recent else None
    if not item:
        return index_next(db, encoder)
    row, fp, content = item
    try:
        vector = encoder.encode(db, content, document=True)
        value = unit(vector, encoder.identity["dimensions"] or len(vector)).tobytes()
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
    ):
        value = None
    with db:
        db.execute(
            "INSERT OR REPLACE INTO recent_vectors VALUES(?,?,?,?,?,?)",
            (
                encoder.encoding,
                row["id"],
                row["chatKey"],
                fp,
                value,
                0 if value else timestamp() + 30000,
            ),
        )
    return 1


def scores(db, chat, encoder, query, docs):
    rows = db.execute(
        "SELECT id,source,vector FROM recent_vectors WHERE encoding=? AND chat=? AND vector IS NOT NULL",
        (encoder.encoding, chat),
    ).fetchall()
    if not rows:
        return None
    q = encoder.encode(db, query)
    vec = unit(q, encoder.identity["dimensions"] or len(q))
    result = {}
    for key, fp, raw in rows:
        if (
            key not in docs
            or docs[key]["chatKey"] != chat
            or fp != digest(document(docs[key]))
        ):
            continue
        v = np.frombuffer(raw, dtype="<f4")
        if v.shape == vec.shape and np.isfinite(v).all():
            score = float(np.dot(v, vec))
            if score >= (0.65 if getattr(encoder, "local_vl", False) else 0.25):
                result[key] = score
    return result


def schedule(db, encoder, kind, mid, chat, actor):
    if not encoder or kind not in getattr(encoder, "index_kinds", ()):
        return
    db.execute(
        """INSERT OR IGNORE INTO document_vectors(encoding,kind,id,chat,actor,retry_at,attempts)
                  VALUES(?,?,?,?,?,0,0)""",
        (encoder.encoding, kind, mid, chat, actor),
    )


def read_doc(db, kind, mid, chat, actor):
    if kind == "message":
        from .archive import trace

        rows = trace(db, "messages", mid)
        if not rows:
            return
        m = rows[0]
        if (
            m["role"] != "user"
            or m["actorId"] != actor
            or m["scope"]["kind"] + ":" + m["scope"]["id"] != chat
        ):
            return
        refs = [
            {
                "type": "message",
                "id": mid,
                "reporterId": actor,
                "chatKey": chat,
                "fromTs": m["timestamp"],
                "toTs": m["timestamp"],
            }
        ]
        image = db.execute(
            "SELECT sha FROM message_images WHERE id=?", (mid,)
        ).fetchone()
        if image:
            refs[0]["imageSha256"] = image[0]
        return m["text"] or ("[图片]" if image else ""), refs, m["conversationId"]
    row = db.execute(
        "SELECT content,refs FROM reflections WHERE kind='event' AND id=? AND chat=? AND actor=?",
        (mid, chat, actor),
    ).fetchone()
    if row:
        return row[0], json.loads(row[1]), None


def index_next(db, encoder):
    kinds = getattr(encoder, "index_kinds", ())
    if not kinds:
        return 0
    row = db.execute(
        """SELECT kind,id,chat,actor,attempts FROM document_vectors
        WHERE encoding=? AND (vector IS NULL OR retry_at!=0) AND retry_at<=? AND attempts<4
        AND kind IN (SELECT value FROM json_each(?)) ORDER BY retry_at,rowid LIMIT 1""",
        (encoder.encoding, timestamp(), json.dumps(kinds)),
    ).fetchone()
    if not row:
        return 0
    kind, mid, chat, actor, attempts = row
    doc = read_doc(db, kind, mid, chat, actor)
    value = None
    error = None
    try:
        if not doc or not doc[0].strip():
            raise ValueError("No document")
        if (
            getattr(encoder, "local_vl", False)
            and doc[1]
            and doc[1][0].get("imageSha256")
        ):
            import base64

            raw = db.execute(
                "SELECT data FROM message_images WHERE id=? AND sha=?",
                (mid, doc[1][0]["imageSha256"]),
            ).fetchone()
            if not raw:
                raise ValueError("image changed")
            vector = encoder.encode(
                db,
                doc[0][:1024].replace("[图片]", "").strip(),
                document=True,
                image=base64.b64encode(raw[0]).decode(),
            )
        else:
            vector = encoder.encode(db, doc[0][:1024], document=True)
        value = unit(vector, encoder.identity["dimensions"] or len(vector)).tobytes()
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
    ) as exc:
        error = type(exc).__name__
    with db:
        db.execute("BEGIN IMMEDIATE")
        if read_doc(db, kind, mid, chat, actor) != doc:
            return 1
        db.execute(
            """UPDATE document_vectors SET vector=coalesce(?,vector),source=coalesce(?,source),error=?,retry_at=?,attempts=attempts+1
            WHERE kind=? AND id=? AND encoding=? AND attempts=?""",
            (
                value,
                digest(doc) if value else None,
                error,
                0 if value else timestamp() + 30000 * (2**attempts),
                kind,
                mid,
                encoder.encoding,
                attempts,
            ),
        )
    return 1


def nearest(db, encoder, chat, query, body, limit):
    kinds = getattr(encoder, "index_kinds", ())
    if not kinds:
        return []
    actors = body.get("actorIds", [])
    cursor = db.execute(
        """SELECT kind,id,actor,source,vector FROM document_vectors
            WHERE encoding=? AND chat=? AND vector IS NOT NULL AND kind IN (SELECT value FROM json_each(?))
            AND (?=0 OR actor IN (SELECT value FROM json_each(?)))""",
        (encoder.encoding, chat, json.dumps(kinds), len(actors), json.dumps(actors)),
    )
    threshold = 0.65 if getattr(encoder, "local_vl", False) else 0.5
    best = []
    vec = None
    while batch := cursor.fetchmany(512):
        if vec is None:
            raw = encoder.encode(db, query)
            vec = unit(raw, encoder.identity["dimensions"] or len(raw))
        valid = [r for r in batch if len(r[4]) == vec.nbytes]
        if not valid:
            continue
        matrix = np.frombuffer(b"".join(r[4] for r in valid), dtype="<f4").reshape(
            len(valid), -1
        )
        scores = np.einsum("ij,j->i", matrix, vec)
        best.extend(
            (float(scores[i]), *valid[i][:4])
            for i in np.flatnonzero(np.isfinite(scores) & (scores >= threshold))
        )
        best = sorted(best, reverse=True)[: max(20, limit * 4)]
    found = []
    for score, kind, mid, actor, source in best:
        doc = read_doc(db, kind, mid, chat, actor)
        if not doc or digest(doc) != source:
            continue
        content, refs, conversation = doc
        if (
            body.get("conversationId")
            and conversation != body["conversationId"]
            and (
                conversation
                or not all(
                    db.execute(
                        "SELECT 1 FROM messages WHERE id=? AND conversation=?",
                        (r["id"], body["conversationId"]),
                    ).fetchone()
                    for r in refs
                )
            )
        ):
            continue
        if body.get("purpose") == "automatic" and content.strip() == query:
            continue
        if kind == "message":
            if db.execute(
                """SELECT 1 FROM statements s JOIN statements n ON n.chat=s.chat AND n.actor=s.actor
                 AND n.topic=s.topic AND n.form=s.form AND (n.at,n.message)>(s.at,s.message) WHERE s.message=?""",
                (mid,),
            ).fetchone():
                continue
            if refs and refs[0].get("imageSha256"):
                content = f"【历史图片，消息 {mid}】" + content.replace("[图片]", "")
            local = "message:" + mid
        else:
            local = "reflection:" + mid
            content = "【事件摘要】" + content
        found.append((local, content, refs, score))
        if len(found) >= limit:
            break
    return found
