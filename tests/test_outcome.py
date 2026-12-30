import json

import pytest
from test_protocol import MSG, URL, client

from vec_memory.state import timestamp
from vec_memory.storage import connect

S = {"kind": "group", "id": "lobby"}
CHAT = "group:lobby"


@pytest.fixture
def room(tmp_path):
    path = tmp_path / "room.sqlite"
    with connect(path, "demo", init=True):
        pass
    return client(path), path


def load(c, rows):
    now = timestamp() - 10000
    messages = []
    for i, (mid, text, *args) in enumerate(rows):
        m = {
            **MSG,
            "scope": S,
            "conversationId": CHAT,
            "messageId": mid,
            "timestamp": now + i,
            "text": text,
        }
        if args:
            m.update(args[0])
        messages.append(m)
    result = c.post(URL + "messages", json={"messages": messages})
    assert result.json()["accepted"] == len(rows)
    return messages


def ask(c, turn, **extra):
    req = {
        "scope": S,
        "conversationId": CHAT,
        "purpose": "automatic",
        "agentView": True,
        "context": {"speakerId": "a", "turnText": turn},
        "query": turn,
        "displayOnly": True,
        **extra,
    }
    r = c.post(URL + "recall", json=req)
    r.raise_for_status()
    return r.json()


def test_follow_up(room):
    c, _ = room
    load(
        c,
        [
            ("plan", "我之前准备考驾照"),
            ("first", "第一次没过", {"replyTo": "plan"}),
            ("other", "我准备去面试"),
            ("offer", "我拿到offer了", {"replyTo": "other"}),
            ("end", "终于拿到本了", {"replyTo": "first"}),
            (
                "future",
                "我取消了",
                {"replyTo": "plan", "timestamp": timestamp() + 100000},
            ),
            ("bot", "我通过了", {"replyTo": "plan", "role": "assistant"}),
            ("x", "我放弃了", {"replyTo": "plan", "actorId": "x"}),
            ("y", "我取消了", {"replyTo": "plan", "conversationId": "elsewhere"}),
            ("hearsay", "我朋友拿到证了", {"replyTo": "plan"}),
            ("if", "如果通过了就好了", {"replyTo": "plan"}),
            ("old", "我报名参加钢琴考级"),
            ("done", "通过了八级", {"replyTo": "old"}),
            ("new", "我又报名参加钢琴考级，这次十级"),
            ("flight", "我准备买机票"),
            ("price", "买机票花了八百", {"replyTo": "flight"}),
            ("fix", "说错了，实际花了六百", {"replyTo": "price"}),
            ("oral", "我报名参加口语考试"),
            ("passed", "过了！", {"replyTo": "oral"}),
            ("maybe", "口语考试以为通过了"),
        ]
        + [(f"noise{i}", "闲聊", {"actorId": "b"}) for i in range(350)],
    )

    def ids(turn, **kw):
        r = ask(c, turn, **kw)
        assert r["receiptId"] is None
        return [i["sourceRefs"][0]["id"] for i in r["items"]]

    turn = "我之前考驾照后来怎么样了"
    assert ids(turn) == ["end", "first", "plan"]
    assert ids(turn, context={"speakerId": "x"}) == []
    assert ids(turn, conversationId="elsewhere") == []
    assert ids("我买机票最后花了多少钱") == ["fix", "flight"]
    assert ids("我口语考试后来怎么样了") == ["passed", "oral"]
    assert ids("我之前钢琴考级后来怎么样了") == ["new"]
    assert ids("我面试后来怎么样了", limit=1) == ["offer"]
    assert not ids("后来怎么样了")
    assert not ids("我之前考驾照")


def test_retraction_and_overview(room):
    c, path = room
    msgs = load(c, [("a", "我喝七分糖"), ("b", "我现在喝无糖"), ("c", "刚才说错了")])
    for i, value in enumerate(("七分糖", "无糖")):
        c.post(
            URL + "temporal-memory",
            json={
                "scope": S,
                "actorId": "a",
                "operationId": str(i),
                "attribute": "奶茶甜度",
                "value": value,
                "messageId": msgs[i]["messageId"],
            },
        ).raise_for_status()
    with connect(path, "demo") as db, db:
        db.execute(
            "CREATE TABLE archive(kind TEXT,line INTEGER,identifier TEXT,raw BLOB)"
        )
        for i, mid in enumerate(["a", "b", "missing", "a", "a"]):
            event = {
                "id": str(i),
                "title": "旅行攻略" if i < 2 else "无效",
                "evidenceIds": [mid],
                "fromTs": 0,
                "toTs": timestamp(),
                "chatKey": CHAT,
            }
            if i == 3:
                event["retiredAt"] = "yes"
            if i == 4:
                event["quote"] = "不匹配"
            db.execute(
                "insert into archive values('events',?,?,?)",
                (i, str(i), json.dumps(event)),
            )
            db.execute(
                "insert into recalled_history values(?,?,NULL,'episodic','x','[]',?)",
                ("event:" + str(i), CHAT, i),
            )
    q = "我奶茶甜度是什么"
    result = ask(c, q, includeOverview=True)
    assert "无糖" in result["block"] and "七分糖" not in result["block"]
    assert result["overview"] == [
        {"text": "旅行攻略", "recurring": True, "longTerm": False}
    ]
    assert "overview" not in ask(c, q)
    assert ask(c, q, includeOverview=True, conversationId="other")["overview"] == []
    c.post(
        URL + "temporal-memory",
        json={
            "scope": S,
            "actorId": "a",
            "operationId": "2",
            "attribute": "奶茶甜度",
            "action": "retract",
            "targetId": "1",
            "messageId": "c",
        },
    ).raise_for_status()
    result = ask(c, q)["block"]
    assert "待确认" in result and "无糖" not in result and "七分糖" not in result
