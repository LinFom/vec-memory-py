"""Two isolated real Agent plugins own a single temporary Python service."""

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from vec_memory import registry


def run(plugin, folder):
    root = folder / "service"
    registry.initialize(root, secrets.token_hex())
    access = registry.load(root)
    credentials = {}
    for sid in ["first", "second"]:
        access, credentials[sid] = registry.add_project(root, access, sid)
        access = registry.prepare_space(root, access, sid, sid)
        registry.settings.save(root / "access.json", access)
        (folder / sid).mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"

    def owner(sid):
        return subprocess.Popen(
            ["node", "tools/check_autostart.mjs", plugin, root, base, sid],
            env={
                **os.environ,
                "VEC_TOKEN": credentials[sid],
                "QQ_AGENT_DATA_DIR": str(folder / sid),
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    def stop(proc):
        if proc.poll() is None:
            try:
                proc.communicate(b"quit\n", timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def alive():
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex(("127.0.0.1", int(base.split(":")[-1]))) == 0

    procs = []
    try:
        for sid in credentials:
            p = owner(sid)
            procs.append(p)
            assert any(line.strip() == b"READY" for line in p.stdout), (
                "Plugin startup failed"
            )
            assert (root / ".agent-owners" / str(p.pid)).exists()
        stop(procs[0])
        time.sleep(2)
        with httpx.Client(
            base_url=base,
            trust_env=False,
            headers={"Authorization": "Bearer " + credentials["second"]},
        ) as c:
            assert c.get("/api/v1/spaces/second/readiness").json()["ready"]
            assert c.get("/api/v1/spaces/first/readiness").status_code == 403
    finally:
        for p in procs:
            stop(p)
        for _ in range(100):
            if not alive():
                break
            time.sleep(0.2)
        assert not alive()
        time.sleep(0.5)
    print(
        "PASS: installed plugins, autostart, shared lifetime, credential isolation, last-owner shutdown"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(sys.argv[1], Path(tmp))
