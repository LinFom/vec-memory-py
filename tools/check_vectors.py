"""Verify active-slot mapping and top matches against the original uncompressed vectors."""

import argparse
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from vec_memory.protocol import SCHEMA, recall
from vec_memory.storage import connect
from vec_memory.vectors import VectorIndex, matrix_path, read_generation


def check(source, file):
    # Frozen snapshots may predate newer schema. Match service startup on a private copy.
    with TemporaryDirectory(dir=file.parent) as tmp:
        copy = Path(tmp) / "memory.sqlite"
        with (
            connect(file, source.name, readonly=True) as db,
            connect(copy, source.name, init=True) as out,
        ):
            db.backup(out)
            out.executescript(SCHEMA)
            sha = json.loads(
                out.execute("SELECT data FROM vector_manifest").fetchone()[0]
            )["checksum"]
            shutil.copyfile(matrix_path(file, sha), matrix_path(copy, sha))
        verify(source, copy)


def verify(source, file):
    generation, _, rows, original = read_generation(source)
    with connect(file, source.name, readonly=True) as db:
        index = VectorIndex(file, source.name, db)
        assert not index.error and index.info["generation"] == generation
        slots = {r["slot"]: r for r in rows}
        n = 0
        times = []
        previews = 0
        for chat, (start, entries) in index.chats.items():
            for e in entries:
                expected = slots[e["slot"]]
                assert (
                    expected["id"],
                    expected["chatKey"],
                    expected["sourceHash"],
                ) == (e["id"], chat, e["sourceHash"])
            raw = original[[e["slot"] for e in entries]].astype(np.float64)
            raw /= np.linalg.norm(raw, axis=1)[:, None]
            assert np.allclose(raw, index.matrix[start : start + len(raw)], atol=1e-6)
            n += len(raw)
            for i in np.linspace(0, len(entries) - 1, min(len(entries), 10), dtype=int):
                query = raw[i]
                exact = np.einsum("ij,j->i", raw, query)
                before = perf_counter()
                matches = index.nearest(chat, query, 3, index.info["encoding"], -1)
                times.append((perf_counter() - before) * 1000)
                assert np.allclose(
                    [m[1] for m in matches], np.sort(exact)[::-1][:3], atol=1e-5
                )
            kind, sid = chat.split(":", 1)
            q = next(
                (
                    e["text"].strip()[:18]
                    for e in entries
                    if len(e["text"].strip()) >= 10
                ),
                "",
            )
            if q:
                result = recall(
                    db,
                    source.name,
                    "audit",
                    {
                        "scope": {"kind": kind, "id": sid},
                        "query": q,
                        "preview": True,
                        "debug": True,
                    },
                    index,
                )
                assert result["receiptId"] is None
                assert all(
                    ref["chatKey"] == chat
                    for item in result["items"]
                    for ref in item["sourceRefs"]
                )
                previews += int(bool(result["debug"]["vectorCandidates"]))
        print(
            json.dumps(
                {
                    "space": source.name,
                    "checked": n,
                    "scopes": len(index.chats),
                    "top3_tests": len(times),
                    "p95_ms": round(float(np.percentile(times, 95)), 3),
                    "previews_with_vector_hits": previews,
                }
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    check(args.source, args.database)
