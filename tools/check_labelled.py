"""Compare the first five semantic matches on the legacy synthetic fixture."""

import json
import subprocess
import tempfile
from pathlib import Path
from statistics import quantiles
from time import perf_counter

from vec_memory.protocol import SCHEMA, entity, recall, remember
from vec_memory.storage import connect

ROOT = Path("../vec-memory").resolve()
FIXTURE = json.loads((ROOT / "test/fixtures/recall-labelled.json").read_bytes())


def evaluate(outputs):
    hits = returned = expected = wrong = 0
    for q, output in zip(FIXTURE["queries"], outputs, strict=True):
        need = set(q["expected"])
        actual = output[:5]
        hits += sum(any(label in text for text in actual) for label in need)
        wrong += int(any(not any(label in text for label in need) for text in actual))
        returned += len(actual)
        expected += len(need)
    return {
        "hits": hits,
        "expected": expected,
        "returned": returned,
        "incorrectQueries": wrong,
    }


def main():
    old = json.loads(
        subprocess.check_output(["node", "tools/evaluate-memory.mjs"], cwd=ROOT)
    )
    baseline = evaluate([row["actual"] for row in old["rows"]])
    with (
        tempfile.TemporaryDirectory() as tmp,
        connect(Path(tmp) / "fixture.sqlite", "demo", init=True) as db,
    ):
        db.executescript(SCHEMA)
        for i, m in enumerate(FIXTURE["memories"], 1):
            entity(db, m["actorId"], {"displayName": m["displayName"]})
            remember(
                db,
                {
                    **m,
                    "operationId": f"fixture-{i}",
                    "kind": "preference",
                    "source": "manual",
                },
            )
        outputs = []
        ms = []
        for _ in range(34):
            batch = []
            for q in FIXTURE["queries"]:
                start = perf_counter()
                r = recall(
                    db,
                    "demo",
                    "demo",
                    {k: v for k, v in q.items() if k != "expected"}
                    | {"preview": True, "limit": 5, "mode": "keyword"},
                )
                ms.append((perf_counter() - start) * 1000)
                batch.append(
                    [item["text"] for item in r["items"] if item["layer"] == "semantic"]
                )
            assert not outputs or outputs == batch
            outputs = batch
        python = evaluate(outputs)
        assert not db.execute("SELECT 1 FROM receipts").fetchone()
        print(
            {
                "node": baseline,
                "python": python,
                "queries": len(ms),
                "pythonPreviewP95ms": round(quantiles(ms, n=100)[94], 3),
            }
        )
        assert (
            python["hits"] >= baseline["hits"]
            and python["incorrectQueries"] <= baseline["incorrectQueries"]
        )


if __name__ == "__main__":
    main()
