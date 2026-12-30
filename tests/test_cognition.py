import time

from fastapi.testclient import TestClient

from vec_memory.api import create_app
from vec_memory.cognition import DAY, extract, process
from vec_memory.messages import ingest
from vec_memory.storage import connect

SCOPE = {"kind": "private", "id": "one"}
PATH = "/api/v1/spaces/demo/"


def msg(i, text, day, role="user"):
    return {
        "role": role,
        "conversationId": "private:one",
        "actorId": "alice",
        "scope": SCOPE,
        "timestamp": day * DAY,
        "text": text,
        "messageId": str(i),
    }


def test_revise_and_replay(tmp_path):
    path = tmp_path / "demo.sqlite"
    with connect(path, "demo", init=True):
        pass
    c = TestClient(
        create_app(path, "demo", "secret", background=False),
        headers={"Authorization": "Bearer secret"},
    )

    def recall(q):
        result = c.post(
            PATH + "doctor/preview",
            json={"query": q, "scope": SCOPE, "mode": "keyword", "limit": 8},
        ).json()
        return [i for i in result["items"] if "origin" in i]

    with connect(path, "demo") as db:
        ingest(
            db,
            [
                msg(1, "以后叫我小林吧", 5),
                msg(2, "我喜欢花茶", 1),
                msg(3, "我喜欢花茶", 1),
                msg(4, "我讨厌花茶", 6, "assistant"),
            ],
        )
        assert process(db) == 4
        assert len(recall("花茶")) == 1
        ingest(db, [msg(5, "以后叫我阿林", 2), msg(6, "我喜欢花茶", 2)])
        assert process(db) == 2
        assert process(db) == 0
        assert "小林" in recall("怎么称呼我")[0]["text"]
        assert "阿林" in recall("过去怎么称呼我")[1]["text"]
        assert len(recall("怎么称呼我")) == 1
        current = recall("花茶")
        assert (
            current[1]["origin"] == "impression" and len(current[1]["sourceRefs"]) == 2
        )
        ingest(db, [msg(7, "我不再喜欢花茶了", 7)])
        process(db)
        assert len(recall("花茶")) == 1
        snapshot = c.post(
            PATH + "doctor/preview",
            json={"query": "花茶", "scope": SCOPE, "mode": "keyword", "limit": 8},
        ).json()
        assert snapshot["debug"]["superseded"] == 3
        assert len(snapshot["items"]) == 1
        assert "不再喜欢" in recall("花茶")[0]["text"]
        assert len(recall("以前喜欢花茶吗")) == 4
        assert db.execute("select count(*) from impressions").fetchone()[0] == 1
        assert db.execute("select count(*) from receipts").fetchone()[0] == 0


def test_no_unreliable_inference():
    for value in [
        "他说我喜欢奶茶",
        "我喜欢花茶吗",
        "如果我喜欢花茶",
        "叫我起床",
        "叫我什么",
        "我喜欢花茶？",
    ]:
        assert extract(value) is None


def test_lifespan_recovers_pending(tmp_path):
    path = tmp_path / "demo.sqlite"
    with connect(path, "demo", init=True) as db:
        ingest(db, [msg(1, "以后叫我小林", 3)])
    with TestClient(
        create_app(path, "demo", "secret"), headers={"Authorization": "Bearer secret"}
    ) as client:
        for _ in range(50):
            if not client.get(PATH + "doctor").json()["pending"]:
                break
            time.sleep(0.05)
        result = client.post(
            PATH + "recall", json={"scope": SCOPE, "query": "称呼"}
        ).json()
        assert result["items"][0]["origin"] == "self-report"
