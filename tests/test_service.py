import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from test_protocol import MSG, SCOPE

from vec_memory import registry, settings
from vec_memory.service import create_service
from vec_memory.state import ProtocolError

ROOT = "/api/v1/admin/"
SP = "/api/v1/spaces/"


def headers(token):
    return {"Authorization": "Bearer " + token}


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "service"
    registry.initialize(path, "admin")
    return path


def add(c, s):
    owner = "project-" + s
    r = c.post(ROOT + "projects", json={"projectId": owner})
    r.raise_for_status()
    c.post(ROOT + "spaces", json={"spaceId": s, "owner": owner}).raise_for_status()
    return r.json()["token"]


def test_isolation_and_restart(root):
    def client():
        return TestClient(
            create_service(root, background=False), headers=headers("admin")
        )

    with client() as c:
        with ThreadPoolExecutor(max_workers=2) as workers:
            tokens = list(workers.map(lambda s: add(c, s), ["a", "b"]))
        assert "spaces" in c.get("/api/v1/version").json()["capabilities"]
        data = c.get(ROOT + "spaces").json()
        assert len(data["spaces"]) == 2 and "Hash" not in json.dumps(data)
        assert (
            c.post(
                ROOT + "spaces", json={"spaceId": "c", "owner": "project-a"}
            ).status_code
            == 400
        )
        assert (
            c.post(
                ROOT + "spaces", json={"spaceId": "A", "owner": "project-b"}
            ).status_code
            == 409
        )
        for name in ("CON", "..", "A/B", "NUL", "A:b"):
            assert (
                c.post(ROOT + "projects", json={"projectId": name}).status_code == 400
            )
        for s, t in zip(("a", "b"), tokens, strict=True):
            h = headers(t)
            assert c.get(ROOT + "spaces", headers=h).status_code == 403
            assert (
                c.get(
                    SP + s + "/status", headers=headers(registry.hashed(t))
                ).status_code
                == 401
            )
            assert c.get(SP + s + "/status", headers=h).json()["messages"] == 0
            assert (
                c.put(
                    SP + s + "/readers", headers=h, json={"projectIds": ["project-b"]}
                ).status_code
                == 403
            )
            assert (
                c.put(
                    ROOT + "spaces/" + s + "/readers", json={"projectIds": []}
                ).status_code
                == 200
            )
            assert (
                c.post(
                    SP + s + "/messages",
                    headers=h,
                    json={"messages": [{**MSG, "text": "independent " + s}]},
                ).json()["accepted"]
                == 1
            )
        assert (
            c.post(
                SP + "b/messages", headers=headers(tokens[0]), json={"messages": [MSG]}
            ).status_code
            == 403
        )
        assert c.get(SP + "a/doctor", headers=headers(tokens[1])).status_code == 403
        assert (
            c.post(
                SP + "a/recall",
                headers=headers(tokens[0]),
                json={"scope": SCOPE, "sharedSpaceIds": ["b"]},
            ).status_code
            == 403
        )
        r = c.post(
            SP + "a/recall",
            headers=headers(tokens[0]),
            json={"scope": SCOPE, "query": "independent"},
        ).json()
        receipt = r["receiptId"]
        assert (
            receipt
            and "independent a" in r["block"]
            and "independent b" not in r["block"]
        )
        with pytest.raises(RuntimeError), client():
            pass
    with client() as c:
        assert (
            c.post(
                SP + "b/adoptions",
                headers=headers(tokens[1]),
                json={"receiptId": receipt},
            ).status_code
            == 409
        )
        assert (
            c.post(
                SP + "a/adoptions",
                headers=headers(tokens[0]),
                json={"receiptId": receipt},
            ).json()["adopted"]
            == 1
        )
        for s, t in zip(("a", "b"), tokens, strict=True):
            assert c.get(SP + s + "/status", headers=headers(t)).json()["messages"] == 1
            r = c.post(
                SP + s + "/doctor/preview",
                headers=headers(t),
                json={"scope": SCOPE, "query": "independent"},
            ).json()
            assert r["items"][0]["text"] == "independent " + s and not r["receiptId"]


def test_settings(root):
    def client():
        return TestClient(
            create_service(root, background=False), headers=headers("admin")
        )

    with client() as c:
        t = add(c, "one")
        url = ROOT + "spaces/one/settings"
        assert c.get(url, headers=headers(t)).status_code == 403

        def patch(**opts):
            return c.put(url, json={"patch": opts})

        assert patch(
            embedApiKey="do-not-show", rememberEnabled=False, sceneCultureEnabled=True
        ).json()["restartRequired"]
        assert not patch(embedApiKey="").json()["keys"]
        assert (
            patch(rememberEnabled=True, embedBaseURL="http://example.net").status_code
            == 400
        )
        assert patch(reminderTimeZone="Mars/Test").status_code == 400
        assert patch(recentMemoryShares="other").status_code == 400
        info = c.get(url)
        assert "do-not-show" not in info.text
        assert (
            info.json()["secrets"]["embedApiKey"]
            and not info.json()["values"]["rememberEnabled"]
        )
        assert (
            c.post(SP + "one/memories", headers=headers(t), json={}).status_code == 400
        )
    with client() as c:
        assert (
            c.post(SP + "one/memories", headers=headers(t), json={}).status_code == 403
        )
        assert c.put(url, json={"patch": {"embedApiKey": None}}).status_code == 200
        assert "embedApiKey" not in c.get(url).json()["secrets"]


