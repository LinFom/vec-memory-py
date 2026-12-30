import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE, URL
from test_reflection import provider, reply

from vec_memory import incremental, reflection, work
from vec_memory.api import create_app
from vec_memory.archive import audit, stage
from vec_memory.embedding import QueryEncoder
from vec_memory.storage import connect


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "demo"
    legacy = root / "legacy/data/memory-vec/consolidate"
    legacy.mkdir(parents=True)
    (legacy / "state.json").write_text(
        json.dumps(
            {"chats": {"private:room": {"lastTs": 30, "freshFrom": 42, "freshTs": 45}}}
        )
    )
    (legacy / "events.jsonl").write_text(
        json.dumps({"id": "event", "chatKey": "private:room", "fromTs": 12, "toTs": 15})
        + "\n"
    )
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True):
        pass
    stage(root, file)
    model = provider(lambda req: reply([]))
    model.automatic = False
    embed = QueryEncoder(
        {
            "endpoint": "http://localhost",
            "model": "test",
            "dimensions": 2,
            "indexMessages": True,
            "indexEvents": True,
        },
        httpx.MockTransport(
            lambda req: httpx.Response(200, json={"data": [{"embedding": [1, 0]}]})
        ),
    )
    c = TestClient(
        create_app(file, "demo", "user", embed, provider=model),
        headers={"Authorization": "Bearer user"},
    )
    msgs = [
        {**MSG, "messageId": str(i), "timestamp": i}
        for i in (10, 12, 20, 31, 42, 46, 50)
    ]
    msgs.extend(
        [
            {**MSG, "role": "assistant", "messageId": "bot", "timestamp": 15},
            {
                **MSG,
                "messageId": "else",
                "scope": {"kind": "group", "id": "room"},
                "timestamp": 10,
            },
        ]
    )
    assert c.post(URL + "messages", json={"messages": msgs}).json()["accepted"] == 9
    return file, c, model, embed


def test_coverage_and_repair(setup):
    file, c, model, embed = setup
    period = {"from": 10, "to": 50}

    def coverage():
        return c.post(URL + "coverage", json={"scope": SCOPE, **period}).json()

    assert coverage() == {
        "ok": True,
        "messages": 6,
        "events": 1,
        "pending": 2,
        "eligible": 2,
        "cursor": 30,
        "freshCursor": 45,
        "repairedThrough": 0,
    }
    assert (
        c.post(
            URL + "coverage", json={"scope": SCOPE, "from": 0, "to": 604800001}
        ).status_code
        == 400
    )
    body = {
        "operationId": "repair1",
        "type": "consolidate",
        "scope": SCOPE,
        "repair": period,
    }
    task = c.post(URL + "jobs", json=body).json()
    assert task["job"]["status"] == "queued"
    jid = task["jobId"]
    assert c.post(URL + "jobs", json=body).json()["jobId"] == jid
    assert c.post(URL + "jobs", json={**body, "limit": 1}).status_code == 409
    with connect(file, "demo") as db:
        assert not work.tick(db, embed)
        assert reflection.tick(db, model)
    with connect(file, "demo") as restarted:
        assert work.tick(restarted, embed)
        assert audit(restarted)["archive/consolidation-state"] == 1
        assert {
            r[0] for r in restarted.execute("select id from processed_messages")
        } == {"10", "20"}
    report = coverage()
    assert (
        report["eligible"] == 0
        and report["repairedThrough"] == 20
        and report["cursor"] == 30
        and report["pending"] == 2
    )
    assert c.get(URL + "jobs/" + jid).json()["job"]["status"] == "completed"
    assert len(c.get(URL + "jobs").json()["jobs"]) == 1
    c.post(
        URL + "jobs", json={"type": "consolidate", "scope": SCOPE}
    ).raise_for_status()
    with connect(file, "demo") as db:
        assert not work.tick(db, embed)
        assert reflection.tick(db, model)
        assert work.tick(db, embed)
        assert {r[0] for r in db.execute("select id from processed_messages")} == {
            "10",
            "20",
            "31",
            "46",
            "50",
        }
    assert coverage()["pending"] == 0


def test_index_and_fts(setup):
    file, c, _, embed = setup
    jid = c.post(URL + "jobs", json={"type": "index", "scope": SCOPE}).json()["jobId"]
    with connect(file, "demo") as db:
        assert not work.tick(db, embed)
        for _ in range(7):
            assert incremental.tick(db, embed)
        assert not incremental.tick(db, embed)
        assert work.tick(db, embed)
    assert c.get(URL + "jobs/" + jid).json()["job"]["result"]["processed"] == 7
    with c:
        job = c.post(URL + "jobs", json={"type": "history-lexical"}).json()["jobId"]
        for _ in range(60):
            row = c.get(URL + "jobs/" + job).json()["job"]
            if row["status"] == "completed":
                break
            time.sleep(0.1)
        assert row["result"] == {"indexed": 9}
        assert c.get(URL + "doctor").json()["fts"]


def test_reembed_failure_preserves_active_index(setup):
    file, c, _, embed = setup
    broken = QueryEncoder(
        {
            "endpoint": "http://localhost",
            "model": "test",
            "dimensions": 2,
            "indexMessages": True,
            "indexEvents": True,
        },
        httpx.MockTransport(lambda req: httpx.Response(503)),
    )
    with connect(file, "demo") as db, db:
        db.execute(
            "INSERT INTO reflections VALUES('e','private:room','a','event','tea','喝茶',20,'[]',NULL,'event-summary','seed')"
        )
        incremental.schedule(db, embed, "event", "e", "private:room", "a")
    with connect(file, "demo") as db:
        assert incremental.tick(db, embed)
        select = "SELECT vector,source FROM document_vectors WHERE kind='event'"
        before = db.execute(select).fetchone()
        assert before[0]
        jid = c.post(
            URL + "jobs", json={"type": "index", "reembedEvents": True, "scope": SCOPE}
        ).json()["jobId"]
        assert not work.tick(db, embed)
        assert db.execute(select).fetchone() == before
        assert incremental.tick(db, broken)
        assert db.execute(select).fetchone() == before
        with db:
            db.execute("UPDATE document_vectors SET attempts=4 WHERE kind='event'")
        for _ in range(7):
            assert incremental.tick(db, embed)
        assert work.tick(db, embed)
        assert db.execute(select).fetchone() == before
        assert work.describe(db, jid)["status"] == "failed"
        assert "JOB_ISSUE" in {
            item["code"] for item in c.get(URL + "doctor").json()["checks"]
        }
