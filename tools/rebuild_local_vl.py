"""Re-encode an offline Python snapshot without changing its source catalog."""

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import numpy as np

from vec_memory.legacy import checksum
from vec_memory.local_vl import LocalEncoder
from vec_memory.storage import connect, digest
from vec_memory.vectors import VectorIndex, catalog_checksum, matrix_path, unit


def rebuild(file, space, encoder, limit=None):
    with connect(file, space, readonly=True) as db:
        index = VectorIndex(file, space, db)
        if index.error:
            raise ValueError(index.error)
        old = index.info
        if old["encoding"] == encoder.encoding:
            return old
        texts = [
            entry["text"] for _, entries in index.chats.values() for entry in entries
        ]
    dimension = encoder.identity["dimensions"]
    cache = file.with_suffix(".local-vl-cache.sqlite")
    stage = None
    try:
        with (
            closing(sqlite3.connect(cache)) as memo,
            tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as output,
        ):
            stage = Path(output.name)
            memo.execute(
                "CREATE TABLE IF NOT EXISTS rows(id TEXT PRIMARY KEY, data BLOB, checksum TEXT)"
            )
            for n, text in enumerate(texts):
                if limit is not None and n >= limit:
                    return {"progress": n, "total": len(texts), "published": False}
                key = digest([encoder.encoding, text])
                row = memo.execute(
                    "SELECT data,checksum FROM rows WHERE id=?", (key,)
                ).fetchone()
                if not row or digest(row[0].hex()) != row[1]:
                    raw = unit(
                        encoder.encode(None, text, document=True), dimension
                    ).tobytes()
                    with memo:
                        memo.execute(
                            "INSERT OR REPLACE INTO rows VALUES(?,?,?)",
                            (key, raw, digest(raw.hex())),
                        )
                else:
                    raw = row[0]
                    if len(raw) != dimension * 4 or not np.isclose(
                        np.linalg.norm(np.frombuffer(raw, dtype="<f4")), 1
                    ):
                        raise ValueError("invalid cached row")
                output.write(raw)
                if (n + 1) % 100 == 0:
                    print(n + 1, len(texts), flush=True)
            output.flush()
            os.fsync(output.fileno())
        new = {
            **old,
            "model": encoder.identity["model"],
            "dimensions": dimension,
            "encoding": encoder.encoding,
            "generation": digest([old["generation"], encoder.encoding])[:32],
            "checksum": checksum(stage),
            "normalizer": "local-vl-v1",
        }
        with connect(file, space) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if (
                catalog_checksum(db) != old["catalog"]
                or json.loads(
                    db.execute("SELECT data FROM vector_manifest").fetchone()[0]
                )
                != old
            ):
                raise ValueError("catalog changed during rebuild")
            target = matrix_path(file, new["checksum"])
            if not target.exists() or checksum(target) != new["checksum"]:
                os.replace(stage, target)
            db.execute(
                "UPDATE vector_manifest SET data=? WHERE singleton=1",
                (json.dumps(new),),
            )
            if VectorIndex(file, space, db).error:
                raise ValueError("new index failed verification")
        cache.unlink(missing_ok=True)
        return new
    finally:
        if stage:
            stage.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    from vec_memory import registry
    from vec_memory.service import exclusive

    with exclusive(args.root):
        for sid in registry.load(args.root)["spaces"]:
            dbfile = registry.locate(args.root, sid) / "memory.sqlite"
            print(sid, rebuild(dbfile, sid, LocalEncoder({}), args.limit), flush=True)
