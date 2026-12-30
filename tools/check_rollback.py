"""Replay a bounded synthetic write log from migrated Python to an offline Node clone."""

import os
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from vec_memory import registry, settings
from vec_memory.service import create_service

SCOPE = {"kind": "private", "id": "12345"}
BASE = "/api/v1/spaces/demo/"
ADMIN = secrets.token_urlsafe()
TOKEN = secrets.token_urlsafe()


@contextmanager
def node(root):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("VEC_", "OPENAI_", "QQ_", "NODE_"))
    }
    with subprocess.Popen(
        ["node", "tools/bench_node.mjs", "../vec-memory", root],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
    ) as proc:
        try:
            port = int(proc.stdout.readline().split()[1])
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=60
            ) as c:
                yield c
        finally:
            try:
                proc.communicate(b"stop\n", timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def call(c, path, data, admin=False, method="POST"):
    r = c.request(
        method,
        BASE + path,
        json=data,
        headers={"Authorization": "Bearer " + (ADMIN if admin else TOKEN)},
    )
    if r.status_code != 200:
        raise RuntimeError((path, r.status_code, r.text[:350]))
    return r.json()


def run(tmp):
    old = tmp / "node"
    new = tmp / "python"
    space = old / "spaces/demo"
    (space / "input").mkdir(parents=True)
    settings.save(space / "settings.json", {})
    settings.save(
        old / "access.json",
        {
            "version": 1,
            "adminHash": registry.hashed(ADMIN),
            "projects": {"test": {"tokenHash": registry.hashed(TOKEN)}},
            "spaces": {"demo": {"owner": "test", "readers": []}},
        },
    )
    now = int(time.time() * 1000)
    msg = {
        "scope": SCOPE,
        "actorId": "qq:12345",
        "conversationId": "private:12345",
        "timestamp": now - 1000,
        "role": "user",
        "messageId": "initial",
        "text": "初始记录",
    }
    with node(old) as c:
        assert call(c, "messages", {"messages": [msg]})["accepted"] == 1
    assert registry.migrate_service(old, new)["demo"]["messages"] == 1
    key = "lessons-private-12345"
    rows = [{"id": "tea", "keys": ["茶"], "when": "点饮料", "how": "问是否需要糖"}]
    delta = [
        ("entities/qq:12345", {"displayName": "甲方"}, False, "PUT"),
        ("entities/qq:23456", {"displayName": "乙方"}, False, "PUT"),
        (
            "messages",
            {
                "messages": [
                    {
                        **msg,
                        "messageId": "later",
                        "timestamp": now,
                        "text": "我喜欢茉莉花茶，也信任乙方",
                    }
                ]
            },
        ),
        (
            "memories",
            {
                "scope": SCOPE,
                "actorId": "qq:12345",
                "evidenceIds": ["later"],
                "operationId": "tea",
                "kind": "preference",
                "text": "喜欢茉莉花茶",
                "source": "assistant",
            },
        ),
        (
            "relationships",
            {
                "scope": SCOPE,
                "operationId": "trust",
                "kind": "attitude",
                "sourceActorId": "qq:12345",
                "targetActorId": "qq:23456",
                "predicate": "信任",
                "statement": "信任乙方",
                "evidenceIds": ["later"],
            },
            True,
        ),
        (
            "working-state",
            {
                "updates": [
                    {
                        "key": "thought",
                        "at": now,
                        "value": {"at": now, "text": "计划喝茶"},
                    }
                ]
            },
        ),
        (
            "role-memory",
            {"action": "replace", "key": key, "expected": None, "rows": rows},
        ),
        (
            "experiences",
            {
                "roleId": "one",
                "scope": SCOPE,
                "operationId": "trial",
                "status": "verified",
                "summary": "泡茶",
                "conditions": "水温",
                "cues": ["热水", "绿茶"],
                "outcome": "成功",
                "portable": True,
                "evidenceRefs": [
                    {"type": "trial", "id": "first", "sampleId": "one"},
                    {"type": "trial", "id": "second", "sampleId": "two"},
                ],
            },
        ),
    ]

    def verify(c):
        assert (
            call(c, "messages", {"messages": [msg, *delta[2][1]["messages"]]})[
                "duplicates"
            ]
            == 2
        )
        assert call(c, "role-memory", {"action": "read", "key": key})["rows"] == rows
        assert (
            call(c, "working-state", {"updates": []})["slots"][0]["value"]["text"]
            == "计划喝茶"
        )
        assert (
            call(
                c,
                "experiences/query",
                {
                    "scope": SCOPE,
                    "roleId": "one",
                    "purpose": "automatic",
                    "query": "热水绿茶",
                },
            )["items"][0]["summary"]
            == "泡茶"
        )
        assert any(
            e.get("record", {}).get("predicate") == "信任"
            for e in call(c, "graph", {"scope": SCOPE}, True)["edges"]
        )
        r = call(
            c,
            "recall",
            {
                "scope": SCOPE,
                "query": "茉莉花茶",
                "preview": True,
                "mode": "keyword",
                "limit": 5,
            },
        )
        assert any(
            "喜欢茉莉花茶" in i["text"] and i["layer"] == "semantic" for i in r["items"]
        )

    with TestClient(create_service(new, background=False)) as c:
        for entry in delta:
            call(c, *entry)
    with TestClient(create_service(new, background=False)) as c:
        verify(c)
    with node(old) as c:
        for entry in delta:
            call(c, *entry)
    with node(old) as c:
        verify(c)
    print(
        "PASS: Node -> Python -> Node, synthetic API log, restart, messages/fact/relationship/role/experience"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        run(Path(d))
