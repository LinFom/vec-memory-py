"""Exercise the installed QQ hook with a synthetic isolated Python HTTP server."""

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import uvicorn

from vec_memory.api import create_app
from vec_memory.continuity import TIME, write
from vec_memory.messages import ingest
from vec_memory.state import timestamp
from vec_memory.storage import connect


def seed(db):
    scope = {"kind": "group", "id": "43210"}
    chat = "group:43210"
    at = timestamp() - 50000
    msgs = [
        {
            "messageId": f"m{i}",
            "actorId": "10101",
            "role": "user",
            "scope": scope,
            "conversationId": chat,
            "timestamp": at + i,
            "text": v,
        }
        for i, v in enumerate(
            [
                "我报名考驾照",
                "我喝七分糖",
                "我现在喝无糖",
                *(["闲聊"] * 301),
                "终于通过了",
            ]
        )
    ]
    msgs[-1]["replyTo"] = "m0"
    assert ingest(db, msgs)["accepted"] == len(msgs)
    for i, value in enumerate(("七分糖", "无糖")):
        write(
            db,
            TIME,
            {
                "scope": scope,
                "actorId": "10101",
                "attribute": "奶茶甜度",
                "value": value,
                "messageId": "m" + str(i + 1),
                "operationId": "s" + str(i),
            },
        )
    with db:
        db.execute(
            "CREATE TABLE archive(kind TEXT,line INTEGER,identifier TEXT,raw BLOB)"
        )
        for i in range(2):
            event = {
                "id": str(i),
                "title": "旅行攻略",
                "evidenceIds": ["m" + str(i)],
                "chatKey": chat,
                "fromTs": at,
                "toTs": at + 100,
            }
            db.execute(
                "INSERT INTO archive VALUES('events',?,?,?)",
                (i, str(i), json.dumps(event)),
            )
            db.execute(
                "INSERT INTO recalled_history VALUES(?,?,NULL,'episodic','旅行攻略','[]',?)",
                ("event:" + str(i), chat, at + i),
            )


def run(plugin):
    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        db = Path(tmp) / "test.sqlite"
        with connect(db, "test", init=True):
            pass
        token = secrets.token_hex()
        app = create_app(db, "test", token, background=False)
        with connect(db, "test") as con:
            seed(con)
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            subprocess.run(
                ["node", Path(__file__).with_suffix(".mjs"), plugin, url],
                env={**os.environ, "QQ_AGENT_DATA_DIR": tmp, "VEC_TOKEN": token},
                timeout=30,
                check=True,
            )
            with connect(db, "test", readonly=True) as con:
                assert not con.execute("select 1 from receipts").fetchone()
        finally:
            server.should_exit = True
            thread.join()


if __name__ == "__main__":
    run(sys.argv[1])
