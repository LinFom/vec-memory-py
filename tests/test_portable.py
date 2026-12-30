import hashlib
import json

import pytest
from test_protocol import MSG, SCOPE, URL, client

from vec_memory.archive import audit
from vec_memory.portable import export_bundle, restore_bundle
from vec_memory.storage import connect


@pytest.fixture
def source(tmp_path):
    file = tmp_path / "demo.sqlite"
    with connect(file, "demo", init=True):
        pass
    c = client(file)
    c.post(
        URL + "messages",
        json={
            "messages": [
                MSG,
                {**MSG, "messageId": "m2", "text": "明天下午三点提交报告"},
            ]
        },
    ).raise_for_status()
    return file, c


def write(c):
    body = {
        "operationId": "demo",
        "scope": SCOPE,
        "title": "饮料",
        "detail": "喜欢喝茶",
        "tags": ["偏好"],
        "evidenceIds": ["m1"],
    }
    r = c.post(URL + "recent-memory", json=body)
    r.raise_for_status()
    assert c.post(URL + "recent-memory", json=body).json()["replayed"]
    assert (
        c.post(URL + "recent-memory", json={**body, "detail": "咖啡"}).status_code
        == 409
    )
    return r.json()["id"]


def test_recent(source):
    file, c = source
    key = write(c)
    with connect(file, "demo") as db, db:
        raw = db.execute(
            "SELECT raw FROM journals WHERE stream='recent-memory'"
        ).fetchone()[0]
        db.execute("DELETE FROM frozen_prefix")
        db.execute(
            "INSERT INTO snapshots VALUES('recent-memory',?,1)",
            (hashlib.sha256(raw).hexdigest(),),
        )
    query = {"scope": SCOPE, "query": "饮料"}
    assert (
        c.post(URL + "recent-memory/query", json=query).json()["items"][0]["id"] == key
    )
    preview = c.post(URL + "doctor/preview", json=query).json()
    assert preview["items"][0]["layer"] == "recent"
    assert not preview["receiptId"]
    r = c.post(URL + "recall", json=query).json()
    assert (
        c.post(URL + "adoptions", json={"receiptId": r["receiptId"]}).json()["adopted"]
        == 1
    )
    r = c.post(URL + "recent-memory/source", json={"scope": SCOPE, "id": key}).json()
    assert (
        r["available"]
        and not r["reinforced"]
        and r["messages"][0]["text"] == MSG["text"]
    )
    assert (
        c.post(
            URL + "recent-memory/source",
            json={"scope": {"kind": "group", "id": "room"}, "id": key},
        ).status_code
        == 404
    )
    with connect(file, "demo", readonly=True) as db:
        assert audit(db)["journals/recent-memory"] == 1
        assert db.execute("SELECT count(*) from journals").fetchone()[0] == 2


def test_bundle(source, tmp_path):
    file, c = source
    key = write(c)
    bundle = tmp_path / "bundle"
    restored = tmp_path / "restored"
    export_bundle(file, "demo", bundle, "vec-memory.capture", True)
    result = restore_bundle(bundle, "demo", restored)
    assert (
        result["messages"] == 2
        and result["logical"] == 1
        and result["observations"] == 1
    )
    assert write(client(restored / "memory.sqlite")) == key
    with pytest.raises(FileExistsError):
        restore_bundle(bundle, "demo", restored)


@pytest.mark.parametrize("issue", ["digest", "space", "path", "unsupported"])
def test_fail_closed(source, tmp_path, issue):
    file, _ = source
    bundle = tmp_path / "bundle"
    out = tmp_path / "new"
    meta = export_bundle(file, "demo", bundle, "vec-memory.capture", True)
    if issue == "space":
        meta["sourceSpace"] = "other"
    if issue == "path":
        meta["segments"][0]["file"] = "../records/messages.ndjson"
    if issue == "digest":
        meta["segments"][0]["sha256"] = "f" * 64
    if issue == "unsupported":
        meta["requiredCapabilities"] = ["unexpected"]
    (bundle / "manifest.json").write_bytes(json.dumps(meta).encode())
    with pytest.raises(ValueError):
        restore_bundle(bundle, "demo", out)
    assert not out.exists()
