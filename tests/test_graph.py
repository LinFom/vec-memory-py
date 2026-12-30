import pytest
from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE, URL

from vec_memory.api import create_app
from vec_memory.graph_index import build
from vec_memory.storage import connect


@pytest.fixture
def graph(tmp_path):
    f = tmp_path / "demo.sqlite"
    with connect(f, "demo", init=True):
        pass
    c = TestClient(
        create_app(f, "demo", "user", admin_token="root", background=False),
        headers={"Authorization": "Bearer user"},
    )
    for actor in ("qq:a", "qq:b", "qq:c"):
        c.put(
            URL + "entities/" + actor, json={"displayName": "同名"}
        ).raise_for_status()

    def post(route="graph", admin=False, code=200, **data):
        r = c.post(
            URL + route,
            headers={"Authorization": "Bearer root"} if admin else {},
            json={"scope": SCOPE, **data},
        )
        assert r.status_code == code, r.text
        return r.json()

    return f, post


def test_interactions(graph):
    file, post = graph
    post(
        "messages",
        messages=[
            {**MSG, "actorId": "qq:a", "mentions": ["qq:b"], "replyTo": "late"},
            {**MSG, "messageId": "m2", "actorId": "qq:c", "replyTo": "late"},
            {
                **MSG,
                "actorId": "qq:x",
                "messageId": "outside",
                "scope": {"kind": "group", "id": "room"},
            },
        ],
    )
    time = {"from": 0, "to": 9999999}
    before = post(**time)
    assert before["sources"][0]["stats"] == {
        "indexedMessages": 2,
        "unresolvedReplies": 2,
    }
    with connect(file, "demo") as db:
        build(db)
    assert post(**time) == before
    post("messages", messages=[{**MSG, "actorId": "qq:b", "messageId": "late"}])
    after = post(**time)
    assert after["sources"][0]["stats"]["unresolvedReplies"] == 0
    edges = [e for e in after["edges"] if e["type"] == "interaction"]
    assert len(edges) == 2 and sum(e["count"] for e in edges) == 2
    assert len([n for n in after["nodes"] if n["type"] == "person"]) == 3
    assert len(post("graph-evidence", ids=["outside", "late"])["messages"]) == 1
    post(sharedSpaceIds=["other"], code=403)
    post("graph-memories", code=403)
    link = {
        "action": "link",
        "a": "qq:a",
        "b": "qq:b",
        "operationId": "link",
        "confirmed": True,
    }
    post("workspace", code=403, **link)
    post("workspace", admin=True, **link)
    assert len([e for e in post(**time)["edges"] if e["type"] == "interaction"]) == 1


def test_relation_correction(graph):
    _, post = graph
    post("messages", messages=[{**MSG, "actorId": "qq:a"}])
    p = {
        "operationId": "test",
        "kind": "attitude",
        "sourceActorId": "qq:a",
        "targetActorId": "qq:b",
        "predicate": "信任",
        "statement": "可以信任",
        "evidenceIds": ["m1"],
    }
    post("relationships", code=403, **p)
    row = post("relationships", admin=True, **p)["record"]
    assert post("relationships", admin=True, **p)["replayed"]
    post("relationships", admin=True, **{**p, "operationId": "other", "negated": True})
    edges = post()["edges"]
    assert len(edges) == 2 and all(e["record"]["conflicts"] for e in edges)
    assert not post(scope={"kind": "group", "id": "room"})["edges"]
    preview = post(
        "relationships",
        admin=True,
        id=row["id"],
        action="preview",
        operationId="preview",
    )
    change = {
        "operationId": "withdraw",
        "id": row["id"],
        "expectedRev": 1,
        "action": "retract",
    }
    post("relationships", admin=True, code=409, **change)
    post("relationships", admin=True, previewToken=preview["previewToken"], **change)
    assert len(post()["edges"]) == 1
    for actor in ("qq:a", "qq:b"):
        post(
            "graph-identity",
            admin=True,
            operationId=actor,
            nodeId="actor:" + actor,
            platform="qq",
            stableId="one",
        )
    assert not post()["edges"]
