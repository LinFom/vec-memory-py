"""VMB1/2 interoperability. Validate into a private staging directory before publication."""

import base64
import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import struct
import tempfile
import zlib
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .legacy import verify
from .storage import connect
from .vectors import VectorIndex, matrix_path

MB = 1 << 20
MAX_SIZE = 8 << 30
HEADER = struct.Struct("<4sB16s12sI")
U32 = struct.Struct("<I")
END = 0xFFFFFFFF


def require(ok, msg="Invalid backup"):
    if not ok:
        raise ValueError(msg)


def key(password, salt):
    require(bool(password), "Password required")
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)


def exact(f, n):
    data = f.read(n)
    require(len(data) == n, "Truncated backup")
    return data


def u32(f):
    return U32.unpack(exact(f, 4))[0]


def check_name(name, files, dirs):
    parts = name.split("/")
    require(not PureWindowsPath(name).drive and len(parts) < 128 and len(name) <= 4096)
    for part in parts:
        require(
            part
            and part not in (".", "..")
            and not part.endswith((" ", "."))
            and not re.search(r'[<>:"\\|?*\x00-\x1f]', part)
            and not re.match(
                r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", part, re.IGNORECASE
            )
            and not getattr(os.path, "isreserved", lambda p: False)(part),
            "Unsafe archive path",
        )
    low = name.casefold()
    require(low not in files and low not in dirs, "Duplicate backup entry")
    for i in range(1, len(parts)):
        parent = "/".join(parts[:i]).casefold()
        require(parent not in files, "Conflicting backup entry")
        dirs.add(parent)
    files.add(low)


class Receiver:
    def __init__(self, root):
        self.root = root
        self.files = set()
        self.dirs = set()
        self.records = []
        self.total = 0

    def accept(self, name, chunks):
        check_name(name, self.files, self.dirs)
        require(len(self.files) <= 200000)
        h = hashlib.sha256()
        size = 0
        out = None
        if self.root:
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = dest.open("xb")
        try:
            for data in chunks:
                size += len(data)
                self.total += len(data)
                require(self.total <= MAX_SIZE, "Backup exceeds unpacked size limit")
                h.update(data)
                if out:
                    out.write(data)
        finally:
            if out:
                out.close()
        self.records.append({"name": name, "size": size, "sha256": h.hexdigest()})


def chunks(stream):
    while n := u32(stream):
        require(n <= 64 * MB, "Invalid chunk length")
        while n:
            data = exact(stream, min(n, MB))
            n -= len(data)
            yield data


def validate_header(h, version):
    require(h["format"] == "vec-memory-backup" and h["version"] == version)
    require(h.get("mode", "full") in ("full", "evidence"))
    require(
        (h["kind"] == "service" and h.get("spaceId") is None)
        or (
            h["kind"] == "space"
            and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", h["spaceId"])
        )
    )


def v2(f, password, sink):
    fixed = exact(f, HEADER.size)
    magic, flags, salt, iv, n = HEADER.unpack(fixed)
    require(magic == b"VMB2" and flags in (0, 1) and n <= MB)
    header = exact(f, n)
    h = json.loads(header)
    validate_header(h, 2)
    require(
        h["compression"] == "gzip"
        and h["encryption"] == ("aes-256-gcm" if flags else None)
    )
    require(flags or h["kind"] == "space")
    digest = hashlib.sha256(fixed + header)
    # Authenticate the compressed bytes before interpreting any decrypted filenames.
    with tempfile.TemporaryFile() as compressed:
        remaining = os.fstat(f.fileno()).st_size - f.tell() - (16 if flags else 0)
        require(0 < remaining <= MAX_SIZE + 128 * MB)
        decrypt = (
            Cipher(algorithms.AES(key(password, salt)), modes.GCM(iv)).decryptor()
            if flags
            else None
        )
        while remaining:
            data = exact(f, min(remaining, MB))
            remaining -= len(data)
            digest.update(data)
            compressed.write(decrypt.update(data) if decrypt else data)
        if decrypt:
            compressed.write(decrypt.finalize_with_tag(exact(f, 16)))
        compressed.seek(0)
        with gzip.GzipFile(fileobj=compressed, mode="rb") as stream:
            while (marker := u32(stream)) != END:
                require(0 < marker <= 16384)
                sink.accept(exact(stream, marker).decode(), chunks(stream))
            size = u32(stream)
            require(size <= 64 * MB)
            trailer = json.loads(exact(stream, size))
            require(not stream.read(1), "Unexpected trailing payload")
            require(
                trailer["files"] == sink.records
                and len(sink.records) == h["fileCount"],
                "File checksum or size mismatch",
            )
    return h, digest.hexdigest(), bool(flags)


