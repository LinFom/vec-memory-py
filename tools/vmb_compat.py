"""Exercise Python and Node VMB readers with synthetic records and temporary passwords."""

import os
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from vec_memory.backup import backup, restore
from vec_memory.storage import connect


def main(module):
    with TemporaryDirectory() as d:
        root = Path(d)
        pw = secrets.token_hex(12)
        db = root / "data.sqlite"
        with connect(db, "test", init=True):
            pass
        native = backup(db, "test", root / "python.vmb", pw)
        subprocess.run(
            [
                "node",
                Path(__file__).with_suffix(".mjs"),
                module,
                root,
                native["checksum"],
            ],
            env={**os.environ, "VEC_BACKUP_PASSWORD": pw},
            check=True,
        )
        for version in (1, 2):
            for encrypted in (0, 1):
                name = f"{version}-{encrypted}"
                out = root / name
                info = restore(
                    root / (name + ".vmb"), out, "test", pw if encrypted else None
                )
                assert info["version"] == version and info["encrypted"] == bool(
                    encrypted
                )
                assert (out / "example.txt").read_text(encoding="utf8") == "合成测试"
        info = restore(root / "service.vmb", root / "service", None, pw)
        assert info["kind"] == "service" and (root / "service/access.json").is_file()
        print(
            "PASS: Node VMB1/2 plain and encrypted, service backup, Python VMB2 checked by Node"
        )


if __name__ == "__main__":
    main(sys.argv[1])
