import json

from fastapi.testclient import TestClient

from vec_memory.api import create_app
from vec_memory.archive import stage
from vec_memory.projection import project, rebuild
from vec_memory.storage import connect


def test_revisions():
    base = {
        "key": "x",
        "rev": 1,
        "evidence_n": 3,
        "content": {"items": [{"k": "工作", "v": "old"}, {"k": "年龄", "v": "hide"}]},
    }
    newer = {**base, "rev": 2, "evidence_n": 2, "content": {"text": "wrong"}}
    changes = [
        {"key": "x", "type": "revision", "itemKey": "年龄", "op": "hide"},
        {
            "key": "x",
            "type": "revision",
            "itemKey": "职业",
            "op": "replace",
            "operationId": "a",
            "value": "new",
        },
        {
            "key": "x",
            "type": "addition",
            "itemKey": "技能",
            "record": base,
            "operationId": "b",
            "value": "skill",
        },
    ]
    assert [t[1:] for t in project([newer, base], changes, {})] == [
        ("职业", "new", "a"),
        ("技能", "skill", "b"),
    ]
    changes.append({"key": "x", "type": "revision", "itemKey": "职业", "op": "restore"})
    assert next(project([base], changes, {}))[2] == "old"
    assert not list(project([base], [], {"x": {}}))


def test_project_scope_and_superseded_events(tmp_path):
    source = tmp_path / "demo"
    db = tmp_path / "test.sqlite"
    with connect(db, "demo", init=True):
        pass
    root = source / "legacy/data/memory-vec"
    (root / "facts").mkdir(parents=True)
    (root / "consolidate").mkdir()
    fact = {
        "key": "slot",
        "rev": 2,
        "speaker": "P1",
        "scope": "group:C1",
        "content": {"text": "喜欢花茶"},
    }
    (root / "facts/slots.jsonl").write_bytes(json.dumps(fact).encode())
    event = {"id": "event", "chatKey": "group:a", "summary": "泡了一杯花茶"}
    (root / "consolidate/events.jsonl").write_bytes(
        b"\n".join(
            json.dumps(e).encode()
            for e in [event, {**event, "id": "old", "supersededBy": "event"}]
        )
    )
    stage(source, db)
    mapping = {
        "space": "demo",
        "actors": {"P1": "u"},
        "chats": {"group:a": "group:C1"},
        "merged": {},
    }
    assert rebuild(db, mapping)["visible"] == 1
    c = TestClient(
        create_app(db, "demo", "token"), headers={"Authorization": "Bearer token"}
    )

    def preview(room, actors=None):
        return c.post(
            "/api/v1/spaces/demo/doctor/preview",
            json={
                "scope": {"kind": "group", "id": room},
                "query": "花茶",
                "actorIds": actors or [],
            },
        ).json()["items"]

    assert [it["layer"] for it in preview("a")] == ["profile", "episodic"]
    assert len(preview("a", ["u"])) == 1
    assert not preview("b")
    mapping["chats"]["group:b"] = "group:C1"
    assert rebuild(db, mapping)["unresolved"] == 1
    assert not preview("a", ["u"])


def test_event_retirement_and_sources(tmp_path):
    db = tmp_path / "event.sqlite"
    source = tmp_path / "demo"
    root = source / "legacy/data/memory-vec/consolidate"
    root.mkdir(parents=True)
    scope = {"kind": "group", "id": "room"}
    event = {
        "id": "a",
        "chatKey": "group:room",
        "summary": "看晚霞",
        "fromTs": 100,
        "toTs": 200,
        "promotedAt": 100,
    }
    rows = [
        event,
        {**event, "id": "b", "evidenceIds": ["m"]},
        {**event, "id": "c", "retiredAt": "2026-12-01"},
    ]
    (root / "events.jsonl").write_bytes(
        b"\n".join(json.dumps(r).encode() for r in rows)
    )
    with connect(db, "demo", init=True):
        pass
    stage(source, db)
    assert (
        rebuild(
            db,
            {
                "space": "demo",
                "actors": {},
                "chats": {"group:room": "group:C1"},
                "merged": {},
            },
        )["events"]
        == 2
    )
    c = TestClient(
        create_app(db, "demo", "token", admin_token="admin", background=False),
        headers={"Authorization": "Bearer token"},
    )
    prefix = "/api/v1/spaces/demo/"
    c.post(
        prefix + "messages",
        json={
            "messages": [
                {
                    "scope": scope,
                    "messageId": "m",
                    "actorId": "a",
                    "timestamp": 150,
                    "conversationId": "group:room",
                    "role": "user",
                    "text": "太阳落山了",
                }
            ]
        },
    ).raise_for_status()

    def read(k, here=scope):
        return c.post(
            prefix + "recent-memory/source", json={"scope": here, "id": "event:" + k}
        )

    assert read("a").json()["source"]["type"] == "window"
    assert read("b").json()["reinforced"]
    assert not read("b").json()["reinforced"]
    assert (
        read("c").status_code == 404
        and read("a", {"kind": "private", "id": "room"}).status_code == 404
    )
    assert c.get(prefix + "status").json()["messages"] == 1
    assert c.get(prefix + "recent-memory/retired").status_code == 403
    assert (
        c.get(
            prefix + "recent-memory/retired", headers={"Authorization": "Bearer admin"}
        ).json()["items"][0]["id"]
        == "event:c"
    )
    with connect(db, "demo") as con, con:
        con.execute(
            "INSERT INTO recalled_history VALUES('event:c','group:room',NULL,'episodic','看晚霞','[]',999)"
        )
    items = c.post(
        prefix + "doctor/preview", json={"scope": scope, "query": "看晚霞"}
    ).json()["items"]
    assert {x["localId"] for x in items} == {"event:a", "event:b"}
