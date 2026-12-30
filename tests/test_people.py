import json

from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE, URL

from vec_memory.api import create_app
from vec_memory.archive import stage
from vec_memory.projection import rebuild
from vec_memory.storage import connect


def test_person_revision(tmp_path):
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True):
        pass
    source = tmp_path / "demo"
    root = source / "legacy/data/memory-vec/facts"
    root.mkdir(parents=True)
    fact = {
        "key": "k",
        "rev": 1,
        "speaker": "P1",
        "scope": "private:C1",
        "fact_kind": "trait",
        "content": {"items": [{"k": "爱好", "v": "打球"}]},
    }
    (root / "slots.jsonl").write_text(json.dumps(fact), encoding="utf8")
    stage(source, file)
    mapping = {
        "space": "demo",
        "actors": {"P1": "a"},
        "merged": {},
        "chats": {"private:room": "private:C1"},
    }
    rebuild(file, mapping)
    c = TestClient(
        create_app(file, "demo", "user", admin_token="root", background=False),
        headers={"Authorization": "Bearer user"},
    )
    c.post(URL + "messages", json={"messages": [MSG]}).raise_for_status()

    def post(route="people", status=200, admin=False, **data):
        r = c.post(
            URL + route,
            json={"scope": SCOPE, **data},
            headers={"Authorization": "Bearer root"} if admin else {},
        )
        assert r.status_code == status, r.text
        return r.json()

    row = post(actorId="a")["profiles"][0]
    assert row["value"] == "打球"
    p = {"actorId": "a", "target": {"key": row["key"], "itemKey": row["itemKey"]}}
    sid = post("workspace", action="ensureScene")["sceneId"]
    dep = post(
        "workspace",
        action="entry",
        sceneId=sid,
        operationId="child",
        derivedFrom=[row["id"]],
        text="运动",
        evidenceIds=["m1"],
    )["entry"]
    revision = {
        **p,
        "action": "revision",
        "expectedEtag": row["etag"],
        "operationId": "edit",
        "op": "replace",
        "value": "画画",
    }
    post(**revision, status=403)
    post(**revision, status=409, admin=True)
    revision["previewToken"] = post(**p, action="preview", admin=True)["previewToken"]
    assert post(**revision, admin=True)["affectedScenes"] == [dep["id"]]
    assert post(**revision, admin=True)["replayed"]
    assert not post("workspace", action="query")["entries"]
    rebuild(file, mapping)
    assert not post("recall", query="打球", preview=True)["items"]
    assert post("recall", query="画画", preview=True)["items"][0]["layer"] == "profile"
    row = post(actorId="a")["profiles"][0]
    assert row["originalValue"] == "打球" and row["value"] == "画画"
    for op in ["hide", "restore"]:
        plan = post(**p, action="preview", admin=True)
        post(
            **p,
            action="revision",
            expectedEtag=plan["item"]["etag"],
            previewToken=plan["previewToken"],
            operationId=op,
            op=op,
            admin=True,
        )
        assert post(actorId="a")["profiles"][0]["hidden"] == (op == "hide")
    assert post(actorId="a")["profiles"][0]["value"] == "打球"
    assert not post(actorId="a", scope={"kind": "group", "id": "room"})["profiles"]
    post(actorId="a", allScopes=True, status=403)
