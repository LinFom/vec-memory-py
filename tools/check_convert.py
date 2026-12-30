"""Verify one or more full Node space archives using isolated temporary directories."""

import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from vec_memory.convert import convert


def run(pair):
    name, file = pair
    with TemporaryDirectory(dir="private") as tmp:
        r = convert(
            Path(file), name, Path(tmp) / "result", os.getenv("VEC_BACKUP_PASSWORD")
        )
        print(
            name,
            {
                "messages": r["messages"],
                "vectors": r.get("vectors", {}).get("count"),
                "visible": r.get("projection", {}).get("visible"),
                "streams": len(r["streams"]),
            },
            flush=True,
        )


if __name__ == "__main__":
    pairs = [s.split("=", 1) for s in sys.argv[1:]]
    with ProcessPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, pairs))
