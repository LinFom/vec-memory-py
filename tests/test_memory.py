import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from vec_memory import legacy
from vec_memory.api import create_app
from vec_memory.retrieval import build_index, search
from vec_memory.storage import connect, digest

M = {
    "messageId": "one",
    "actorId": "u",
    "conversationId": "a",
    "role": "user",
    "text": "喝茶",
    "timestamp": 1234,
    "scope": {"kind": "private", "id": "a"},
}
PATH = "/api/v1/spaces/a"


def test_node_compat():
    # From src/core/durable-log.mjs digest(), including a truncated surrogate.
    assert (
        digest({"b": "\ud83c", "a": [1e-7, 0.01, "中文"]})
        == "80312b09cbf1a298aea0cb00ca01468a03a9bf9244cf79d8ff4bd846c643cc32"
    )


def snapshot(tmp_path):
    src = tmp_path / "a"
    (src / "input").mkdir(parents=True)
    file = src / "input/messages.jsonl"
    prev = ""
    with file.open("wb") as out:
        for i in range(3):
            m = {**M, "messageId": str(i)}
            row = {
                "version": 1,
                "seq": i + 1,
                "previous": prev,
                "operationId": digest(str(i)),
                "fingerprint": digest(m),
                "data": {"message": m},
                "result": {"ok": True},
            }
            prev = row["hash"] = digest(row)
            out.write(json.dumps(row).encode() + b"\n")
    return src, file, tmp_path / "test.sqlite"


def test_resume(tmp_path, monkeypatch):
    src, file, db = snapshot(tmp_path)
    orig = legacy.verify

    def interrupt(row, n, prev):
        if n == 2:
            raise KeyboardInterrupt()
        return orig(row, n, prev)

    with monkeypatch.context() as patch:
        patch.setattr(legacy, "verify", interrupt)
        with pytest.raises(KeyboardInterrupt):
            legacy.migrate(src, db, 1)
    with pytest.raises(ValueError, match="incomplete"), connect(db, "a", readonly=True):
        pass
    legacy.migrate(src, db)
    legacy.migrate(src, db)
    with connect(db, "a", readonly=True) as con:
        assert len(search(con, "private", "a", "茶")) == 3
        assert (
            b"".join(r[0] for r in con.execute("select raw from journals order by seq"))
            == file.read_bytes()
        )
        with pytest.raises(sqlite3.OperationalError):
            con.execute("delete from messages")
    with (
        pytest.raises(ValueError, match="wrong space"),
        connect(db, "b", readonly=True),
    ):
        pass
    file.write_bytes(file.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed"):
        legacy.migrate(src, db)


def test_bad_chain(tmp_path):
    src, file, db = snapshot(tmp_path)
    file.write_bytes(file.read_bytes().replace(b'"seq": 2', b'"seq": 4'))
    with pytest.raises(ValueError, match="line 2"):
        legacy.migrate(src, db)


def test_http(tmp_path):
    db = tmp_path / "test.sqlite"
    with connect(db, "a", init=True):
        pass
    c = TestClient(create_app(db, "a", "secret"))
    assert c.get(PATH + "/doctor").status_code == 401
    c.headers.update({"Authorization": "Bearer secret"})
    assert c.get("/api/v1/spaces/b/doctor").status_code == 403
    resp = c.post(
        PATH + "/messages", json={"messages": [M, M, {**M, "text": "x"}, None]}
    ).json()
    assert [r["status"] for r in resp["results"]] == [
        "accepted",
        "duplicate",
        "conflict",
        "invalid",
    ]
    before = db.read_bytes()
    q = {"scope": M["scope"], "query": "茶"}
    assert c.post(PATH + "/history-search", json=q).json()["items"] == [M]
    assert (
        c.post(
            PATH + "/history-search", json={**q, "sharedSpaceIds": ["b"]}
        ).status_code
        == 403
    )
    assert (
        c.post(
            PATH + "/history-search", json={**q, "scope": {"kind": "group", "id": "a"}}
        ).json()["items"]
        == []
    )
    assert c.get(PATH + "/doctor").json()["pending"] == 1
    assert before == db.read_bytes()


def test_fts(tmp_path):
    from vec_memory.messages import ingest

    with connect(tmp_path / "fts.sqlite", "a", init=True) as db:
        items = [
            {**M, "text": '他爱喝茶 "test" OR a', "messageId": "1"},
            {
                **M,
                "text": "他爱喝茶",
                "messageId": "2",
                "scope": {"kind": "group", "id": "a"},
            },
        ]
        ingest(db, items)
        build_index(db)
        ingest(db, [{**M, "text": "我爱喝茶"}])
        for q in ("爱喝茶", "茶", "喝茶", '"test" OR', "xyz", "\x00"):
            assert search(db, "private", "a", q) == search(
                db, "private", "a", q, indexed=False
            )
        assert len(search(db, "private", "a", "爱喝茶")) == 2


def test_archive(tmp_path):
    from vec_memory.archive import FILES, audit, stage

    src, _file, db = snapshot(tmp_path)
    legacy.migrate(src, db)
    events = src / FILES["events"][0]
    events.parent.mkdir(parents=True)
    events.write_bytes(b'{"id":"one"}\n')
    stage(src, db)
    stage(src, db)
    with connect(db, "a") as con:
        assert audit(con) == {"journals/messages": 3, "archive/events": 1}
        with con:
            con.execute("DELETE FROM archive")
        with pytest.raises(ValueError, match="mismatch"):
            audit(con)


def test_trace_and_replay(tmp_path):
    from vec_memory.archive import trace
    from vec_memory.messages import ingest

    src, _, db = snapshot(tmp_path)
    legacy.migrate(src, db)
    with connect(db, "a") as con:
        record = trace(con, "messages", "1")[0]
        assert record == {**M, "messageId": "1"}
        assert ingest(con, [record])["duplicates"] == 1
        assert (
            ingest(con, [{**record, "text": "changed"}])["results"][0]["code"]
            == "MESSAGE_CONFLICT"
        )
        assert trace(con, "messages", "1") == [record]


def test_rollback_on_storage_error(tmp_path):
    db = tmp_path / "test.sqlite"
    with connect(db, "a", init=True) as con:
        con.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON jobs BEGIN SELECT RAISE(ABORT,'offline'); END"
        )
    c = TestClient(create_app(db, "a", "secret"))
    c.headers.update({"Authorization": "Bearer secret"})
    assert c.post(PATH + "/messages", json={"messages": [M]}).status_code == 503
    assert c.get(PATH + "/doctor").json()["messages"] == 0
