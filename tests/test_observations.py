from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from test_protocol import MSG, SCOPE, URL, client

from vec_memory.capture import resolve
from vec_memory.observations import instant, iso
from vec_memory.state import timestamp
from vec_memory.storage import connect


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("VEC_REMINDER_TIMEZONE", "Asia/Shanghai")
    path = tmp_path / "demo.sqlite"
    with connect(path, "demo", init=True):
        pass
    return client(path), path


def send(c, *messages):
    result = c.post(URL + "messages", json={"messages": list(messages)})
    result.raise_for_status()
    return result.json()["reminderCapture"]


def listing(c, **kw):
    result = c.post(
        URL + "recall", json={"scope": SCOPE, "purpose": "query", "observations": kw}
    )
    result.raise_for_status()
    return result.json()


def test_revision(ctx):
    c, _ = ctx
    first = {
        **MSG,
        "text": "明天下午三点半提交报告",
        "timestamp": instant("2026-01-31T18:00:00Z"),
    }
    changed = {
        **first,
        "messageId": "m2",
        "text": "提交报告改到后天",
        "timestamp": first["timestamp"] + 1,
    }
    cancel = {
        **changed,
        "messageId": "m3",
        "text": "取消提交报告",
        "timestamp": changed["timestamp"] + 1,
    }
    assert send(c, first, first) == {"written": 1, "replayed": 1, "rejected": 0}
    assert listing(c)["records"][0]["payload"]["dueAt"] == instant(
        "2026-02-02T07:30:00Z"
    )
    assert (
        send(c, {**changed, "actorId": "x", "messageId": "x", "replyTo": "m1"})[
            "written"
        ]
        == 0
    )
    assert send(c, changed)["written"] == 1
    r = listing(c)["records"][0]
    assert r["revision"] == 2 and r["payload"]["duePrecision"] == "day"
    assert r["payload"]["dueAt"] == instant("2026-02-02T16:00:00Z")
    assert send(c, cancel)["written"] == 1
    assert not listing(c)["records"]
    assert listing(c, status="cancelled")["records"][0]["revision"] == 3
    assert listing(c, effectiveAt=first["timestamp"])["records"][0]["revision"] == 1
    assert send(c, changed)["replayed"] == 1


def test_ignore(ctx):
    c, _ = ctx
    for i, text in enumerate(
        [
            "明天买书？",
            "据说明天开会",
            "“明天开会”",
            "他明天去开会",
            "今天或明天开会",
            "明天上午开会",
        ]
    ):
        assert not send(c, {**MSG, "messageId": str(i), "text": text})["written"]
    assert not listing(c)["matches"]


def test_delivery(ctx):
    c, path = ctx
    now = timestamp()
    assert (
        send(
            c,
            {
                **MSG,
                "timestamp": now - 1,
                "text": "提醒我：" + iso(now + 300000).split(".")[0] + "Z 取快递",
            },
        )["written"]
        == 1
    )

    def get(**kwargs):
        return c.post(
            URL + "recall",
            json={
                "scope": SCOPE,
                "purpose": "automatic",
                "displayOnly": True,
                **kwargs,
            },
        ).json()

    assert get(suppressReminder=True)["receiptId"] is None
    assert get(preview=True)["receiptId"] is None
    with connect(path, "demo", readonly=True) as db:
        assert not db.execute("select 1 from reminders").fetchone()
    r = get()
    assert r["items"][0]["layer"] == "observation"
    assert not get()["receiptId"]
    with connect(path, "demo") as db, db:
        db.execute("update reminders set expires=0")
        db.execute("update receipts set expires=0")
    r = get()
    data = {"receiptId": r["receiptId"], "itemIds": [r["items"][0]["id"]]}
    assert c.post(URL + "adoptions", json=data).json()["adopted"] == 1
    assert c.post(URL + "adoptions", json=data).json()["replayed"]
    assert (
        not client(path)
        .post(
            URL + "recall",
            json={"scope": SCOPE, "purpose": "automatic", "displayOnly": True},
        )
        .json()["receiptId"]
    )


def test_count(ctx):
    c, path = ctx
    send(c, MSG)
    record = {
        "protocol": "vec-memory/record@1",
        "kind": "vec-memory.observation",
        "schemaVersion": 1,
        "operation": "put",
        "key": {"namespace": "n", "id": "a"},
        "revision": 1,
        "references": [
            {
                "key": {"namespace": "n", "id": "m1"},
                "revision": 1,
                "relation": "vec-memory.evidence",
            }
        ],
        "payload": {
            "subject": "a",
            "predicate": "drink",
            "amount": {"unit": "杯", "value": 2},
            "status": "observed",
        },
    }
    data = {"scope": SCOPE, "operationId": "first", "record": record}

    def post(**kw):
        return c.post(URL + "observations", json={**data, **kw})

    assert post(scope={"kind": "group", "id": "room"}).status_code == 400
    post().raise_for_status()
    assert post().json()["replayed"]
    assert post(operationId="stale").status_code == 409
    post(
        operationId="second", record={**record, "key": {"namespace": "n", "id": "b"}}
    ).raise_for_status()
    assert listing(c, operation="sum", unit="杯", limit=1)["aggregate"] == "4"
    assert listing(c, limit=1)["nextOffset"] == 1
    assert listing(c, operation="sum", unit="个")["aggregate"] is None
    with connect(path, "demo") as db, db:
        db.execute("delete from messages")
    result = listing(c, operation="count")
    assert result["aggregate"] is None and result["missingEvidence"] == 2


def test_dst():
    zone = ZoneInfo("America/New_York")
    assert (
        resolve(
            "明天凌晨两点开会",
            int(datetime(2026, 3, 7, 12, tzinfo=zone).timestamp() * 1000),
            zone,
        )
        is None
    )
