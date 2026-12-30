import json

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from vec_memory.api import create_app
from vec_memory.embedding import QueryEncoder
from vec_memory.messages import ingest
from vec_memory.protocol import SCHEMA
from vec_memory.storage import connect
from vec_memory.vectors import VectorIndex, matrix_path, publish

CONFIG = {"model": "example", "dimensions": 2, "endpoint": "http://localhost:9876/v1"}
SCOPE = {"kind": "group", "id": "a"}
URL = "/api/v1/spaces/demo/"
GEN = "f" * 32


@pytest.fixture
def db(tmp_path):
    source = tmp_path / "demo"
    root = source / "legacy/data/memory-vec"
    folder = root / "vector-generations" / GEN
    folder.mkdir(parents=True)
    identity = json.dumps(QueryEncoder(CONFIG).identity)
    (root / "vector-active.json").write_text(
        json.dumps({"version": 1, "encoding": identity, "generation": GEN})
    )
    (folder / "index.json").write_text(
        json.dumps(
            {
                "version": 1,
                "slots": 5,
                "alive": 4,
                "dim": 2,
                "encoding": identity,
                "model": "example",
            }
        )
    )
    vecs = np.asarray([[1, 0], [0.8, 0.6], [1, 0], [1, 0], [1, 0]], dtype="<f4")
    vecs.tofile(folder / "vectors.bin")
    rows = [
        {
            "slot": i,
            "id": str(i),
            "kind": "hour" if i != 3 else "event",
            "text": value,
            "state": "alive",
            "dim": 2,
            "embedDim": 2,
            "norm": 1,
            "pipeline": "normalized-v1",
            "model": "example",
            "sourceHash": "a1",
            "chatKey": "group:b" if i == 2 else "group:a",
            "when": 100,
        }
        for i, value in enumerate(
            ["茉莉花茶", "下午泡一杯", "其它群的茉莉花茶", "已撤销的事件"]
        )
    ]
    rows.append({"slot": 4, "state": "deleted"})
    (folder / "meta.jsonl").write_text("\n".join(map(json.dumps, rows)))
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True) as con:
        con.executescript(SCHEMA)
        ingest(
            con,
            [
                {
                    "scope": {"kind": "group", "id": k},
                    "text": "泡茉莉花茶",
                    "actorId": "user",
                    "timestamp": 20,
                    "role": "user",
                    "messageId": k,
                    "conversationId": k,
                }
                for k in ["a", "b"]
            ],
        )
    r = publish(source, file)
    assert r["count"] == 3 and r["excluded"] == 1
    return file


def client(db, encoder=None):
    return TestClient(
        create_app(db, "demo", "test", encoder),
        headers={"Authorization": "Bearer test"},
    )


def test_hybrid(db):
    def handler(request):
        assert json.loads(request.content)["input"][0].endswith("Query:平时喝什么")
        return httpx.Response(200, json={"data": [{"embedding": [1, 0]}]})

    c = client(db, QueryEncoder(CONFIG, httpx.MockTransport(handler)))
    body = {"scope": SCOPE, "query": "平时喝什么", "debug": True}
    r = c.post(URL + "recall", json=body).json()
    assert [it["text"] for it in r["items"]] == ["茉莉花茶", "下午泡一杯"]
    assert r["debug"]["vectorMethod"] == "embedding"
    body["query"] = "茉莉花茶"
    r = c.post(URL + "doctor/preview", json=body).json()
    assert r["debug"]["vectorMethod"] == "local-centroid"
    assert r["receiptId"] is None
    assert all(
        ref["chatKey"] == "group:a" for it in r["items"] for ref in it["sourceRefs"]
    )
    assert (
        c.post(URL + "recall", json={**body, "actorIds": ["nobody"]}).json()["items"]
        == []
    )
    r = c.post(URL + "recall", json={**body, "mode": "keyword"}).json()
    assert [it["text"] for it in r["items"]] == ["泡茉莉花茶"]


