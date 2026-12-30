"""Single synthetic model batch plus local evidence validation and incremental indexing."""

import json
import os
import sys
import tempfile
from pathlib import Path

from vec_memory import incremental, reflection
from vec_memory.cognition import process
from vec_memory.embedding import QueryEncoder
from vec_memory.messages import ingest
from vec_memory.protocol import SCHEMA, recall
from vec_memory.state import timestamp
from vec_memory.storage import connect


def check(file):
    config = json.loads(file.read_bytes())
    os.environ["VEC_LLM_KEY"] = config["llmApiKey"]
    os.environ["VEC_EMBED_KEY"] = config["embedApiKey"]
    model = reflection.Provider(
        {"endpoint": config["llmBaseURL"], "model": config["llmModel"], "timeout": 60}
    )
    embed = QueryEncoder(
        {
            "endpoint": config["embedBaseURL"],
            "model": config["embedModel"],
            "dimensions": int(config["embedDimensions"]),
            "revision": config.get("embedRevision", ""),
            "timeout": 12,
            "indexMessages": True,
            "indexEvents": True,
        }
    )
    now = timestamp()
    texts = [
        "我每周三都去练小提琴。",
        "我今天参加了春季音乐会，演奏了两首小提琴曲。",
        "我已经连续六周去乐团排练了。",
        "我觉得自己还是很喜欢参加合奏。",
    ]
    scope = {"kind": "private", "id": "demo"}
    with (
        tempfile.TemporaryDirectory() as temp,
        connect(Path(temp) / "test.sqlite", "demo", init=True) as db,
    ):
        db.executescript(SCHEMA)
        messages = [
            {
                "messageId": f"test-{i}",
                "conversationId": "private:demo",
                "scope": scope,
                "actorId": "sample",
                "role": "user",
                "timestamp": now - (len(texts) - i) * 86400000,
                "text": text,
            }
            for i, text in enumerate(texts)
        ]
        assert ingest(db, messages)["accepted"] == len(texts)
        process(db, reflect=True, encoder=embed)
        assert reflection.tick(db, model, embed)
        status = db.execute(
            "SELECT status,accepted,rejected,error FROM analysis_jobs"
        ).fetchone()
        print("analysis", status, flush=True)
        assert status[0] == "completed" and status[1] > 0
        kinds = dict(db.execute("SELECT kind,count(*) FROM reflections GROUP BY kind"))
        print("accepted", kinds, flush=True)
        for kind, content, refs, origin in db.execute(
            "SELECT kind,content,refs,origin FROM reflections"
        ):
            ids = [ref["id"] for ref in json.loads(refs)]
            assert ids and set(ids) <= {m["messageId"] for m in messages}
            if kind == "statement":
                assert content in texts and origin == "self-report"
            elif kind == "impression":
                assert origin == "impression"
            else:
                assert kind == "event" and origin == "event-summary"
        for _ in range(len(texts) + kinds.get("event", 0)):
            assert incremental.tick(db, embed)
        counts = dict(
            db.execute(
                "select kind,count(*) from document_vectors where vector is not null group by kind"
            )
        )
        print("indexed", counts, flush=True)
        assert counts.get("message") == len(texts) and counts.get(
            "event", 0
        ) == kinds.get("event", 0)
        result = recall(
            db,
            "demo",
            "test",
            {
                "purpose": "query",
                "query": "乐器训练与舞台演出",
                "scope": scope,
                "debug": True,
                "displayOnly": True,
            },
            None,
            embed,
        )
        assert (
            result["debug"].get("incrementalCandidates", 0) > 0
            and result["items"]
            and not result["receiptId"]
        )
        assert all(
            r["chatKey"] == "private:demo"
            for item in result["items"]
            for r in item["sourceRefs"]
        )
        print(
            "incremental candidates",
            result["debug"]["incrementalCandidates"],
            flush=True,
        )


if __name__ == "__main__":
    check(Path(sys.argv[1]))
