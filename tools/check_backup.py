"""Round trip an offline development space. No raw records are printed."""

import argparse
import json
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from vec_memory.archive import audit
from vec_memory.backup import backup, restore
from vec_memory.storage import connect
from vec_memory.vectors import VectorIndex


def report(file, space):
    with connect(file, space, readonly=True) as db:
        tables = [
            name
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        ]
        counts = {
            name: db.execute(
                'SELECT count(*) FROM "' + name.replace('"', '""') + '"'
            ).fetchone()[0]
            for name in tables
        }
        raw = audit(db)
        vector = VectorIndex(file, space, db)
        if vector.error:
            raise ValueError(vector.error)
        with connect(file, space) as check:
            check.execute(
                "INSERT INTO message_fts(message_fts,rank) VALUES('integrity-check',1)"
            )
            check.rollback()
        return counts, raw, vector.info


def main(file, space):
    start = perf_counter()
    with TemporaryDirectory(dir=file.parent) as temp:
        root = Path(temp)
        archive = root / "roundtrip.vmb"
        pw = secrets.token_hex()
        exported = backup(file, space, archive, pw)
        print(
            space,
            "backup",
            archive.stat().st_size,
            round(perf_counter() - start, 1),
            flush=True,
        )
        loaded = restore(archive, root / "restored", space, pw, exported["checksum"])
        assert exported == loaded
        print(space, "restored", round(perf_counter() - start, 1), flush=True)
        before = report(file, space)
        after = report(root / "restored" / "memory.sqlite", space)
        assert before == after
        print(
            json.dumps(
                {
                    "space": space,
                    "counts": after[0],
                    "streams": len(after[1]),
                    "vectors": after[2]["count"],
                    "seconds": round(perf_counter() - start, 1),
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("space")
    args = parser.parse_args()
    main(args.file, args.space)
