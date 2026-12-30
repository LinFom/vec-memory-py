"""Verify the full graph before and after indexing an isolated copy."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from vec_memory.graph import project
from vec_memory.graph_index import build
from vec_memory.storage import connect


def check(name):
    with TemporaryDirectory(dir="private") as tmp:
        path = Path(tmp) / "copy.sqlite"
        with (
            connect(
                Path("private") / (name + ".sqlite"), name, readonly=True
            ) as source,
            connect(path, name, init=True) as out,
        ):
            source.backup(out)

        def read():
            t = perf_counter()
            with connect(path, name, readonly=True) as db:
                result = project(db, {"from": 0, "to": 9999999999999}, True, name)
            ids = {n["id"] for n in result["nodes"]}
            assert all(
                e["source"] in ids and e["target"] in ids for e in result["edges"]
            )
            return result, round(perf_counter() - t, 3)

        before, scan = read()
        with connect(path, name) as db:
            t = perf_counter()
            report = build(db)
            setup = round(perf_counter() - t, 3)
        after, indexed = read()
        assert before == after
        print(
            name,
            report,
            len(after["nodes"]),
            "nodes",
            len(after["edges"]),
            "edges",
            sum("record" in e for e in after["edges"]),
            "relations",
            scan,
            "scan",
            setup,
            "build",
            indexed,
            "indexed",
            flush=True,
        )


if __name__ == "__main__":
    for name in ("qq-main", "qq-secondary"):
        check(name)
