"""Compare v1 coverage at imported consolidation cursors, never touching active roots."""

import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from vec_memory import coverage
from vec_memory.archive import audit
from vec_memory.protocol import SCHEMA
from vec_memory.storage import connect

NODE = """
import {createSpaceEngine} from './src/standalone/engine.mjs';
import fs from 'node:fs';
const {root,cases}=JSON.parse(fs.readFileSync(0,'utf8'));
const engine=createSpaceEngine({root,maintenance:true});
try {
 const rows=[];
 for(const c of cases) rows.push(await engine.call('coverage',c));
 process.stdout.write(JSON.stringify(rows));
} finally {await engine.close()}
"""
DAY = 86400000


def run(space):
    root = Path("private/bench-v1") / space
    with TemporaryDirectory(dir=root) as temp:
        old = Path(temp) / "node"
        shutil.copytree(root / "node/spaces" / space, old)
        assert json.loads((old / "settings.json").read_bytes()) == {}
        legacy = old / "legacy/data/memory-vec"
        file = Path(temp) / "memory.sqlite"
        with (
            connect(root / "python/memory.sqlite", space, readonly=True) as source,
            connect(file, space, init=True) as target,
        ):
            source.backup(target)
            target.executescript(SCHEMA)
            with target:
                coverage.import_state(target, legacy)
            assert audit(target)["archive/consolidation-state"] == 1
        cases = []
        for chat, row in json.loads((legacy / "consolidate/state.json").read_bytes())[
            "chats"
        ].items():
            kind, _, sid = chat.partition(":")
            if kind not in ("group", "private", "channel", "game") or not sid:
                continue
            for offset in (-DAY * 2, 0):
                at = row["lastTs"] + offset
                cases.append(
                    {"scope": {"kind": kind, "id": sid}, "from": at, "to": at + 2 * DAY}
                )
        raw = subprocess.run(
            ["node", "--input-type=module", "-e", NODE],
            cwd="../vec-memory",
            input=json.dumps({"root": str(old.resolve()), "cases": cases}).encode(),
            capture_output=True,
            check=True,
            timeout=180,
        )
        expected = json.loads(raw.stdout)
        assert expected
        with connect(file, space, readonly=True) as db:
            for i, (p, want) in enumerate(zip(cases, expected, strict=True)):
                got = {"ok": True, **coverage.inspect(db, p)}
                assert got == want, (
                    space,
                    i,
                    {k: (got[k], want.get(k)) for k in got if want.get(k) != got[k]},
                )
        print(
            space,
            len(cases),
            "windows",
            sum(r["messages"] for r in expected),
            "user messages",
            sum(r["eligible"] for r in expected),
            "eligible",
            flush=True,
        )


if __name__ == "__main__":
    for space in ("qq-main", "qq-secondary"):
        run(space)
