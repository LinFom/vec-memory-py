"""Optional trigram acceleration. Short strings use the exact scope scan."""

import json


def build_index(db):
    # External-content table keeps the message body in one place. Messages are append-only.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
              body,content='messages',content_rowid='rowid',tokenize='trigram case_sensitive 1')""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS index_message AFTER INSERT ON messages BEGIN
          INSERT INTO message_fts(rowid,body) VALUES(new.rowid,new.body);
        END""")
        db.execute("INSERT INTO message_fts(message_fts) VALUES('rebuild')")
        db.execute(
            "INSERT INTO message_fts(message_fts,rank) VALUES('integrity-check',1)"
        )


def search(db, kind, sid, query, limit=10, *, indexed=True):
    if not query or not 1 <= limit <= 100:
        raise ValueError("expected a query and limit between 1 and 100")
    params = [kind, sid, query]
    candidates = "messages m"
    if (
        indexed
        and len(query) >= 3
        and "\x00" not in query
        and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='message_fts'"
        ).fetchone()
    ):
        candidates = "message_fts(?) f CROSS JOIN messages m ON m.rowid=f.rowid"
        params.insert(0, '"' + query.replace('"', '""') + '"')
    rows = db.execute(
        f"""
        SELECT m.payload,j.raw FROM {candidates} LEFT JOIN journals j
        ON j.stream='messages' AND j.seq=m.seq
        WHERE m.scope_kind=? AND m.scope_id=? AND instr(m.body,?)>0
        ORDER BY m.time DESC,m.rowid DESC LIMIT ?""",
        (*params, limit),
    )
    return [
        json.loads(payload) if payload else json.loads(raw)["data"]["message"]
        for payload, raw in rows
    ]
