import base64
import gzip
import hashlib
import json

import pytest

from vec_memory.backup import backup, check_name, read_archive, restore
from vec_memory.protocol import SCHEMA
from vec_memory.state import lessons, timestamp, working_state
from vec_memory.storage import connect


@pytest.mark.parametrize("password", [None, "long-password"])
def test_native(tmp_path, password):
    db = tmp_path / "space.sqlite"
    out = tmp_path / "snapshot.vmb"
    now = timestamp()
    with connect(db, "a", init=True) as con:
        con.executescript(SCHEMA)
        working_state(
            con,
            {
                "updates": [
                    {"key": "thought", "at": now, "value": {"at": now, "text": "test"}}
                ]
            },
        )
        lessons(
            con,
            {
                "action": "replace",
                "key": "lessons-private-1",
                "rows": [{"id": "l1", "keys": [], "when": "when", "how": "how"}],
                "expected": None,
            },
        )
    info = backup(db, "a", out, password)
    assert info["database"] and info["encrypted"] == bool(password)
    assert read_archive(out, password) == info
    if password:
        with pytest.raises(ValueError):
            restore(out, tmp_path / "wrong", "a", "bad")
        assert not (tmp_path / "wrong").exists()
    for name, space, expected in [("other", "b", None), ("changed", "a", "bad")]:
        with pytest.raises(ValueError):
            restore(out, tmp_path / name, space, password, expected)
        assert not (tmp_path / name).exists()
    dest = tmp_path / "restore"
    assert restore(out, dest, "a", password, info["checksum"]) == info
    with connect(dest / "memory.sqlite", "a", readonly=True) as con:
        assert (
            lessons(con, {"action": "read", "key": "lessons-private-1"})["count"] == 1
        )
        assert (
            json.loads(con.execute("SELECT data FROM documents").fetchone()[0])[
                "slots"
            ][0]["value"]["text"]
            == "test"
        )
    with pytest.raises(ValueError):
        restore(out, dest, "a", password)
    out.write_bytes(out.read_bytes()[:-4])
    with pytest.raises(ValueError):
        restore(out, tmp_path / "bad", "a", password)
    assert not (tmp_path / "bad").exists()


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "C:/file",
        "a//path",
        "x\\y",
        "sub/aux.txt",
        "sub/CON",
        "/dir",
        "sub/file:stream",
        "bad.",
    ],
)
def test_reject_names(name):
    with pytest.raises(ValueError):
        check_name(name, set(), set())


def test_legacy(tmp_path):
    chunk = b"test"
    f = tmp_path / "one.vmb"
    item = {
        "name": "a.txt",
        "sha256": hashlib.sha256(chunk).hexdigest(),
        "size": 4,
        "data": base64.b64encode(chunk).decode(),
    }

    def emit(files):
        content = json.dumps(
            {
                "format": "vec-memory-backup",
                "version": 1,
                "kind": "space",
                "spaceId": "demo",
                "files": files,
            }
        ).encode()
        f.write_bytes(
            json.dumps(
                {
                    "version": 1,
                    "format": "vec-memory-envelope",
                    "encrypted": False,
                    "data": base64.b64encode(gzip.compress(content)).decode(),
                }
            ).encode()
        )

    emit([item])
    restore(f, tmp_path / "valid", "demo")
    assert (tmp_path / "valid/a.txt").read_bytes() == chunk
    for files in (
        [item, {**item, "name": "A.TXT"}],
        [{**item, "sha256": "x"}],
        [{**item, "name": "../bad"}],
    ):
        emit(files)
        with pytest.raises(ValueError):
            restore(f, tmp_path / "invalid", "demo")
        assert not (tmp_path / "invalid").exists()


