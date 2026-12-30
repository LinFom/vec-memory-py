import json
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from vec_memory.archive import stage
from vec_memory.projection import project, rebuild
from vec_memory.storage import connect, digest


def verify(source):
    legacy = json.loads(
        subprocess.check_output(
            ["node", "tools/projection.mjs", "../vec-memory", source]
        )
    )
    mapping = json.loads((source / "mapping.json").read_bytes())
    with tempfile.TemporaryDirectory(dir=source.parent) as temp:
        file = Path(temp) / "projection.sqlite"
        with connect(file, source.name, init=True):
            pass
        stage(source, file)
        report = rebuild(file, mapping)
        assert (
            report["visible"] == legacy["visible"]
            and report["digest"] == legacy["digest"]
        )
        with connect(file, source.name, readonly=True) as db:

            def rows(kind):
                return [
                    json.loads(raw)
                    for (raw,) in db.execute(
                        "SELECT raw FROM archive WHERE kind=? ORDER BY line", (kind,)
                    )
                ]

            scopes = Counter(mapping["chats"].values())
            reasons = Counter()
            for slot, *_ in project(
                rows("slots"),
                [row["data"] for row in rows("revisions")],
                mapping["merged"],
            ):
                if not scopes[slot["scope"]]:
                    reasons["missingScope"] += 1
                elif scopes[slot["scope"]] > 1:
                    reasons["ambiguousScope"] += 1
                elif not mapping["actors"].get(slot["speaker"]):
                    reasons["missingActor"] += 1
            assert sum(reasons.values()) == report["unresolved"]
            print(source.name, "unresolved", dict(reasons))
            fields = [
                json.loads(r[0]) for r in db.execute("SELECT data FROM person_fields")
            ]
            visible = {f["id"][7:]: f for f in fields if not f["hidden"]}
            assert len(visible) == report["visible"] - report["unresolved"]
            count = 0
            for key, chat, actor, body in db.execute(
                "SELECT id,chat,actor,body FROM recalled_history WHERE layer='profile'"
            ):
                f = visible[key[5:]]
                assert f["scope"] == chat and f["accountId"] == actor
                assert digest([f["key"], f["itemKey"]]) == key[5:]
                assert body.endswith(
                    f["value"]
                    .encode("utf-16-le", "surrogatepass")
                    .decode("utf-16-le", "replace")
                )
                count += 1
            assert count == len(visible)
            print(
                source.name,
                report["visible"],
                "matched Node,",
                count,
                "scoped fields,",
                len(fields) - count,
                "hidden,",
                report["events"],
                "active events",
            )


if __name__ == "__main__":
    for name in ("qq-main", "qq-secondary"):
        verify(Path("private") / name)
