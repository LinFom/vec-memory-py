"""Stop Uvicorn gracefully on launcher EOF, including unexpected launcher exit."""

import sys
import threading
from pathlib import Path

import uvicorn

from vec_memory import registry, settings
from vec_memory.service import create_service


def main(root, host, port, *origins):
    if host not in ("127.0.0.1", "::1") or not 0 < port < 65536:
        raise ValueError("Expected a loopback endpoint")
    marker = settings.read(registry.require_local(root / "service.json"))
    app = create_service(
        root, models=marker.get("managedModels") is True, embed_origins=origins
    )
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False))

    def stop():
        sys.stdin.buffer.read()
        server.should_exit = True

    threading.Thread(target=stop, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), *sys.argv[4:])
