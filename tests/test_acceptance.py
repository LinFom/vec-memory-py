"""Acceptance probes use temporary worlds, no model endpoints or production tokens."""

import json
import sqlite3
import subprocess
import sys

import httpx
import pytest
from fastapi.testclient import TestClient
from test_cognition import PATH, SCOPE, msg

from vec_memory.api import create_app
from vec_memory.cognition import process
from vec_memory.embedding import QueryEncoder
from vec_memory.messages import ingest
from vec_memory.protocol import SCHEMA
from vec_memory.storage import connect


def test_120_cognition_timelines(tmp_path):
    with connect(tmp_path / "world.sqlite", "demo", init=True) as db:
        db.executescript(SCHEMA)
        for i in range(120):
            actor = f"user{i}"
            topic = [
                "花茶",
                "苹果",
                "钢琴",
                "跑步",
                "猫咪",
                "画画",
                "游泳",
                "旅行",
                "草莓",
                "小说",
                "编程",
                "蘑菇",
            ][i // 10]
            like = "我喜欢" + topic
            cases = [
                ([(1, like), (2, like)], 2, 1),
                ([(1, like), (1, like)], 2, 0),
                ([(1, like), (32, like)], 2, 0),
                ([(1, like), (2, "我不再喜欢" + topic + "了")], 2, 0),
                ([(1, like), (2, "他说" + like)], 1, 0),
                ([(1, like), (2, like + "吗")], 1, 0),
                ([(1, like), (2, "开玩笑" + like)], 1, 0),
                ([(1, like), (2, "如果" + like)], 1, 0),
                ([(2, like), (1, like), (3, "我讨厌" + topic)], 3, 1),
                ([(2, like), (1, like)], 1, 0),
            ]
            steps, statements, impressions = cases[i % 10]
            messages = [
                {
                    **msg(
                        f"{i}-{j}",
                        text,
                        day,
                        "assistant" if i % 10 == 9 and j else "user",
                    ),
                    "actorId": actor,
                }
                for j, (day, text) in enumerate(steps)
            ]
            for m in messages:
                assert ingest(db, [m])["accepted"] == 1
                assert process(db) == 1
            assert ingest(db, messages)["duplicates"] == len(steps)
            assert process(db) == 0
            assert db.execute(
                "SELECT count(*) FROM statements WHERE actor=?", (actor,)
            ).fetchone() == (statements,)
            records = db.execute(
                "SELECT support,content FROM impressions WHERE actor=?", (actor,)
            ).fetchall()
            assert len(records) == impressions
            for refs, content in records:
                assert (
                    set(json.loads(refs)) == {f"{i}-0", f"{i}-1"} and topic in content
                )
            if i % 10 in (3, 8):
                assert db.execute(
                    "SELECT value FROM statements WHERE actor=? ORDER BY at DESC LIMIT 1",
                    (actor,),
                ).fetchone()[0] in ("讨厌", "不再喜欢")


def test_1000_read_only_checks(tmp_path):
    path = tmp_path / "world.sqlite"
    with connect(path, "demo", init=True) as db:
        db.executescript(SCHEMA)
        ingest(db, [msg(1, "我喜欢花茶", 1)])
    calls = []

    def unexpected(request):
        calls.append(request)
        raise AssertionError("diagnostics called external model")

    enc = QueryEncoder(
        {"endpoint": "http://localhost", "model": "mock", "dimensions": 2},
        httpx.MockTransport(unexpected),
    )
    with (
        TestClient(
            create_app(path, "demo", "test", enc, background=False),
            headers={"Authorization": "Bearer test"},
        ) as client,
        connect(path, "demo", readonly=True) as reader,
    ):
        before = list(reader.iterdump())
        version = reader.execute("PRAGMA data_version").fetchone()
        for _ in range(500):
            assert client.get(PATH + "doctor").json()["readOnly"]
            preview = client.post(
                PATH + "doctor/preview",
                json={
                    "scope": SCOPE,
                    "query": "花茶",
                    "preview": False,
                    "purpose": "automatic",
                },
            ).json()
            assert preview["receiptId"] is None
        assert not calls and list(reader.iterdump()) == before
        assert reader.execute("PRAGMA data_version").fetchone() == version


def test_killed_writer_recovery(tmp_path):
    path = tmp_path / "world.sqlite"
    with connect(path, "demo", init=True) as db:
        db.executescript(SCHEMA)
        ingest(db, [msg(1, "我喜欢花茶", 1)])
    code = """
import sqlite3,sys,os
db=sqlite3.connect(sys.argv[1])
db.execute("BEGIN IMMEDIATE")
db.execute("DELETE FROM jobs")
db.execute("DELETE FROM messages")
os._exit(73)
"""
    assert (
        subprocess.run(
            [sys.executable, "-c", code, str(path)], check=False, timeout=15
        ).returncode
        == 73
    )
    with connect(path, "demo") as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert ingest(db, [msg(1, "我喜欢花茶", 1)])["duplicates"] == 1
        assert process(db) == 1 and process(db) == 0


def test_sqlite_full_rolls_back_whole_batch(tmp_path):
    path = tmp_path / "full.sqlite"
    with connect(path, "demo", init=True) as db:
        db.executescript(SCHEMA)
        ingest(db, [msg(1, "first", 1)])
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={pages}")
        with pytest.raises(sqlite3.OperationalError) as failure:
            ingest(db, [msg(2, "second", 2), msg(3, "z" * 99000, 3)])
        assert failure.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    with connect(path, "demo") as db:
        assert db.execute("SELECT id FROM messages").fetchall() == [("1",)]
        assert db.execute("SELECT id FROM jobs").fetchall() == [("1",)]
        assert ingest(db, [msg(2, "second", 2)])["accepted"] == 1


def test_interrupted_archive_never_publishes_partial_state(tmp_path, monkeypatch):
    from vec_memory import backup

    path = tmp_path / "world.sqlite"
    archive = tmp_path / "world.vmb"
    target = tmp_path / "replacement"
    with connect(path, "demo", init=True) as db:
        db.executescript(SCHEMA)
        ingest(db, [msg(1, "first", 1)])

    def interrupt(phase, *args):
        if phase == "verify":
            raise InterruptedError("cancelled before verification")

    with pytest.raises(InterruptedError):
        backup.backup(path, "demo", archive, progress=interrupt)
    assert not archive.exists()
    info = backup.backup(path, "demo", archive)
    with connect(path, "demo") as db:
        ingest(db, [msg(2, "after snapshot", 2)])

    def cancel_validation(*args):
        raise InterruptedError("cancelled after unpacking")

    with monkeypatch.context() as m:
        m.setattr(backup, "validate_db", cancel_validation)
        with pytest.raises(InterruptedError):
            backup.restore(archive, target, "demo")
    assert not target.exists()
    backup.restore(archive, target, "demo", expected=info["checksum"])
    for dbfile, n in [(path, 2), (target / "memory.sqlite", 1)]:
        with connect(dbfile, "demo", readonly=True) as con:
            assert con.execute("SELECT count(*) FROM messages").fetchone() == (n,)
            assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_writer_contention_retry(tmp_path):
    path = tmp_path / "locked.sqlite"
    rows = [msg(1, "first", 1), msg(2, "second", 2)]
    with connect(path, "demo", init=True) as writer, connect(path, "demo") as retry:
        writer.executescript(SCHEMA)
        writer.execute("BEGIN IMMEDIATE")
        retry.execute("PRAGMA busy_timeout=10")
        with pytest.raises(sqlite3.OperationalError) as failure:
            ingest(retry, rows)
        assert failure.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert retry.execute("SELECT count(*) FROM messages").fetchone() == (0,)
        writer.rollback()
        assert ingest(retry, rows)["accepted"] == 2
        assert ingest(retry, rows)["duplicates"] == 2
        assert process(retry) == 2
