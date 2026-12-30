import pytest
from test_protocol import MSG, SCOPE, URL, client

from vec_memory.archive import audit
from vec_memory.portable import export_bundle, restore_bundle
from vec_memory.storage import connect


@pytest.fixture
def api(tmp_path):
    path = tmp_path / "db.sqlite"
    with connect(path, "demo", init=True):
        pass
    c = client(path)
    c.post(
        URL + "messages",
        json={
            "messages": [
                MSG,
                {**MSG, "messageId": "m2", "timestamp": 22345, "text": "我改喝咖啡了"},
                {**MSG, "messageId": "m3", "timestamp": 32345, "text": "刚刚说错了"},
            ]
        },
    ).raise_for_status()

    def call(route, code=200, **p):
        response = c.post(URL + route, json={"scope": SCOPE, **p})
        assert response.status_code == code, response.text
        return response.json()

    return call


def test_time(api):
    route = "temporal-memory"
    ctx = {"actorId": "a", "attribute": "饮品"}
    one = {**ctx, "operationId": "a", "messageId": "m1", "value": "茶"}
    api(route, **one)
    assert api(route, **one)["replayed"]
    api(route, 400, **{**one, "actorId": "b"})
    api(route, 400, **{**one, "value": "酒"})
    api(route, **ctx, operationId="b", messageId="m2", value="咖啡")
    assert api(route + "/query", **ctx)["items"][0]["value"] == "咖啡"
    api(route, **ctx, action="retract", operationId="c", targetId="b", messageId="m3")
    assert not api(route + "/query", **ctx)["items"]
    assert [r["id"] for r in api(route + "/query", **ctx, view="history")["items"]] == [
        "a"
    ]


def test_task_and_role(api, tmp_path):
    task = "continuity-tasks"
    role = "role-notes"
    api(task, 400, operationId="t", text="泡茶")
    api(task, operationId="t", messageId="m1", text="泡茶")
    api(task, operationId="finish", id="t", expectedRevision=1, status="completed")
    api(task, 409, operationId="again", id="t", expectedRevision=1, status="cancelled")
    assert not api(task + "/query")["items"]
    api(
        role,
        operationId="d",
        roleId="one",
        kind="day",
        dayKind="planned",
        at=123,
        text="泡茶",
    )
    update = {
        "id": "d",
        "operationId": "done",
        "roleId": "one",
        "dayKind": "occurred",
        "at": 456,
        "expectedRevision": 1,
    }
    api(role, 400, **update)
    api(role, **update, messageId="m1")
    assert not api(role + "/query", kind="day", roleId="two")["items"]
    assert api(role + "/query", kind="day", roleId="one")["items"][0]["revision"] == 2
    api(
        "temporal-memory",
        actorId="a",
        attribute="饮品",
        operationId="tea",
        messageId="m1",
        value="茶",
    )
    src = tmp_path / "db.sqlite"
    for include in (True, False):
        out = tmp_path / str(include)
        dest = tmp_path / ("restored" + str(include))
        export_bundle(src, "demo", out, "demo", True, include)
        assert restore_bundle(out, "demo", dest)["logical"] == (5 if include else 3)
        with connect(dest / "memory.sqlite", "demo", readonly=True) as db:
            assert ("journals/role-notes" in audit(db)) == include


def test_experience(api):
    trial = {"type": "trial", "id": "first", "sampleId": "sample"}
    body = {
        "roleId": "one",
        "operationId": "trial",
        "status": "verified",
        "summary": "泡茶",
        "conditions": "水温",
        "cues": ["热水", "绿茶"],
        "outcome": "成功",
        "portable": True,
        "evidenceRefs": [trial, {**trial, "id": "second"}],
    }
    api("experiences", 400, **body)
    body["evidenceRefs"][1]["sampleId"] = "new"
    api("experiences", **body)

    def auto(role="one", q="热水绿茶"):
        return api(
            "experiences/query",
            roleId=role,
            purpose="automatic",
            scope={"kind": "group", "id": "elsewhere"},
            query=q,
        )["items"]

    assert not auto("two") and not auto(q="热水")
    assert auto()[0]["summary"] == "泡茶" and "evidenceRefs" not in auto()[0]
    api("experiences", **{**body, "operationId": "trial2"})
    assert not auto()
    api(
        "experiences",
        roleId="one",
        operationId="withdraw",
        id="trial2",
        expectedRevision=1,
        status="withdrawn",
    )
    assert auto()[0]["id"] == "trial"
