"""Publish checked V1 generations, partitioned by space and conversation."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import numpy as np

from .archive import ROOT
from .legacy import checksum
from .storage import connect, digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS vector_catalog(
 chat TEXT PRIMARY KEY, start_row INTEGER, size INTEGER, entries TEXT);
CREATE TABLE IF NOT EXISTS vector_manifest(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), data TEXT);
"""


def unit(vec, dim):
    arr = np.asarray(vec, dtype="<f4")
    if arr.shape != (dim,) or not np.isfinite(arr).all():
        raise ValueError("invalid embedding")
    norm = float(np.linalg.norm(arr.astype(np.float64)))
    if norm < 1e-12:
        raise ValueError("empty embedding")
    return arr / norm


def matrix_path(file, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("invalid vector checksum")
    return file.with_name(file.name + "." + key + ".f32")


def catalog_checksum(db):
    h = hashlib.sha256()
    for row in db.execute(
        "SELECT chat,start_row,size,entries FROM vector_catalog ORDER BY start_row"
    ):
        h.update(json.dumps(row, separators=(",", ":")).encode())
    return h.hexdigest()


def read_generation(source):
    root = source / ROOT
    pointer = json.loads((root / "vector-active.json").read_bytes())
    generation = pointer["generation"]
    if not re.fullmatch("[0-9a-f]{32}", generation) or pointer["version"] != 1:
        raise ValueError("invalid generation")
    folder = root / "vector-generations" / generation
    index = json.loads((folder / "index.json").read_bytes())
    encoding = json.loads(pointer["encoding"])
    dim = index["dim"]
    if (
        index["encoding"] != pointer["encoding"]
        or encoding["model"] != index["model"]
        or encoding["dimensions"] not in (None, dim)
        or encoding["normalizer"] not in (2, 3)
        or encoding["documentFraming"] != 1
        or encoding["version"] != 1
        or not encoding["endpoint"]
        or "revision" not in encoding
        or type(dim) is not int
        or dim <= 0
    ):
        raise ValueError("incompatible generation encoding")
    path = folder / "vectors.bin"
    if path.stat().st_size != index["slots"] * dim * 4 or not index["slots"]:
        raise ValueError("invalid vector file size")
    matrix = np.memmap(path, mode="r", dtype="<f4", shape=(index["slots"], dim))
    slots = {}
    with (folder / "meta.jsonl").open("rb") as stream:
        for line in stream:
            row = json.loads(line)
            i = row["slot"]
            if (
                type(i) is not int
                or not 0 <= i < len(matrix)
                or row["state"] not in ("alive", "deleted")
            ):
                raise ValueError("invalid slot")
            slots[i] = row
    rows = [r for r in slots.values() if r["state"] == "alive"]
    if len(rows) != index["alive"] or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("vector metadata mismatch")
    return generation, encoding, rows, matrix


def publish(source: Path, target: Path):
    generation, encoding, rows, matrix = read_generation(source)
    dim = matrix.shape[1]
    with connect(target, source.name) as db, db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        chats = {
            f"{k}:{sid}"
            for k, sid in db.execute(
                "SELECT DISTINCT scope_kind,scope_id FROM messages"
            )
        }
        valid_events = {
            (k[6:], chat)
            for k, chat in db.execute(
                "SELECT id,chat FROM recalled_history WHERE layer='episodic'"
            )
        }
        grouped = {}
        for r in rows:
            if (
                r["model"] != encoding["model"]
                or r["dim"] != dim
                or r["embedDim"] != dim
                or r["pipeline"] != "normalized-v1"
                or r["kind"] not in ("hour", "event")
            ):
                raise ValueError("mixed vector encoding or unknown record kind")
            if r["chatKey"] not in chats or (
                r["kind"] == "event" and (r["id"], r["chatKey"]) not in valid_events
            ):
                continue
            grouped.setdefault(r["chatKey"], []).append(r)
        if not grouped:
            raise ValueError("no mapped vectors")
        db.execute("DELETE FROM vector_catalog")
        hasher = hashlib.sha256()
        pos = 0
        stage = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=target.parent, delete=False, suffix=".f32"
            ) as f:
                stage = Path(f.name)
                for chat, group in sorted(grouped.items()):
                    entries = []
                    for row in group:
                        raw = matrix[row["slot"]]
                        if not np.isclose(
                            np.linalg.norm(raw.astype(np.float64)),
                            row["norm"],
                            rtol=1e-4,
                        ):
                            raise ValueError("vector norm mismatch")
                        data = unit(raw, dim).tobytes()
                        f.write(data)
                        hasher.update(data)
                        entries.append(
                            {
                                k: row[k]
                                for k in (
                                    "kind",
                                    "id",
                                    "text",
                                    "sourceHash",
                                    "when",
                                    "slot",
                                )
                            }
                        )
                    db.execute(
                        "INSERT INTO vector_catalog VALUES(?,?,?,?)",
                        (chat, pos, len(entries), json.dumps(entries)),
                    )
                    pos += len(entries)
                f.flush()
                os.fsync(f.fileno())
            key = hasher.hexdigest()
            output = matrix_path(target, key)
            if not output.exists() or checksum(output) != key:
                os.replace(stage, output)
            report = {
                "space": source.name,
                "generation": generation,
                "encoding": digest(encoding),
                "model": encoding["model"],
                "normalizer": encoding["normalizer"],
                "dimensions": dim,
                "count": pos,
                "excluded": len(rows) - pos,
                "checksum": key,
                "catalog": catalog_checksum(db),
            }
            db.execute(
                "INSERT OR REPLACE INTO vector_manifest VALUES(1,?)",
                (json.dumps(report),),
            )
            return report
        finally:
            if stage:
                stage.unlink(missing_ok=True)


class VectorIndex:
    """Immutable loaded index. A service restart activates a newly published snapshot."""

    def __init__(self, file, space, db):
        self.chats = {}
        self.info = {}
        self.error = None
        row = db.execute("SELECT data FROM vector_manifest").fetchone()
        if not row:
            self.error = "not_imported"
            return
        try:
            info = json.loads(row[0])
            if catalog_checksum(db) != info["catalog"]:
                raise ValueError("damaged vector catalog")
            path = matrix_path(file, info["checksum"])
            if info["space"] != space or checksum(path) != info["checksum"]:
                raise ValueError("wrong space or damaged file")
            self.matrix = np.memmap(
                path, mode="r", dtype="<f4", shape=(info["count"], info["dimensions"])
            )
            pos = 0
            for chat, start, size, items in db.execute(
                "SELECT * FROM vector_catalog ORDER BY start_row"
            ):
                entries = json.loads(items)
                if start != pos or len(entries) != size:
                    raise ValueError("invalid offsets")
                self.chats[chat] = (start, entries)
                pos += size
            if pos != len(self.matrix):
                raise ValueError("incomplete vector catalog")
            self.info = info
        except (OSError, ValueError, KeyError, TypeError):
            self.chats.clear()
            self.error = "corrupt_index"

    def nearest(self, chat, query, limit, encoding, minimum=0.55):
        if self.error or self.info["encoding"] != encoding:
            raise ValueError("incompatible embedding")
        if chat not in self.chats:
            return []
        start, entries = self.chats[chat]
        vec = unit(query, self.info["dimensions"])
        scores = np.einsum("ij,j->i", self.matrix[start : start + len(entries)], vec)
        order = np.argsort(-scores, kind="stable")[:limit]
        return [(entries[i], float(scores[i])) for i in order if scores[i] >= minimum]
