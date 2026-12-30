import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE, URL

from vec_memory import reflection
from vec_memory.api import create_app
from vec_memory.cognition import process
from vec_memory.storage import connect

NOTE = "我每周三练琴"
MSG1 = {**MSG, "text": NOTE, "mentions": ["b"]}
OBS = {
    "kind": "statement",
    "actor": "P1",
    "evidence": ["M1"],
    "quote": NOTE,
    "topic": "钢琴",
    "text": NOTE,
}
REL = {
    **OBS,
    "kind": "relationship",
    "target": "P2",
    "reporter": "P1",
    "topic": "同学",
    "quote": "我们是同学",
    "text": "一起上学",
    "evidence": ["M2"],
}


@pytest.fixture
def setup(tmp_path):
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True):
        pass
    c = TestClient(
        create_app(file, "demo", "user", background=False),
        headers={"Authorization": "Bearer user"},
    )
    for k in ("a", "b"):
        c.put(URL + "entities/" + k, json={"displayName": k}).raise_for_status()
    c.post(
        URL + "messages",
        json={
            "messages": [
                MSG1,
                {**MSG, "messageId": "m2", "mentions": ["b"], "text": "我们是同学"},
                {**MSG, "role": "assistant", "messageId": "bot", "text": "不可用"},
            ]
        },
    ).raise_for_status()
    with connect(file, "demo") as db:
        process(db, reflect=True)
    return file, c


def provider(fn):
    return reflection.Provider(
        {"endpoint": "http://localhost", "model": "test", "automatic": True},
        httpx.MockTransport(fn),
    )


def reply(items):
    return httpx.Response(
        200, json={"choices": [{"message": {"content": json.dumps({"items": items})}}]}
    )


def test_reflection(setup):
    file, c = setup

    def handler(req):
        rows = json.loads(json.loads(req.content)["messages"][1]["content"])
        assert (
            len(rows) == 2
            and rows[0]["actor"] == "P1"
            and rows[0]["mentions"] == ["P2"]
        )
        return reply(
            [
                OBS,
                REL,
                {**OBS, "kind": "impression", "text": "对钢琴似乎很有兴趣"},
                {**OBS, "actor": "P2"},
                {**OBS, "evidence": ["M8"]},
                {**OBS, "quote": "每周练琴"},
                {**OBS, "text": "我是钢琴老师"},
            ]
        )

    with connect(file, "demo") as db:
        assert reflection.tick(db, provider(handler)) == 1
        assert not reflection.tick(db, provider(handler))
    job = c.get(URL + "jobs").json()["jobs"][0]
    assert (
        job["status"] == "completed" and job["accepted"] == 3 and job["rejected"] == 4
    )

    def query(scope):
        return c.post(
            URL + "doctor/preview", json={"scope": scope, "query": "钢琴"}
        ).json()["items"]

    items = query(SCOPE)
    assert {i["origin"] for i in items} == {"impression", "self-report"}
    assert not query({"kind": "group", "id": "room"})
    edge = next(
        e
        for e in c.post(URL + "graph", json={"scope": SCOPE}).json()["edges"]
        if e["type"] == "relationship"
    )
    assert edge["record"]["status"] == "candidate"


def test_stall_and_retry(setup):
    file, c = setup
    started = threading.Event()
    release = threading.Event()

    def stall(req):
        started.set()
        assert release.wait(6)
        raise httpx.ReadTimeout("sensitive")

    def run():
        with connect(file, "demo") as db:
            reflection.tick(db, provider(stall))

    t = threading.Thread(target=run)
    t.start()
    try:
        assert started.wait(3)
        assert c.post(
            URL + "history-search", json={"scope": SCOPE, "query": "练琴"}
        ).json()["items"]
        assert (
            c.post(
                URL + "messages", json={"messages": [{**MSG, "messageId": "new"}]}
            ).json()["accepted"]
            == 1
        )
        assert c.get(URL + "doctor").json()["readOnly"]
    finally:
        release.set()
        t.join()
    with connect(file, "demo") as db:
        assert db.execute(
            "SELECT status,error,attempts FROM analysis_jobs"
        ).fetchone() == ("queued", "ReadTimeout", 1)
        with db:
            db.execute("UPDATE analysis_jobs SET ready=0")
        assert reflection.tick(db, provider(lambda req: reply([OBS])))
        assert db.execute("SELECT count(*) FROM reflections").fetchone() == (1,)


def test_backfill_pause_and_resume(setup):
    file, c = setup
    body = {"scope": SCOPE, "from": 0, "to": 999999}
    assert (
        c.post(URL + "relation-backfill", json={**body, "action": "start"}).status_code
        == 403
    )
    with connect(file, "demo") as db:
        assert (
            reflection.backfill(db, {**body, "action": "preview"}, True, True)["total"]
            == 2
        )
        reflection.tick(db, provider(lambda req: reply([])))
        job = reflection.backfill(db, {**body, "action": "start"}, True, True)["job"]

        def control(action):
            with connect(file, "demo") as other:
                reflection.backfill(
                    other, {"action": action, "jobId": job["id"]}, True, True
                )

        def handler(req):
            control("pause")
            return reply([REL])

        reflection.tick(db, provider(handler))
        assert not db.execute(
            "SELECT 1 FROM journals WHERE stream='relationships'"
        ).fetchone()
        control("resume")
        reflection.tick(db, provider(lambda req: reply([REL])))
        assert reflection.describe(db, job["id"])["status"] == "completed"
        assert db.execute(
            "SELECT count(*) FROM journals WHERE stream='relationships'"
        ).fetchone() == (1,)


def test_incremental_documents(tmp_path):
    from vec_memory.embedding import QueryEncoder
    from vec_memory.incremental import tick
    from vec_memory.messages import ingest
    from vec_memory.protocol import SCHEMA

    file = tmp_path / "doc.sqlite"
    calls = []

    def embed(request):
        calls.append(json.loads(request.content)["input"][0])
        return httpx.Response(200, json={"data": [{"embedding": [1, 0]}]})

    encoder = QueryEncoder(
        {
            "model": "fake",
            "endpoint": "http://localhost",
            "dimensions": 2,
            "indexMessages": True,
            "indexEvents": True,
        },
        httpx.MockTransport(embed),
    )
    with connect(file, "demo", init=True) as db:
        db.executescript(SCHEMA)
        ingest(db, [MSG1, {**MSG, "messageId": "bot", "role": "assistant"}])
        process(db, reflect=True, encoder=encoder)
        reflection.tick(
            db,
            provider(
                lambda req: reply([{**OBS, "kind": "event", "text": "每周音乐训练"}])
            ),
            encoder,
        )
        assert tick(db, encoder) and tick(db, encoder) and not tick(db, encoder)
        assert len(calls) == 2
    c = TestClient(
        create_app(file, "demo", "test", encoder, background=False),
        headers={"Authorization": "Bearer test"},
    )
    q = {"scope": SCOPE, "query": "乐器学习", "debug": True}
    for extra in (
        {"actorIds": ["b"]},
        {"scope": {"kind": "group", "id": "room"}},
        {"preview": True},
        {"mode": "keyword"},
    ):
        assert not c.post(URL + "recall", json={**q, **extra}).json()["items"]
    assert len(calls) == 2
    result = c.post(URL + "recall", json=q).json()
    assert {i["layer"] for i in result["items"]} == {"episodic", "working"}
    assert result["debug"]["incrementalCandidates"] == 2 and len(calls) == 3
    assert not c.post(URL + "recall", json={**q, "conversationId": "elsewhere"}).json()[
        "items"
    ]
