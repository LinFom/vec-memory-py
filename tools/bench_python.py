"""Isolated Uvicorn child. Port 0 and stdin shutdown are controlled by the benchmark."""

import os
import socket
import sys
import threading
from pathlib import Path

import uvicorn

from vec_memory.api import create_app

file, space = sys.argv[1:]
app = create_app(Path(file), space, os.environ["VEC_TOKEN"], background=False)
server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))


def stop():
    sys.stdin.readline()
    server.should_exit = True


with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    print("PORT", sock.getsockname()[1], flush=True)
    threading.Thread(target=stop, daemon=True).start()
    server.run(sockets=[sock])
