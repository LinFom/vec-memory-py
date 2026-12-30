"""Rehearse a two-world service migration with local snapshots and temporary credentials."""

import json
import secrets
import shutil
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from vec_memory import registry
from vec_memory.storage import connect


def main():
    base = Path("private/bench-v1")
    names = ["qq-main", "qq-secondary"]
    with tempfile.TemporaryDirectory(dir="private") as tmp:
        source = Path(tmp) / "old"
        target = Path(tmp) / "new"
        admin = secrets.token_urlsafe(32)
        tokens = {s: secrets.token_urlsafe(32) for s in names}
        access = {
            "version": 1,
            "adminHash": registry.hashed(admin),
            "projects": {},
            "spaces": {},
        }
        expected = {}
        for sid in names:
            folder = base / sid
            expected[sid] = json.loads((folder / "python/migration.json").read_bytes())[
                "messages"
            ]
            shutil.copytree(folder / "node/spaces" / sid, source / "spaces" / sid)
            owner = "owner-" + sid
            access["projects"][owner] = {"tokenHash": registry.hashed(tokens[sid])}
            access["spaces"][sid] = {"owner": owner, "readers": []}
        registry.settings.save(source / "access.json", access)
        print("Migrating isolated snapshots", flush=True)
        report = registry.migrate_service(source, target)
        assert registry.load(target) == access
        from vec_memory.service import create_service

        for cycle in range(2):
            with TestClient(create_service(target, background=False)) as client:
                for sid in names:
                    headers = {"Authorization": "Bearer " + tokens[sid]}
                    path = "/api/v1/spaces/" + sid + "/"
                    other = names[1 - names.index(sid)]
                    assert (
                        client.get(
                            "/api/v1/spaces/" + other + "/readiness", headers=headers
                        ).status_code
                        == 403
                    )
                    result = client.get(path + "status", headers=headers).json()
                    assert result["messages"] == expected[sid] + cycle
                    assert report[sid]["messages"] == expected[sid]
                    msg = {
                        "messageId": "world-test",
                        "scope": {"kind": "private", "id": "test"},
                        "conversationId": "private:test",
                        "text": "synthetic-" + sid,
                        "actorId": "test",
                        "role": "user",
                        "timestamp": 12345,
                    }
                    reply = client.post(
                        path + "messages", json={"messages": [msg]}, headers=headers
                    ).json()
                    assert reply["duplicates" if cycle else "accepted"] == 1
                    result = client.post(
                        path + "doctor/preview",
                        json={
                            "scope": msg["scope"],
                            "query": "synthetic",
                            "mode": "keyword",
                        },
                        headers=headers,
                    ).json()
                    assert (
                        sid in result["block"]
                        and other not in result["block"]
                        and not result["receiptId"]
                    )
                    with connect(
                        target / "spaces" / sid / "memory.sqlite", sid, readonly=True
                    ) as db:
                        assert db.execute(
                            "SELECT count(*) FROM receipts"
                        ).fetchone() == (0,)
                    print(
                        sid,
                        report[sid],
                        "restart" if cycle else "first boot",
                        "PASS",
                        flush=True,
                    )


if __name__ == "__main__":
    main()