def test_admin_restore_and_rollback(tmp_path):
    from fastapi.testclient import TestClient

    from vec_memory.api import create_app
    from vec_memory.retrieval import build_index

    db = tmp_path / "test.sqlite"
    with connect(db, "demo", init=True) as con:
        build_index(con)
    app = create_app(db, "demo", "client", admin_token="admin", background=False)
    user = TestClient(app, headers={"Authorization": "Bearer client"})
    admin = TestClient(app, headers={"Authorization": "Bearer admin"})
    url = "/api/v1/admin/backups"
    base = "/api/v1/spaces/demo"
    msg = {
        "scope": {"kind": "private", "id": "one"},
        "actorId": "user",
        "role": "user",
        "text": "original-secret-text",
        "timestamp": 1,
        "conversationId": "one",
    }

    def write(mid):
        assert (
            user.post(
                base + "/messages", json={"messages": [{**msg, "messageId": mid}]}
            ).json()["accepted"]
            == 1
        )

    def count():
        return user.get(base + "/doctor").json()["messages"]

    def create(mode):
        result = admin.post(
            url, json={"mode": mode, "spaceId": "demo", "includeRoleNotes": True}
        )
        result.raise_for_status()
        return result.json()["download"]

    def apply(route, checksum=None):
        if checksum is None:
            checksum = admin.post(route + "/preview", json={}).json()["checksum"]
        return admin.post(
            route + "/restore",
            json={
                "expectedChecksum": checksum,
                "spaceId": "demo",
                "owner": "demo",
                "replace": True,
            },
        )

    assert user.get(url + "/progress").status_code == 403
    write("before")
    omitted = admin.post(url, json={"mode": "full", "spaceId": "demo"}).json()[
        "download"
    ]
    request = {
        "action": "replace",
        "key": "lessons-private-9",
        "expected": None,
        "rows": [{"id": "role", "keys": [], "when": "today", "how": "demo"}],
    }
    user.post(base + "/role-memory", json=request).raise_for_status()
    apply(omitted).raise_for_status()
    assert (
        user.post(
            base + "/role-memory", json={"action": "read", "key": request["key"]}
        ).json()["count"]
        == 1
    )
    route = create("full")
    evidence = create("evidence")
    assert admin.get(evidence).content.startswith(b"VMB2")
    write("after")
    assert apply(route, "wrong").status_code == 409
    assert apply(evidence).status_code == 409
    assert count() == 2
    r = apply(route)
    assert r.status_code == 200, r.text
    assert count() == 1
    assert apply(url + "/" + r.json()["rollback"]).status_code == 200
    assert count() == 2
    assert not admin.get(url + "/progress").json()["active"]


def test_evidence_exclusions(tmp_path):
    from vec_memory.messages import ingest
    from vec_memory.retrieval import build_index

    db = tmp_path / "demo.sqlite"
    with connect(db, "demo", init=True) as con:
        con.executescript(SCHEMA)
        ingest(
            con,
            [
                {
                    "scope": {"kind": "group", "id": "one"},
                    "actorId": "a",
                    "role": "user",
                    "text": "unique-message-canary",
                    "timestamp": 1,
                    "conversationId": "g",
                    "messageId": "one",
                }
            ],
        )
        build_index(con)
        lessons(
            con,
            {
                "action": "replace",
                "key": "lessons-group-1",
                "expected": None,
                "rows": [
                    {
                        "id": "id",
                        "keys": [],
                        "when": "never",
                        "how": "private-lesson-canary",
                    }
                ],
            },
        )
    file = tmp_path / "evidence.vmb"
    report = backup(db, "demo", file, mode="evidence", include_roles=False)
    assert report["mode"] == "evidence"
    restore(file, tmp_path / "out", "demo")
    snapshot = tmp_path / "out/memory.sqlite"
    data = snapshot.read_bytes()
    assert b"unique-message-canary" not in data and b"private-lesson-canary" not in data
    with connect(snapshot, "demo", readonly=True) as con:
        assert con.execute("select count(*) from messages").fetchone()[0] == 0
        assert con.execute("select count(*) from lessons").fetchone()[0] == 0
    with connect(db, "demo", readonly=True) as con:
        assert con.execute("select count(*) from messages").fetchone()[0] == 1
