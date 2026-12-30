"""Record local source versions and feature coverage, excluding all mutable user data."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path


def inventory(root, folders):
    commit = subprocess.check_output(
        ["git", "-C", root, "rev-parse", "HEAD"], text=True
    ).strip()
    files = {}
    for folder in folders:
        for file in sorted((root / folder).rglob("*")):
            if (
                file.is_file()
                and file.suffix in {".mjs", ".js", ".json", ".html"}
                and "node_modules" not in file.parts
            ):
                files[file.relative_to(root).as_posix()] = hashlib.sha256(
                    file.read_bytes()
                ).hexdigest()
    return {"head": commit, "files": files}


if __name__ == "__main__":
    old, agent = map(Path, sys.argv[1:])
    report = {
        "vec-memory": inventory(old, ["src", "interop", "openapi", "test"]),
        "agent": inventory(agent, ["plugins/memory-vec"]),
    }
    spec = json.loads((old / "openapi/standalone-v1.json").read_bytes())
    report["documented_routes"] = {
        path: list(methods) for path, methods in spec["paths"].items()
    }
    out = Path("private")
    out.mkdir(exist_ok=True)
    with (out / "baseline.json").open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2)
