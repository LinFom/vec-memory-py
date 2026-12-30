"""One database per space. Only completed snapshots are queryable."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import rfc8785

SCHEMA = """
CREATE TABLE IF NOT EXISTS journals(
 stream TEXT, seq INTEGER, operation TEXT, fingerprint TEXT, digest TEXT, raw BLOB,
 PRIMARY KEY(stream,seq), UNIQUE(stream,operation));
CREATE TABLE IF NOT EXISTS messages(
 id TEXT PRIMARY KEY, scope_kind TEXT, scope_id TEXT, conversation TEXT,
 actor TEXT, time INTEGER, body TEXT, seq INTEGER UNIQUE, fingerprint TEXT, payload BLOB);
CREATE INDEX IF NOT EXISTS history ON messages(scope_kind,scope_id,time DESC);
CREATE TABLE IF NOT EXISTS snapshots(stream TEXT PRIMARY KEY, checksum TEXT, complete INTEGER);
CREATE TABLE IF NOT EXISTS identity(space TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, state TEXT);
"""


def digest(value):
    # JSON.stringify preserves lone UTF-16 surrogates as escapes. Old truncated
    # QQ messages contain these. Keep original bytes in journals, sanitize only search.
    return hashlib.sha256(js_json(value)).hexdigest()


def js_json(value):
    if isinstance(value, dict):

        def order(k):
            if (
                k.isascii()
                and k.isdecimal()
                and len(k) <= 10
                and str(int(k)) == k
                and int(k) < 4294967295
            ):
                return (0, int(k))
            return (1, k.encode("utf-16-be", "surrogatepass"))

        return (
            b"{"
            + b",".join(
                js_json(k) + b":" + js_json(value[k]) for k in sorted(value, key=order)
            )
            + b"}"
        )
    if isinstance(value, list):
        return b"[" + b",".join(map(js_json, value)) + b"]"
    if isinstance(value, str):
        return json.encoder.encode_basestring(value).encode("utf8", "backslashreplace")
    if type(value) is int and abs(value) >= 2**53:
        value = float(value)
    return rfc8785.dumps(value)


@contextmanager
def connect(path: Path, space: str, *, init=False, readonly=False):
    mode = "ro" if readonly else ("rwc" if init else "rw")
    db = sqlite3.connect(
        path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=15
    )
    try:
        if init:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM identity").fetchone():
                    db.execute("INSERT INTO identity VALUES (?)", (space,))
        if db.execute("SELECT space FROM identity").fetchall() != [(space,)]:
            raise ValueError("wrong space")
        if (
            not init
            and db.execute("SELECT 1 FROM snapshots WHERE complete=0").fetchone()
        ):
            raise ValueError("incomplete migration")
        yield db
    finally:
        db.close()


def insert_message(db, m, fp, seq=None):
    db.execute(
        "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            m["messageId"],
            m["scope"]["kind"],
            m["scope"]["id"],
            m["conversationId"],
            m["actorId"],
            m["timestamp"],
            m["text"]
            .encode("utf-16-le", "surrogatepass")
            .decode("utf-16-le", "replace"),
            seq,
            fp,
            None if seq else js_json(m),
        ),
    )


def doctor(db):
    return {
        "messages": db.execute("SELECT count(*) FROM messages").fetchone()[0],
        "journals": dict(
            db.execute("SELECT stream,max(seq) FROM journals GROUP BY stream")
        ),
        "pending": db.execute(
            "SELECT count(*) FROM jobs WHERE state='pending'"
        ).fetchone()[0],
        "integrity": db.execute("PRAGMA quick_check").fetchone()[0],
    }
