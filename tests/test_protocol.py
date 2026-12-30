import json

import pytest
from fastapi.testclient import TestClient

from vec_memory.api import create_app
from vec_memory.profiles import import_profiles
from vec_memory.state import revision, timestamp
from vec_memory.storage import connect

URL = "/api/v1/spaces/demo/"
SCOPE = {"kind": "private", "id": "room"}
MSG = {
    "messageId": "m1",
    "scope": SCOPE,
    "actorId": "a",
    "conversationId": "private:room",
    "timestamp": 12345,
    "role": "user",
    "text": "我喜欢喝茶",
}
FACT = {
    "operationId": "f1",
    "actorId": "a",
    "text": "喝茶",
    "scope": SCOPE,
    "evidenceIds": ["m1"],
    "kind": "preference",
}
KEY = "lessons-group-123"


def client(db, token="abc"):
    return TestClient(
        create_app(db, "demo", token), headers={"Authorization": "Bearer " + token}
    )


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "test.sqlite"
    with connect(path, "demo", init=True):
        pass
    return path


def test_claim(db):
    c = client(db)
    assert c.post(URL + "memories", json=FACT).status_code == 400
    c.put(URL + "entities/a", json={"displayName": "Alice"}).raise_for_status()
    c.post(URL + "messages", json={"messages": [MSG]}).raise_for_status()
    assert (
        c.post(
            URL + "memories", json={**FACT, "scope": {"kind": "group", "id": "room"}}
        ).status_code
        == 400
    )
    assert c.post(URL + "memories", json=FACT).json()["saved"]
    assert c.post(URL + "memories", json=FACT).json()["replayed"]
    assert c.post(URL + "memories", json={**FACT, "text": "咖啡"}).status_code == 409
    assert (
        c.post(
            URL + "recall", json={"scope": SCOPE, "sharedSpaceIds": ["other"]}
        ).status_code
        == 403
    )
    assert not c.post(
        URL + "recall", json={"scope": SCOPE, "query": "茶", "actorIds": ["b"]}
    ).json()["items"]


def test_receipt(db):
    c = client(db)
    c.post(URL + "messages", json={"messages": [MSG]}).raise_for_status()
    query = {"scope": SCOPE, "query": "茶"}
    assert (
        c.post(URL + "recall", json={**query, "preview": True}).json()["receiptId"]
        is None
    )
    with connect(db, "demo", readonly=True) as con:
        assert con.execute("select count(*) from receipts").fetchone() == (0,)
    result = c.post(URL + "recall", json=query).json()
    payload = {"receiptId": result["receiptId"]}
    assert client(db, "other").post(URL + "adoptions", json=payload).status_code == 403
    assert (
        c.post(URL + "adoptions", json={**payload, "itemIds": ["invalid"]}).status_code
        == 400
    )
    assert c.post(URL + "adoptions", json=payload).json()["adopted"] == 1
    assert client(db).post(URL + "adoptions", json=payload).json()["replayed"]
    with connect(db, "demo") as con, con:
        con.execute("UPDATE receipts SET expires=0")
    assert c.post(URL + "adoptions", json=payload).status_code == 409


def test_private_state(db):
    c = client(db)
    now = timestamp()
    slot = {"key": "thought", "at": now, "value": {"at": now, "text": "状态"}}
    sync = lambda updates: c.post(URL + "working-state", json={"updates": updates})
    current = sync([slot]).json()
    assert current == sync([{**slot, "at": now - 1, "value": None}]).json()
    assert (
        current == sync([{**slot, "seed": True, "at": now + 1, "value": None}]).json()
    )
    assert sync([{**slot, "at": now + 1, "value": None}, {}]).status_code == 400
    assert sync([]).json() == current
    assert (
        sync([{**slot, "at": now + 1, "value": None}]).json()["slots"][0]["value"]
        is None
    )
    assert sync([slot]).json()["slots"][0]["value"] is None


