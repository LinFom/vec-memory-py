import base64

from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE, URL

from vec_memory import incremental, local_vl, settings
from vec_memory.api import create_app
from vec_memory.cognition import process
from vec_memory.storage import connect


def test_local_image(tmp_path, monkeypatch):
    cfg = tmp_path / "settings.json"
    settings.save(
        cfg,
        {
            "localVL": True,
            "embedBaseURL": "https://invalid.example",
            "embedModel": "remote",
        },
    )
    assert "encoder" not in settings.options(cfg, False)
    encoder = settings.options(cfg, True)["encoder"]
    calls = []

    def run(payload, timeout):
        calls.append(payload)
        return [1.0] + [0.0] * 2047

    monkeypatch.setattr(local_vl.worker, "request", run)
    file = tmp_path / "test.sqlite"
    with connect(file, "demo", init=True):
        pass
    c = TestClient(
        create_app(file, "demo", "test", encoder, background=False),
        headers={"Authorization": "Bearer test"},
    )
    image = base64.b64encode(b"\x89PNG\r\n\x1a\nexample").decode()
    msg = {**MSG, "text": "[图片]"}
    assert c.post(URL + "messages", json={"messages": [msg]}).json()["localImageUpload"]
    body = {k: msg[k] for k in ("messageId", "conversationId", "actorId")}
    body["image"] = image
    for patch in (
        {"image": "https://example.com"},
        {"actorId": "b"},
        {"conversationId": "private:elsewhere"},
    ):
        assert c.post(URL + "messages/image", json={**body, **patch}).status_code == 400
    for duplicate in (False, True):
        assert (
            c.post(URL + "messages/image", json=body).json()["duplicate"] is duplicate
        )
    with connect(file, "demo") as db:
        process(db, encoder=encoder)
        assert incremental.tick(db, encoder)
        assert not incremental.tick(db, encoder)
    assert calls == [{"text": "", "image": image, "document": True}]
    for q in ({"query": "猫猫"}, {"queryImage": image}):
        result = c.post(URL + "recall", json={"scope": SCOPE, **q}).json()
        assert result["items"][0]["sourceRefs"][0]["imageSha256"]
        assert image not in str(result)
    assert calls[-1]["image"] == image
    assert not c.post(
        URL + "recall", json={"scope": SCOPE, "actorIds": ["b"], "queryImage": image}
    ).json()["items"]
    assert (
        c.post(
            URL + "recall", json={"scope": SCOPE, "preview": True, "queryImage": image}
        ).status_code
        == 400
    )
    assert len(calls) == 3
