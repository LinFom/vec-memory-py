import pytest
from fastapi.testclient import TestClient
from test_protocol import MSG, URL

from vec_memory.api import create_app
from vec_memory.channel import DAY
from vec_memory.state import timestamp
from vec_memory.storage import connect


@pytest.mark.parametrize("kind", ["group", "channel"])
def test_culture(tmp_path, kind):
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True):
        pass

    def client(enabled):
        return TestClient(
            create_app(
                file,
                "demo",
                "user",
                admin_token="root",
                background=False,
                scene_culture=enabled,
            ),
            headers={"Authorization": "Bearer user"},
        )

    c = client(True)
    scope = {"kind": kind, "id": "a"}
    chat = kind + ":a"

    def workspace(action, root=False, **data):
        r = c.post(
            URL + "workspace",
            json={"action": action, "scope": scope, **data},
            headers={"Authorization": "Bearer root"} if root else {},
        )
        r.raise_for_status()
        return r.json()

    def get(turn="你对这个群有什么印象？", via=None, **extra):
        req = {
            "purpose": "automatic",
            "scope": scope,
            "conversationId": chat,
            "agentView": True,
            "displayOnly": True,
            "query": turn,
            **extra,
        }
        r = (via or c).post(URL + "recall", json=req)
        r.raise_for_status()
        return [item for item in r.json()["items"] if item["layer"] == "scene"]

    now = timestamp()
    texts = [
        "今晚开星图",
        "一起开星图吧",
        "我也想开星图！",
        "今天开星图吗",
        "只有一次",
        "只有一次",
        "只有一次",
        "只有一次",
    ]
    msgs = [
        {
            **MSG,
            "messageId": str(i),
            "actorId": str(i),
            "text": t,
            "scope": scope,
            "conversationId": chat,
            "timestamp": now - (9 - i) * DAY,
            "role": "assistant" if i in (2, 5) else "user",
        }
        for i, t in enumerate(texts)
    ]
    msgs[6]["conversationId"] = "other"
    msgs[7]["timestamp"] = now - 91 * DAY
    assert c.post(URL + "messages", json={"messages": msgs}).json()["accepted"] == 8
    workspace("ensureScene")
    for i, t in [(4, "“只有一次”是偶尔的玩笑"), (0, "“开星图”指一起看星星")]:
        e = workspace(
            "entry",
            operationId="entry" + str(i),
            sceneId=chat,
            kind="meme",
            text=t,
            evidenceIds=[str(i)],
        )["entry"]
    results = get()
    assert len(results) == 3
    assert "「开星图」3天" in results[0]["text"]
    assert "我也想开星图" in results[1]["text"]
    assert all("只有一次" not in row["text"] for row in results)
    assert [ref["id"] for ref in results[0]["sourceRefs"]] == ["0"]
    assert "一起看星星" in get("今晚又要开星图吗")[0]["text"]
    assert not get("早安") and not get("你对这个群里的小明有什么印象？")
    assert not get(conversationId="group:b") and not get(agentView=False)
    assert not get(scope={"kind": kind, "id": "b"}, conversationId=kind + ":b")
    assert not get(via=client(False), sceneCultureEnabled=True)
    assert get(preview=True) == results
    token = workspace("preview", root=True, entryId=e["id"])["previewToken"]
    workspace(
        "retract",
        root=True,
        entryId=e["id"],
        operationId="remove",
        previewToken=token,
        reason="错误",
    )
    assert not get("今天又要开星图吗")
    assert all("开星图" not in row["text"] for row in get())