@pytest.mark.parametrize(
    "broken",
    [
        "matrix",
        "catalog",
        "timeout",
        "identity",
        "zero",
        "rate_limit",
        "malformed",
        "missing",
    ],
)
def test_fallback(db, broken):
    def fail(request):
        if broken == "rate_limit":
            return httpx.Response(429, headers={"Retry-After": "60"})
        if broken == "malformed":
            return httpx.Response(200, content=b"not JSON")
        if broken == "zero":
            return httpx.Response(200, json={"data": [{"embedding": [0, 0]}]})
        if broken != "timeout":
            pytest.fail("must not contact provider")
        raise httpx.ReadTimeout("offline")

    config = CONFIG if broken != "identity" else {**CONFIG, "revision": "changed"}
    with connect(db, "demo") as con, con:
        if broken in ("matrix", "missing"):
            info = json.loads(
                con.execute("SELECT data FROM vector_manifest").fetchone()[0]
            )
            matrix = matrix_path(db, info["checksum"])
            if broken == "missing":
                matrix.unlink()
            else:
                matrix.write_bytes(b"")
        if broken == "catalog":
            con.execute("UPDATE vector_catalog SET entries='[]'")
    c = client(db, QueryEncoder(config, httpx.MockTransport(fail)))
    result = c.post(URL + "recall", json={"query": "茉莉花茶", "scope": SCOPE}).json()
    assert result["degraded"]["demo"] in (
        "encoding_mismatch",
        "corrupt_index",
        "embedding_unavailable",
    )
    assert result["items"][0]["text"] == "泡茉莉花茶"


def test_invalid_publish_does_not_replace(db):
    source = db.parent / "demo"
    (
        source / "legacy/data/memory-vec/vector-generations" / GEN / "vectors.bin"
    ).write_bytes(b"")
    with pytest.raises(ValueError):
        publish(source, db)
    with connect(db, "demo", readonly=True) as con:
        assert VectorIndex(db, "demo", con).info["count"] == 3


def test_incremental_uses_one_query(db):
    from vec_memory.incremental import tick

    calls = []

    def handler(request):
        data = json.loads(request.content)
        calls.append(data["input"][0])
        return httpx.Response(200, json={"data": [{"embedding": [1, 0]}]})

    encoder = QueryEncoder(
        {**CONFIG, "indexRecent": True}, httpx.MockTransport(handler)
    )
    c = client(db, encoder)
    msg = {
        "messageId": "new",
        "actorId": "u",
        "role": "user",
        "timestamp": 1234567,
        "scope": SCOPE,
        "conversationId": "group:a",
        "text": "周末种了一盆薄荷",
    }
    c.post(URL + "messages", json={"messages": [msg]}).raise_for_status()
    saved = c.post(
        URL + "recent-memory",
        json={
            "scope": SCOPE,
            "title": "阳台种植",
            "detail": msg["text"],
            "tags": ["植物"],
            "operationId": "plant",
            "evidenceIds": ["new"],
        },
    )
    saved.raise_for_status()
    with connect(db, "demo") as con:
        assert tick(con, encoder) == 1
        assert tick(con, encoder) == 0
    assert calls == ["阳台种植\n周末种了一盆薄荷\n植物"]
    query = {"scope": SCOPE, "query": "种的什么香草"}
    c.post(URL + "doctor/preview", json=query).raise_for_status()
    assert len(calls) == 1
    found = c.post(URL + "recall", json=query).json()
    assert any(
        i["layer"] == "recent" and i["localId"] == saved.json()["id"]
        for i in found["items"]
    )
    assert len(calls) == 2
    assert calls[-1].startswith("Instruct:")
    assert not c.post(
        URL + "recent-memory/query",
        json={**query, "scope": {"kind": "group", "id": "b"}, "mode": "semantic"},
    ).json()["items"]
    assert len(calls) == 2


def test_shutdown_releases_vector_mapping(db):
    matrix = next(db.parent.glob("*.f32"))
    c = client(db)
    for _ in range(2):
        with c:
            result = c.post(
                URL + "doctor/preview", json={"scope": SCOPE, "query": "茉莉花茶"}
            ).json()
            assert result["debug"]["vectorMethod"] == "local-centroid"
        moved = matrix.rename(matrix.with_suffix(".closed"))
        moved.rename(matrix)


def test_offline_local_rebuild_resumes_and_swaps_only_complete_matrix(db, monkeypatch):
    from tools.rebuild_local_vl import rebuild
    from vec_memory.local_vl import LocalEncoder

    calls = []
    encoder = LocalEncoder({})

    def encode(_, text, document):
        assert document
        calls.append(text)
        return [1.0] + [0.0] * 2047

    monkeypatch.setattr(encoder, "encode", encode)
    assert not rebuild(db, "demo", encoder, 1)["published"]
    with connect(db, "demo", readonly=True) as con:
        previous = VectorIndex(db, "demo", con)
        assert previous.info["dimensions"] == 2
    report = rebuild(db, "demo", encoder)
    assert report["dimensions"] == 2048 and len(calls) == 3
    assert matrix_path(db, previous.info["checksum"]).exists()
    with connect(db, "demo", readonly=True) as con:
        index = VectorIndex(db, "demo", con)
        assert not index.error and index.info["encoding"] == encoder.encoding
    assert rebuild(db, "demo", encoder) == report and len(calls) == 3
