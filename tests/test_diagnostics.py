import httpx
import pytest
from fastapi.testclient import TestClient
from test_protocol import FACT, MSG, SCOPE, URL

from vec_memory.api import create_app
from vec_memory.embedding import QueryEncoder
from vec_memory.retrieval import build_index
from vec_memory.storage import connect


def test_read_only_diagnostics(tmp_path):
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True) as db:
        build_index(db)
    calls = []

    def fail(request):
        calls.append(request)
        raise httpx.ConnectTimeout("private provider error")

    encoder = QueryEncoder(
        {"endpoint": "http://localhost", "model": "mock", "dimensions": 2},
        httpx.MockTransport(fail),
    )
    c = TestClient(
        create_app(file, "demo", "test", encoder, background=False),
        headers={"Authorization": "Bearer test"},
    )
    c.put(URL + "entities/a", json={"displayName": "Alice"}).raise_for_status()
    c.post(URL + "messages", json={"messages": [MSG]}).raise_for_status()
    c.post(URL + "memories", json=FACT).raise_for_status()
    with connect(file, "demo") as db, db:
        with pytest.raises(httpx.ConnectTimeout):
            encoder.encode(db, "something")
        db.execute("DROP TRIGGER index_message")
        db.execute("UPDATE claims SET refs=? ", ('[{"type":"message","id":"absent"}]',))
        db.execute("INSERT INTO jobs VALUES('missing','pending')")

    def snapshot():
        with connect(file, "demo", readonly=True) as db:
            return list(db.iterdump())

    before = snapshot()
    result = c.get(URL + "doctor")
    assert result.status_code == 200
    data = result.json()
    assert data["readOnly"]
    assert {"MODEL_FAILED", "QUEUE_BLOCKED", "MISSING_EVIDENCE", "FTS_LAG"} <= {
        r["code"] for r in data["checks"]
    }
    assert data["evidence"]["missing"] == {"claims": 1}
    assert "private provider error" not in result.text
    preview = c.post(
        URL + "doctor/preview",
        json={
            "scope": SCOPE,
            "purpose": "automatic",
            "preview": False,
            "query": "喝茶",
        },
    ).json()
    assert preview["receiptId"] is None
    assert len(calls) == 1 and before == snapshot()
