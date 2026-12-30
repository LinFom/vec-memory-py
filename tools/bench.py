"""Compare exact scope scan and FTS on an offline copy without printing chat content."""

import json
from argparse import ArgumentParser
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

from vec_memory.retrieval import search
from vec_memory.storage import connect


def benchmark(db, n):
    if not db.execute(
        "select 1 from sqlite_master where name='message_fts'"
    ).fetchone():
        raise ValueError("build index first")
    kind, sid, count = db.execute(
        "select scope_kind,scope_id,count(*) from messages group by scope_kind,scope_id order by count(*) desc limit 1"
    ).fetchone()
    samples = db.execute(
        "select substr(body,1,6) from messages where scope_kind=? and scope_id=? and length(body)>=6 order by time desc limit ?",
        (kind, sid, n),
    ).fetchall()
    times = [[], []]
    for i, (query,) in enumerate(samples):
        pair = []
        for mode in (i % 2, 1 - i % 2):
            start = perf_counter()
            pair.append(search(db, kind, sid, query, indexed=bool(mode)))
            times[mode].append((perf_counter() - start) * 1000)
        if pair[0] != pair[1]:
            raise ValueError(f"search mismatch at sample {i}")
    return {
        "scope_rows": count,
        "samples": len(samples),
        **{
            name: {
                "median_ms": round(median(t), 2),
                "p95_ms": round(quantiles(t, n=100, method="inclusive")[94], 2),
            }
            for name, t in zip(("scan", "fts"), times, strict=True)
        },
    }


if __name__ == "__main__":
    p = ArgumentParser()
    p.add_argument("database", type=Path)
    p.add_argument("space")
    p.add_argument("-n", type=int, default=20)
    a = p.parse_args()
    with connect(a.database, a.space, readonly=True) as db:
        print(json.dumps(benchmark(db, a.n)))
