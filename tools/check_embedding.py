"""Use only synthetic inputs with the existing embedding endpoint, never user content."""

import json
import os
import tempfile
from pathlib import Path

from vec_memory.embedding import QueryEncoder
from vec_memory.incremental import tick
from vec_memory.messages import ingest
from vec_memory.protocol import SCHEMA
from vec_memory.recent import query, write
from vec_memory.storage import connect


def check(settings):
    config = json.loads(settings.read_bytes())
    os.environ["VEC_EMBED_KEY"] = config["embedApiKey"]
    provider = QueryEncoder(
        {
            "endpoint": config["embedBaseURL"],
            "model": config["embedModel"],
            "dimensions": int(config["embedDimensions"]),
            "revision": config.get("embedRevision", ""),
            "indexRecent": True,
            "timeout": 10,
        }
    )
    scope = {"kind": "private", "id": "demo"}
    with (
        tempfile.TemporaryDirectory() as tmp,
        connect(Path(tmp) / "probe.sqlite", "demo", init=True) as db,
    ):
        db.executescript(SCHEMA)
        msg = {
            "scope": scope,
            "conversationId": "private:demo",
            "actorId": "example",
            "role": "user",
            "timestamp": 123456,
            "messageId": "sample",
            "text": "周末在阳台种了一盆薄荷。",
        }
        ingest(db, [msg])
        write(
            db,
            {
                "scope": scope,
                "operationId": "test",
                "evidenceIds": ["sample"],
                "title": "阳台种植",
                "detail": msg["text"],
                "tags": ["植物"],
            },
        )
        assert tick(db, provider) == 1
        row = db.execute("select length(vector) from recent_vectors").fetchone()
        if not row[0]:
            raise ValueError("No document embedding")
        assert tick(db, provider) == 0
        result = query(
            db,
            {"scope": scope, "query": "最近栽培了什么香草", "mode": "semantic"},
            provider,
        )
        assert len(result["items"]) == 1 and not result.get("degraded")
        print(
            "PASS",
            provider.identity["model"],
            row[0] // 4,
            round(result["items"][0]["score"], 3),
        )


if __name__ == "__main__":
    import sys

    check(Path(sys.argv[1]))
