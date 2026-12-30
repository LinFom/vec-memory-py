import pytest
from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE, URL

from vec_memory.api import create_app
from vec_memory.storage import connect


@pytest.fixture
def call(tmp_path):
    file = tmp_path / "scenes.sqlite"
    with connect(file, "demo", init=True):
        pass
    c = TestClient(
        create_app(file, "demo", "user", admin_token="root", background=False),
        headers={"Authorization": "Bearer user"},
    )
    c.post(
        URL + "messages",
        json={"messages": [MSG, {**MSG, "messageId": "bot", "role": "assistant"}]},
    ).raise_for_status()

    def post(action, root=False, status=200, **data):
        r = c.post(
            URL + "workspace",
            json={"scope": SCOPE, "action": action, **data},
            headers={"Authorization": "Bearer root"} if root else {},
        )
        assert r.status_code == status, r.text
        return r.json()

    return post


def test_scene_authority(call):
    sid = call("ensureScene", name="茶会")["sceneId"]
    assert call("ensureScene", name="茶室")["staleName"]
    assert call("ensureScene", name="茶室", previousName="茶会")["updated"]
    call("scene", admin=True, status=403)
    call(
        "scene",
        root=True,
        operationId="rename",
        sceneId=sid,
        name="手动",
        expectedRev=2,
    )
    reply = call("ensureScene", name="茶会", previousName="茶室")
    assert reply["manualPreserved"] and reply["name"] == "手动"
    assert call("scenes")["scenes"][0]["nameSource"] == "manual"
    assert not call("scenes", scope={"kind": "group", "id": "room"})["scenes"]


def test_cascade(call):
    sid = call("ensureScene")["sceneId"]
    p = {
        "operationId": "one",
        "text": "喜欢喝茶",
        "sceneId": sid,
        "evidenceIds": ["m1"],
    }
    call("entry", **{**p, "evidenceIds": ["bot"]}, status=400)
    call("entry", **p, confirm=True, admin=True, status=403)
    call("entry", **p, scope={"kind": "private", "id": "other"}, status=403)
    a = call("entry", **p)["entry"]["id"]
    assert call("entry", **p)["replayed"]
    call("entry", **{**p, "text": "喝咖啡"}, status=409)
    assert call("entry", **{**p, "operationId": "duplicate"})["duplicate"]
    plan = call("preview", root=True, entryId=a)
    b = call(
        "entry", **{**p, "operationId": "two", "text": "茶会", "derivedFrom": [a]}
    )["entry"]["id"]
    retract = {
        "entryId": a,
        "reason": "认错人了",
        "operationId": "cancel",
        "previewToken": plan["previewToken"],
    }
    call("retract", root=True, **retract, status=409)
    assert len(call("query")["entries"]) == 2
    retract["previewToken"] = call("preview", root=True, entryId=a)["previewToken"]
    assert call("retract", root=True, **retract)["affected"] == [a, b]
    assert not call("query")["entries"]
    assert call("entry", **{**p, "operationId": "retry"})["blocked"]
