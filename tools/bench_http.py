"""Matched local HTTP benchmarks. Only aggregates and sample fingerprints leave memory."""

import argparse
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import psutil

from vec_memory.legacy import checksum
from vec_memory.storage import connect, digest


def samples(file, space):
    rng = random.Random(42)
    cases = []
    with connect(file, space, readonly=True) as db:
        n = db.execute("select count(*) from messages").fetchone()[0]
        for rowid in rng.sample(range(1, n + 1), min(n, 10000)):
            row = db.execute(
                """SELECT m.scope_kind,m.scope_id,m.conversation,m.body,j.raw FROM messages m JOIN journals j ON j.stream='messages' AND j.seq=m.seq WHERE m.rowid=?""",
                (rowid,),
            ).fetchone()
            if not row:
                continue
            kind, sid, conversation, body, raw = row
            words = re.findall(r"[\u4e00-\u9fff]{3,8}", body)
            if not words or json.loads(raw)["data"]["message"]["role"] != "user":
                continue
            cases.append(
                {
                    "scope": {"kind": kind, "id": sid},
                    "query": rng.choice(words),
                    "purpose": "query",
                    "conversationId": conversation,
                    "limit": 5,
                    "mode": "keyword",
                    "preview": True,
                    "agentView": True,
                }
            )
            if len(cases) == 221:
                break
        assert len(cases) == 221
        return n, cases


def execute(command, token, space, cases, warm, observer=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("VEC_", "QQ_", "OPENAI_", "NODE_"))
    }
    env["VEC_TOKEN"] = token
    client = httpx.Client(
        trust_env=False, timeout=180, headers={"Authorization": "Bearer " + token}
    )
    start = time.perf_counter()
    child = subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    stop = threading.Event()
    peak = 0

    def monitor():
        nonlocal peak
        while not stop.is_set():
            try:
                parent = psutil.Process(child.pid)
                peak = max(
                    peak,
                    sum(
                        p.memory_info().rss
                        for p in [parent, *parent.children(recursive=True)]
                    ),
                )
            except psutil.Error:
                pass
            stop.wait(0.1)

    monitor_thread = threading.Thread(target=monitor, daemon=True)
    if observer is None:
        monitor_thread.start()
    try:
        process = psutil.Process(child.pid)
        line = child.stdout.readline()
        if not line.startswith(b"PORT "):
            raise RuntimeError("server failed to start")
        base = (
            "http://127.0.0.1:"
            + str(int(line.split()[1]))
            + "/api/v1/spaces/"
            + space
            + "/"
        )
        with client:
            client.base_url = base
            listening = round((time.perf_counter() - start) * 1000, 2)

            def call(body):
                response = client.post("recall", json=body)
                data = response.json()
                if (
                    response.status_code != 200
                    or "items" not in data
                    or data.get("receiptId")
                ):
                    raise RuntimeError(
                        (
                            response.status_code,
                            data.get("code"),
                            str(data.get("error", {}).get("code"))
                            if isinstance(data.get("error"), dict)
                            else None,
                        )
                    )
                for item in data["items"]:
                    if item.get("spaceId", space) != space:
                        raise RuntimeError("space mismatch")
                if observer is not None:
                    observer(data)
                return data["items"]

            ready = client.get("readiness")
            assert ready.status_code == 200 and ready.json()["ready"]
            readiness = round((time.perf_counter() - start) * 1000, 2)
            if observer is not None:
                for case in cases:
                    call(case)
                return
            call(cases[0])
            first = round((time.perf_counter() - start) * 1000, 2)
            result = {
                "listening_ms": listening,
                "ready_ms": readiness,
                "first_ms": first,
            }
            if warm:
                for case in cases[1:21]:
                    call(case)
                times = []
                hits = 0
                for case in cases[21:]:
                    t = time.perf_counter()
                    items = call(case)
                    times.append((time.perf_counter() - t) * 1000)
                    hits += bool(items)
                result.update(
                    p95_ms=round(sorted(times)[189], 3),
                    median_ms=round(statistics.median(times), 3),
                    nonempty=hits,
                    queries=len(times),
                )
            procs = [process, *process.children(recursive=True)]
            result["peak_mib"] = round(
                max(p.memory_info().peak_wset for p in procs) / 1048576, 2
            )
            result["tree_peak_mib"] = round(peak / 1048576, 2)
            return result
    finally:
        stop.set()
        if monitor_thread.is_alive():
            monitor_thread.join()
        try:
            child.communicate(b"stop\n", timeout=12)
        except subprocess.TimeoutExpired:
            for sub in psutil.Process(child.pid).children(recursive=True):
                sub.kill()
            child.kill()
            child.wait()


def run(root, space, n, replay=None, output=None):
    source = root / space
    file = source / "python/memory.sqlite"
    old = source / "node/spaces" / space / "input/messages.jsonl"
    with connect(file, space, readonly=True) as db:
        assert db.execute(
            "select checksum from snapshots where stream='messages' and complete=1"
        ).fetchone() == (checksum(old),)
    count, cases = samples(file, space)
    report = {
        "space": space,
        "messages": count,
        "sample": digest(cases),
        "node": [],
        "python": [],
    }
    with tempfile.TemporaryDirectory(dir=root) as temp:
        folder = Path(temp)
        shutil.copytree(source / "node", folder / "node")
        shutil.copytree(source / "python", folder / "python")
        token = secrets.token_urlsafe(32)
        access = {
            "version": 1,
            "adminHash": secrets.token_hex(32),
            "projects": {
                "bench": {"tokenHash": hashlib.sha256(token.encode()).hexdigest()}
            },
            "spaces": {space: {"owner": "bench", "readers": []}},
        }
        (folder / "node/access.json").write_text(json.dumps(access), encoding="utf8")
        assert (
            json.loads((folder / "node/spaces" / space / "settings.json").read_bytes())
            == {}
        )
        commands = {
            "node": ["node", "tools/bench_node.mjs", "../vec-memory", folder / "node"],
            "python": [
                sys.executable,
                "tools/bench_python.py",
                folder / "python/memory.sqlite",
                space,
            ],
        }
        if replay:
            return replay(commands, token, space, file)
        for i in range(n):
            for key in ["node", "python"] if i % 2 == 0 else ["python", "node"]:
                row = execute(commands[key], token, space, cases, i == n - 1)
                print(space, i, key, row, flush=True)
                report[key].append(row)
                ((output or root) / (space + f"-{n}-http-v2.json")).write_text(
                    json.dumps(report, indent=2), encoding="utf8"
                )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path)
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("spaces", nargs="*", default=["qq-main", "qq-secondary"])
    args = p.parse_args()
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    for name in args.spaces:
        run(Path("private/bench-v1"), name, args.runs, output=args.output)