def test_backups(root):
    with TestClient(
        create_service(root, background=False), headers=headers("admin")
    ) as c:
        t = add(c, "one")
        add(c, "two")
        url = ROOT + "backups"
        assert (
            c.post(url, json={"spaceId": "one"}, headers=headers(t)).status_code == 403
        )
        r = c.post(
            url, json={"spaceId": "one", "mode": "full", "includeRoleNotes": True}
        )
        r.raise_for_status()
        file = r.json()["download"]
        assert c.get(file).content.startswith(b"VMB2")
        assert not c.get(url + "/progress").json()["active"]
        checksum = c.post(file + "/preview", json={}).json()["checksum"]
        c.post(
            SP + "one/messages", headers=headers(t), json={"messages": [MSG]}
        ).raise_for_status()
        data = {
            "owner": "project-two",
            "spaceId": "two",
            "replace": True,
            "expectedChecksum": checksum,
        }
        assert c.post(file + "/restore", json=data).status_code == 409
        data.update(spaceId="one", owner="project-one")
        result = c.post(file + "/restore", json=data).json()
        assert result["validated"]
        assert c.get(SP + "one/status", headers=headers(t)).json()["messages"] == 0
        assert c.get(url + "/" + result["rollback"]).status_code == 200


def test_fail_closed(root, tmp_path):
    bad = registry.load(root)
    bad["projects"] = {"p": {"tokenHash": registry.hashed("t")}}
    bad["spaces"] = {"one": {"owner": "p", "readers": ["p"]}}
    settings.save(root / "access.json", bad)
    with pytest.raises(ProtocolError):
        create_service(root)
    with pytest.raises(ProtocolError):
        registry.migrate_service(root, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_failed_registration_can_retry(root, monkeypatch):
    with TestClient(
        create_service(root, background=False),
        headers=headers("admin"),
        raise_server_exceptions=False,
    ) as c:
        c.post(ROOT + "projects", json={"projectId": "owner"}).raise_for_status()
        body = {"spaceId": "demo", "owner": "owner"}
        save = settings.save

        def fail(file, data):
            if file.name == "access.json":
                raise OSError("write failed")
            save(file, data)

        with monkeypatch.context() as m:
            m.setattr(settings, "save", fail)
            assert c.post(ROOT + "spaces", json=body).status_code == 500
        assert registry.load(root)["spaces"] == {}
        assert not registry.locate(root, "demo").exists()
        c.post(ROOT + "spaces", json=body).raise_for_status()
        assert c.get(SP + "demo/status").status_code == 200


def test_schema_and_duplicate_credentials(root):
    with TestClient(create_service(root, background=False)) as c:
        paths = c.get("/openapi.json").json()["paths"]
        assert "post" in paths[SP + "{sid}/recall"]
        assert "post" in paths[ROOT + "backups"]
        assert "get" in paths[ROOT + "spaces"]
        for path in (ROOT + "spaces", SP + "demo/status"):
            assert (
                c.get(
                    path,
                    headers=[
                        ("Authorization", "Bearer admin"),
                        ("Authorization", "Bearer other"),
                    ],
                ).status_code
                == 401
            )


def test_legacy_model_defaults(tmp_path):
    file = tmp_path / "settings.json"
    settings.save(
        file,
        {
            "embedBaseURL": "http://localhost:9999/v1",
            "embedModel": "test",
            "embedDimensions": "1024",
            "embedTimeoutMs": 0,
        },
    )
    assert "encoder" not in settings.options(file, False)
    for value, expected in [(0, 30), ("0", 30), (600000, 600)]:
        settings.save(file, {**settings.read(file), "embedTimeoutMs": value})
        encoder = settings.options(file, True)["encoder"]
        with encoder.client:
            assert (
                encoder.timeout == expected and encoder.identity["dimensions"] == 1024
            )


def test_agent_console_uses_only_configured_loopback_origins(root):
    with TestClient(
        create_service(root, embed_origins=["http://127.0.0.1:3300"])
    ) as client:
        page = client.get("/standalone.html?space=demo")
        assert page.status_code == 200
        assert page.headers["content-security-policy"].endswith(
            "frame-ancestors http://127.0.0.1:3300"
        )
        assert client.get("/api/v1/version").json()["implementation"] == "vec-memory-py"
    with pytest.raises(ValueError):
        create_service(root, embed_origins=["http://127.0.0.1.evil.example"])
