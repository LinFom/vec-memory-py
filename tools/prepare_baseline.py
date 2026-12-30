"""Prepare matched independent benchmark roots from local full VMB2 space archives."""

import json
import os
import sys
from pathlib import Path

from vec_memory.backup import HEADER, restore
from vec_memory.convert import convert


def prepare(folder, backups):
    password = os.environ.get("VEC_BACKUP_PASSWORD")
    for file in sorted(backups.glob("*.vmb"), key=lambda f: f.stat().st_size):
        with file.open("rb") as f:
            magic, _flags, _, _, n = HEADER.unpack(f.read(HEADER.size))
            if magic != b"VMB2" or n > 1048576:
                continue
            h = json.loads(f.read(n))
        space = h.get("spaceId")
        if space not in ("qq-main", "qq-secondary") or h.get("mode") != "full":
            continue
        root = folder / space
        old = root / "node" / "spaces" / space
        new = root / "python"
        old.parent.mkdir(parents=True, exist_ok=True)
        info = restore(file, old, space, password)
        # Never use restored model credentials or production endpoints for a benchmark.
        (old / "settings.json").write_text("{}", encoding="utf8")
        print(space, "isolated node copy ready", flush=True)
        converted = convert(file, space, new, password, info["checksum"])
        print(space, "prepared", converted["messages"], "messages", flush=True)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
