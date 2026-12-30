"""Synthetic ingestion, concurrent preview and endurance probes, all state disposable."""

import argparse
import json
import os
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
from fastapi.testclient import TestClient

from vec_memory.api import create_app
from vec_memory.retrieval import build_index
from vec_memory.storage import connect

ROOT = "/api/v1/spaces/load/"
OUT = Path("private/acceptance")
SCOPE = {"kind": "group", "id": "demo"}


def sample(i):
    return {
        "messageId": str(i),
        "actorId": "user",
        "text": f"synthetic-{i:06d}",
        "role": "user",
        "timestamp": 1700000000000 + i,
        "scope": SCOPE,
        "conversationId": "group:demo",
    }


def run(hours):
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / ("endurance.json" if hours else "load.json")
    if hours and target.exists():
        previous = json.loads(target.read_bytes())
        if not previous["complete"] and psutil.pid_exists(previous["pid"]):
            raise RuntimeError("Endurance test already running")
    stats = {
        "pid": os.getpid(),
        "targetHours": hours,
        "complete": False,
        "levels": {},
        "checks": 0,
    }

    def record():
        stats.update(
            elapsedSeconds=round(time.monotonic() - start, 3),
            rssMiB=round(psutil.Process().memory_info().rss / 1048576, 2),
        )
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(stats, indent=2), encoding="utf8")
        tmp.replace(target)

    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder) / "load.sqlite"
        with connect(db, "load", init=True) as con:
            build_index(con)
        with TestClient(
            create_app(db, "load", "test", background=True),
            headers={"Authorization": "Bearer test"},
        ) as c:
            start = time.monotonic()
            record()

            def query(i):
                tick = time.monotonic()
                text = sample(i)["text"]
                r = c.post(
                    ROOT + "doctor/preview",
                    json={"query": text, "scope": SCOPE, "mode": "keyword"},
                )
                r.raise_for_status()
                data = r.json()
                if data["receiptId"] or text not in data["block"]:
                    raise RuntimeError("preview mismatch")
                return (time.monotonic() - tick) * 1000

            for offset in range(0, 100000, 500):
                result = c.post(
                    ROOT + "messages",
                    json={"messages": [sample(i) for i in range(offset, offset + 500)]},
                )
                result.raise_for_status()
                if result.json()["accepted"] != 500:
                    raise RuntimeError("lost messages")
                if offset % 10000 == 0:
                    stats["written"] = offset + 500
                    record()
            stats["written"] = 100000
            stats["writeSeconds"] = round(time.monotonic() - start, 2)
            for n in [1, 5, 10, 20]:
                with ThreadPoolExecutor(max_workers=n) as pool:
                    times = list(pool.map(query, range(0, 100000, 500)))
                stats["levels"][n] = {
                    "count": len(times),
                    "p95Ms": round(sorted(times)[189], 2),
                    "medianMs": round(statistics.median(times), 2),
                }
                record()
            until = time.monotonic() + hours * 3600
            while time.monotonic() < until:
                query(stats["checks"] % 100000)
                stats["checks"] += 1
                record()
                time.sleep(min(15, max(0, until - time.monotonic())))
        with connect(db, "load", readonly=True) as con:
            if (
                con.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                or con.execute("SELECT count(*) FROM messages").fetchone() != (100000,)
                or con.execute("SELECT count(*) FROM receipts").fetchone() != (0,)
            ):
                raise RuntimeError("post-load audit failed")
        stats["complete"] = True
        record()
        print(stats)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=float, default=0)
    run(p.parse_args().hours)
