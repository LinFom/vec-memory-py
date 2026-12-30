import pytest
from test_protocol import MSG, SCOPE, URL, client

from vec_memory.historical import ingest_document, validate
from vec_memory.storage import connect

ORIGIN = {
    "kind": "historical-import",
    "verified": False,
    "source": {"locator": "sample:1"},
}
ENTRY = {
    "id": "example",
    "text": "喜欢香草",
    "scope": SCOPE,
    "origin": ORIGIN,
    "actorId": "a",
    "evidenceIds": ["m1"],
}
DOC = {
    "contract": "vec-memory/import@1",
    "spaceId": "demo",
    "origin": ORIGIN,
    "entries": [ENTRY],
    "messages": [{**MSG, "timestamp": "2026-11-07T00:00:00Z"}],
}


def test_validate():
    assert validate(DOC)["ok"]
    for changes, code in [
        ({"embedding": []}, "FORBIDDEN_VECTOR_FIELD"),
        ({"origin": {**ORIGIN, "verified": True}}, "INVALID_FIELD"),
        (
            {"actorId": " ", "subject": {"kind": "person", "id": "a"}},
            "UNATTRIBUTED_PERSON",
        ),
        ({"evidenceIds": ["absent"]}, "UNRESOLVED_EVIDENCE"),
        ({"subject": {"id": "😀" * 101}}, "INVALID_FIELD"),
    ]:
        report = validate({**DOC, "entries": [{**ENTRY, **changes}]})
        assert not report["ok"] and report["errors"][0]["code"] == code


def test_atomic_history(tmp_path):
    path = tmp_path / "test.sqlite"
    with connect(path, "demo", init=True) as db:
        for changes in (
            {"spaceId": "other"},
            {"entries": [{**ENTRY, "actorId": "other"}]},
            {"entries": [{**ENTRY, "scope": {"kind": "group", "id": "other"}}]},
        ):
            with pytest.raises(ValueError):
                ingest_document(db, {**DOC, **changes})
            assert not db.execute("SELECT 1 FROM messages").fetchall()
        unknown = {**ENTRY, "id": "unknown", "text": "喜欢香草但未署名"}
        del unknown["actorId"]
        result = ingest_document(db, {**DOC, "entries": [ENTRY, unknown]})
        assert result["entriesWritten"] == 2 and result["summary"]["unattributed"] == [
            "unknown"
        ]
        assert not ingest_document(db, DOC)["entriesWritten"]
        with pytest.raises(ValueError, match="Entry conflict"):
            ingest_document(db, {**DOC, "entries": [{**ENTRY, "text": "不同"}]})
        assert not db.execute("SELECT 1 FROM jobs").fetchall()
    c = client(path)

    def recall(purpose):
        return c.post(
            URL + "recall",
            json={"scope": SCOPE, "query": "香草", "purpose": purpose, "preview": True},
        ).json()["items"]

    items = recall("query")
    assert len(items) == 1 and items[0]["unverified"] and "未核验" in items[0]["text"]
    assert not recall("automatic")