def test_profile_snapshot(db, tmp_path):
    source = tmp_path / "demo"
    (source / "role-memory").mkdir(parents=True)
    (source / "input").mkdir()
    (source / "input/entities.json").write_text('[{"id":"u","displayName":"name"}]')
    file = source / "role-memory" / (KEY + ".json")
    file.write_text(json.dumps({"rows": [], "revision": "invalid"}))
    with pytest.raises(ValueError):
        import_profiles(source, db)
    file.write_text(json.dumps({"rows": [], "revision": revision([])}))
    assert import_profiles(source, db)["entities"] == 1
    c = client(db)
    r = c.post(
        URL + "role-memory",
        json={
            "action": "replace",
            "key": KEY,
            "expected": revision([]),
            "rows": [{"keys": [], "id": "a", "when": "X", "how": "Y"}],
        },
    )
    assert r.status_code == 200
    assert import_profiles(source, db)["lessons"] == 1
    assert (
        c.post(URL + "role-memory", json={"action": "read", "key": KEY}).json()["count"]
        == 1
    )


def test_surface_ownership_and_contact_candidates(db):
    group = {"kind": "group", "id": "test"}
    turn = "找蜂蜜柚子茶和小明，还有小春和bobcat"
    ctx = {
        "turnText": turn,
        "resolveContacts": True,
        "scopedNames": [{"term": "小春", "ids": ["34567"]}],
    }
    body = {
        "purpose": "automatic",
        "natural": True,
        "agentView": True,
        "scope": group,
        "query": turn,
        "preview": True,
        "context": ctx,
    }
    url = URL + "entity-names"
    with client(db) as c:
        for key, values in (
            ("qq:12345", ["小明", "柚子", "bob"]),
            ("qq:23456", ["蜂蜜柚子茶", "小明"]),
        ):
            c.put(
                URL + "entities/" + key,
                json={"displayName": values[0], "surfaces": values},
            ).raise_for_status()
        original = c.post(url, json={"action": "list"}).json()
        assert original["disputes"] == [
            {"surface": "小明", "n": 2, "owners": ["qq:12345", "qq:23456"]}
        ]
        result = c.post(URL + "recall", json=body).json()
        assert result["contacts"] == [
            {"term": "蜂蜜柚子茶", "ids": ["23456"]},
            {"term": "小明", "ids": ["12345", "23456"]},
            {"term": "小春", "ids": ["34567"]},
        ]
        assert (
            "contacts"
            not in c.post(URL + "recall", json={**body, "scope": SCOPE}).json()
        )
        change = {"action": "rebind", "entityId": "23456", "surface": "小明"}
        trial = c.post(url, json={**change, "dryRun": True}).json()
        assert trial["changes"][0]["after"] == ["qq:23456"]
        assert c.post(url, json={"action": "list"}).json() == original
        assert c.post(url, json=change).json()["changes"] == trial["changes"]
    with client(db) as c:
        assert c.post(url, json={"action": "list"}).json()["disputes"] == []
        body["context"] = {**ctx, "scopedNames": []}
        assert c.post(URL + "recall", json=body).json()["contacts"] == [
            {"term": "蜂蜜柚子茶", "ids": ["23456"]},
            {"term": "小明", "ids": ["23456"]},
        ]
        c.post(url, json={**change, "action": "remove"}).raise_for_status()
        assert len(c.post(URL + "recall", json=body).json()["contacts"]) == 1
        assert (
            c.post(
                url, json={**change, "action": "add", "surface": "23456"}
            ).status_code
            == 400
        )


def test_qq_directory_alias_updates_without_duplicate_people(db):
    c = client(db)
    c.put(
        URL + "entities/legacy", json={"displayName": "A", "aliases": ["12345"]}
    ).raise_for_status()
    c.put(URL + "entities/12345", json={"displayName": "B"}).raise_for_status()
    assert c.put(URL + "entities/c", json={"aliases": ["12345"]}).status_code == 409
    c.post(
        URL + "messages", json={"messages": [{**MSG, "actorId": "12345"}]}
    ).raise_for_status()
    assert (
        c.post(URL + "memories", json={**FACT, "actorId": "12345"}).json()["speaker"]
        == "B"
    )
    c.put(URL + "entities/qq:67890", json={"displayName": "C"}).raise_for_status()
    c.put(URL + "entities/67890", json={"displayName": "D"}).raise_for_status()
    with connect(db, "demo", readonly=True) as con:
        people = {
            k: json.loads(raw) for k, raw in con.execute("SELECT id,data FROM entities")
        }
        assert set(people) == {"legacy", "qq:67890"}
        assert people["qq:67890"]["aliases"] == ["67890"]