def v1(f, password, sink):
    require(os.fstat(f.fileno()).st_size <= 1024 * MB)
    raw = f.read()
    env = json.loads(raw)
    require(
        env["version"] == 1
        and env["format"] == "vec-memory-envelope"
        and type(env["encrypted"]) is bool
    )

    def decode(s):
        return base64.b64decode(s, validate=True)

    data = decode(env["data"])
    if env["encrypted"]:
        salt, iv, tag = [decode(env[k]) for k in ("salt", "iv", "tag")]
        require(len(salt) == 16 and len(iv) == 12 and len(tag) == 16)
        data = AESGCM(key(password, salt)).decrypt(iv, data + tag, None)
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        payload = stream.read(1024 * MB + 1)
        require(len(payload) <= 1024 * MB)
    h = json.loads(payload)
    validate_header(h, 1)
    require(env["encrypted"] or h["kind"] == "space")
    for item in h.pop("files"):
        data = decode(item.pop("data"))
        sink.accept(item["name"], [data])
        if item["name"].endswith(".json"):
            json.loads(data)
        if item["name"].endswith(".jsonl"):
            require(not data or data.endswith(b"\n"), "Incomplete journal")
            prev = ""
            seq = 0
            for line in data.splitlines():
                if not line:
                    continue
                row = json.loads(line)
                if (
                    isinstance(row, dict)
                    and row.get("version") == 1
                    and "fingerprint" in row
                    and "hash" in row
                ):
                    seq += 1
                    prev = verify(row, seq, prev)
        require(
            sink.records[-1] == item and sink.total <= 512 * MB,
            "File checksum or size mismatch",
        )
    return h, hashlib.sha256(raw).hexdigest(), env["encrypted"]


def read_archive(file, password=None, root=None):
    sink = Receiver(root)
    try:
        with file.open("rb") as f:
            reader = v2 if f.peek(4)[:4] == b"VMB2" else v1
            h, checksum, encrypted = reader(f, password, sink)
        require(h["kind"] != "service" or "access.json" in sink.files)
        return {
            "version": h["version"],
            "space": h.get("spaceId"),
            "kind": h["kind"],
            "mode": h.get("mode", "full"),
            "encrypted": encrypted,
            "checksum": checksum,
            "entries": len(sink.files),
            "bytes": sink.total,
            "database": "memory.sqlite" in sink.files,
            "messages": "input/messages.jsonl" in sink.files,
            "excluded": h.get("excluded", []),
        }
    except (
        InvalidTag,
        KeyError,
        TypeError,
        EOFError,
        gzip.BadGzipFile,
        zlib.error,
    ) as e:
        raise ValueError("Invalid backup or incorrect password") from e


def validate_db(file, space):
    with connect(file, space, readonly=True) as db:
        require(
            db.execute("PRAGMA quick_check").fetchall() == [("ok",)],
            "SQLite integrity check failed",
        )
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='vector_manifest'"
        ).fetchone():
            index = VectorIndex(file, space, db)
            require(index.error in (None, "not_imported"), "Invalid vector snapshot")
            return index.info


def restore(file, destination, space, password=None, expected=None):
    require(not destination.exists(), "Destination already exists")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        root = Path(temp) / "payload"
        root.mkdir()
        info = read_archive(file, password, root)
        require(info["space"] == space, "Space mismatch")
        require(not expected or info["checksum"] == expected, "Backup changed")
        if info["database"]:
            require((root / "python-manifest.json").is_file())
            meta = json.loads((root / "python-manifest.json").read_bytes())
            require(
                meta
                == {
                    "schema": 1,
                    "space": space,
                    "mode": info["mode"],
                    "excluded": info["excluded"],
                },
                "Invalid database manifest",
            )
            validate_db(root / "memory.sqlite", space)
            if info["mode"] == "evidence":
                with connect(root / "memory.sqlite", space, readonly=True) as db:
                    require(
                        not db.execute("SELECT 1 FROM messages LIMIT 1").fetchone(),
                        "Unexpected raw messages",
                    )
        require(not destination.exists(), "Destination already exists")
        root.rename(destination)
        return info


def write_v2(
    source,
    files,
    destination,
    space,
    password,
    mode="full",
    excluded=None,
    progress=None,
):
    require(not destination.exists(), "Backup already exists")
    require(not password or len(password) >= 8, "Use at least eight characters")
    salt, iv = os.urandom(16), os.urandom(12)
    header = json.dumps(
        {
            "format": "vec-memory-backup",
            "version": 2,
            "kind": "space",
            "spaceId": space,
            "createdAt": datetime.now(UTC).isoformat(),
            "fileCount": len(files),
            "totalBytes": sum((source / f).stat().st_size for f in files),
            "compression": "gzip",
            "encryption": "aes-256-gcm" if password else None,
            "mode": mode,
            "excluded": excluded or [],
        }
    ).encode()
    cipher = (
        Cipher(algorithms.AES(key(password, salt)), modes.GCM(iv)).encryptor()
        if password
        else None
    )
    zipstream = zlib.compressobj(level=1, wbits=31)
    with destination.open("xb") as out:
        out.write(
            HEADER.pack(b"VMB2", int(bool(password)), salt, iv, len(header)) + header
        )

        def send(data):
            out.write(cipher.update(data) if cipher else data)

        def write(data):
            send(zipstream.compress(data))

        records = []
        total = sum((source / f).stat().st_size for f in files)
        done = 0
        for name in files:
            encoded = name.encode()
            write(U32.pack(len(encoded)) + encoded)
            digest = hashlib.sha256()
            size = 0
            with (source / name).open("rb") as stream:
                while chunk := stream.read(MB):
                    write(U32.pack(len(chunk)))
                    write(chunk)
                    size += len(chunk)
                    done += len(chunk)
                    if progress:
                        progress("read", done, total)
                    digest.update(chunk)
            write(U32.pack(0))
            records.append({"name": name, "size": size, "sha256": digest.hexdigest()})
        tail = json.dumps({"files": records}).encode()
        write(U32.pack(END) + U32.pack(len(tail)) + tail)
        send(zipstream.flush())
        if cipher:
            out.write(cipher.finalize())
            out.write(cipher.tag)
        out.flush()
        os.fsync(out.fileno())


