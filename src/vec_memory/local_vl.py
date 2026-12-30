"""Single local Qwen worker per memory service. No TCP listener or remote fallback."""

import atexit
import base64
import json
import os
import queue
import subprocess
import threading
from pathlib import Path

from .state import timestamp
from .storage import digest

MODEL = "Qwen/Qwen3-VL-Embedding-2B"
REVISION = "9f2f7e710d6d81056aa5c0a4f04764fec6bb7bda"
ROOT = Path(__file__).resolve().parents[2] / "private"


def image_bytes(value):
    if not isinstance(value, str) or not 0 < len(value) <= 2_800_000:
        raise ValueError("invalid image size")
    raw = base64.b64decode(value, validate=True)
    if not (
        raw.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a"))
        or (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP")
    ):
        raise ValueError("unsupported image")
    return raw


class Worker:
    def __init__(self, idle=300):
        self.lock = threading.Lock()
        self.idle = idle
        self.timer = self.process = None

    def stop(self):
        with self.lock:
            self._close()

    def _close(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        proc, self.process = self.process, None
        if proc:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()

    def _expire(self):
        with self.lock:
            if threading.current_thread() is self.timer:
                self._close()

    def _start(self):
        root = Path(os.getenv("VEC_VL_HOME", ROOT))
        exe = (
            root
            / "vl-env"
            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        self.process = subprocess.Popen(
            [
                str(exe),
                "-I",
                "-u",
                str(Path(__file__).with_name("vl_worker.py")),
                str(root / "qwen3-vl-2b"),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={
                **os.environ,
                "HF_HUB_OFFLINE": "1",
                "TOKENIZERS_PARALLELISM": "false",
            },
        )

    def request(self, payload, timeout):
        if not self.lock.acquire(timeout=timeout):
            raise ValueError("local encoder busy")
        try:
            if self.timer:
                self.timer.cancel()
            if not self.process or self.process.poll() is not None:
                self._close()
                self._start()
            proc = self.process
            result = queue.Queue()

            def exchange():
                try:
                    proc.stdin.write(json.dumps(payload).encode() + b"\n")
                    proc.stdin.flush()
                    result.put(proc.stdout.readline())
                except (ValueError, OSError):
                    result.put(b"")

            threading.Thread(target=exchange, daemon=True).start()
            response = json.loads(result.get(timeout=timeout))
            self.timer = threading.Timer(self.idle, self._expire)
            self.timer.daemon = True
            self.timer.start()
        except (OSError, queue.Empty, ValueError) as exc:
            self._close()
            raise ValueError("local encoder unavailable") from exc
        finally:
            self.lock.release()
        if "error" in response:
            raise ValueError("local inference failed: " + response["error"])
        return response["vector"]


automatic_slot = threading.BoundedSemaphore(1)
worker = Worker()
atexit.register(worker.stop)


class LocalEncoder:
    local_vl = True

    def __init__(self, config):
        self.identity = {
            "model": MODEL,
            "revision": REVISION,
            "dimensions": 2048,
            "framing": "vl-chat-last-v1",
            "device": "cpu-int8-per-channel-v1",
        }
        self.encoding = digest(self.identity)
        self.index_kinds = [
            kind
            for kind, key in (("message", "indexMessages"), ("event", "indexEvents"))
            if config.get(key, True)
        ]
        self.index_recent = config.get("indexRecent", True)
        self.last_request = None
        self.timeout = 120

    def automatic_query(self, query, image):
        # Cold starts may finish after the host's recall deadline. Never retain a DB handle.
        if not automatic_slot.acquire(blocking=False):
            raise ValueError("local encoder busy")
        result = queue.Queue()

        def run():
            try:
                result.put(self.encode(None, query, image=image))
            except ValueError:
                result.put(None)
            finally:
                automatic_slot.release()

        threading.Thread(target=run, daemon=True).start()
        try:
            value = result.get(timeout=2.5)
        except queue.Empty as exc:
            raise ValueError("local encoder warming up") from exc
        if value is None:
            raise ValueError("local encoder unavailable")
        return value

    def encode(self, db, query, *, document=False, image=None):
        if image is not None:
            image_bytes(image)
        if (
            not isinstance(query, str)
            or len(query) > 12000
            or not (query.strip() or image)
        ):
            raise ValueError("invalid local input")
        try:
            vector = worker.request(
                {"text": query, "image": image, "document": document}, self.timeout
            )
        except ValueError as exc:
            self.last_request = {"at": timestamp(), "error": str(exc)}
            raise
        self.last_request = {"at": timestamp(), "error": None}
        return vector


def attach(db, encoder, body):
    import hashlib

    from .incremental import schedule
    from .messages import string
    from .state import check

    mid = string(body.get("messageId"))
    data = image_bytes(body.get("image"))
    sha = hashlib.sha256(data).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT scope_kind||':'||scope_id,actor,payload FROM messages WHERE id=?",
            (mid,),
        ).fetchone()
        check(
            row
            and row[0] == body.get("conversationId")
            and row[1] == body.get("actorId")
            and row[2]
            and json.loads(row[2])["role"] == "user"
        )
        old = db.execute("SELECT sha FROM message_images WHERE id=?", (mid,)).fetchone()
        if old:
            check(old[0] == sha, "IMAGE_CONFLICT")
            return {"duplicate": True}
        db.execute("INSERT INTO message_images VALUES(?,?,?)", (mid, sha, data))
        schedule(db, encoder, "message", mid, row[0], row[1])
        db.execute(
            "UPDATE document_vectors SET source=NULL,vector=NULL,error=NULL,attempts=0,retry_at=0 WHERE encoding=? AND kind='message' AND id=?",
            (encoder.encoding, mid),
        )
    return {"duplicate": False}