def filter_snapshot(snap, mode, include_roles):
    excluded = []
    with closing(sqlite3.connect(snap)) as db:
        tables = {
            name
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        db.execute("PRAGMA secure_delete=ON")
        if mode == "evidence":
            excluded.extend(["input/messages.jsonl", "imported-source/"])
            for table in (
                "work",
                "work_children",
                "work_vectors",
                "processed_messages",
                "repairs",
                "graph_daily",
                "graph_counts",
                "graph_pending",
                "graph_snapshot",
            ):
                db.execute(f"DROP TABLE IF EXISTS {table}")
            if "message_images" in tables:
                db.execute("DELETE FROM message_images")
            db.execute("DROP TRIGGER IF EXISTS index_message")
            db.execute("DROP TABLE IF EXISTS message_fts")
            for sql in (
                "DELETE FROM messages",
                "DELETE FROM jobs",
                "DELETE FROM snapshots WHERE stream='messages'",
                "DELETE FROM journals WHERE stream='messages'",
            ):
                db.execute(sql)
            if "document_vectors" in tables:
                db.execute("DELETE FROM document_vectors")
            if "analysis_jobs" in tables:
                db.execute("DELETE FROM analysis_jobs")
            if "archive" in tables:
                db.execute("DELETE FROM archive WHERE kind='evidence'")
                db.execute("DELETE FROM archive_files WHERE kind='evidence'")
        if not include_roles:
            excluded.extend(["role-memory/", "working-state.json", "role-notes.jsonl"])
            for table in ("lessons", "documents"):
                if table in tables:
                    db.execute(f"DELETE FROM {table}")
            if "originals" in tables:
                db.execute(
                    "DELETE FROM originals WHERE path LIKE 'role-memory/%' OR path='working-state.json'"
                )
            if "frozen_prefix" in tables:
                db.execute("DELETE FROM frozen_prefix WHERE stream='role-notes'")
            for table in ("journals", "snapshots"):
                db.execute(f"DELETE FROM {table} WHERE stream='role-notes'")
        if excluded:
            db.commit()
            db.execute("VACUUM")
    return excluded


def backup(
    file,
    space,
    destination,
    password=None,
    *,
    mode="full",
    include_roles=True,
    progress=None,
):
    require(mode in ("evidence", "full"), "Unsupported backup mode")
    require(password is None or isinstance(password, str), "Invalid password type")
    require(not password or len(password) >= 8, "Use at least eight characters")
    require(not destination.exists(), "Backup already exists")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp)
        snap = root / "memory.sqlite"
        with (
            connect(file, space, readonly=True) as db,
            closing(sqlite3.connect(snap)) as target,
        ):
            db.backup(
                target,
                pages=2048,
                progress=(
                    lambda status, left, total: progress(
                        "snapshot", total - left, total
                    )
                )
                if progress
                else None,
            )
        excluded = (
            filter_snapshot(snap, mode, include_roles)
            if mode == "evidence" or not include_roles
            else []
        )
        with connect(snap, space, readonly=True) as db:
            vector = (
                db.execute("SELECT data FROM vector_manifest").fetchone()
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='vector_manifest'"
                ).fetchone()
                else None
            )
        files = ["python-manifest.json", snap.name]
        (root / files[0]).write_text(
            json.dumps(
                {"space": space, "schema": 1, "mode": mode, "excluded": excluded}
            ),
            encoding="utf8",
        )
        if vector:
            import shutil

            sha = json.loads(vector[0])["checksum"]
            matrix = matrix_path(snap, sha)
            shutil.copyfile(matrix_path(file, sha), matrix)
            files.append(matrix.name)
        validate_db(snap, space)
        partial = root / "snapshot.vmb"
        write_v2(root, files, partial, space, password, mode, excluded, progress)
        if progress:
            progress("verify", 0, 0)
        report = read_archive(partial, password)
        os.link(partial, destination)
        return report
