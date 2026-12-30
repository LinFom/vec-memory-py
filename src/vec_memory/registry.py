"""Offline initialization and migration of strictly independent service roots."""

import hashlib
import ntpath
import re
import secrets

from . import settings
from .convert import build_space
from .portable import staging
from .protocol import SCHEMA
from .state import ProtocolError, check
from .storage import connect

FORMAT = "vec-memory-python/1"


def identifier(value):
    check(
        isinstance(value, str)
        and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", value)
        and not ntpath.isreserved(value),
        "INVALID_ID",
    )
    return value


def hashed(token):
    return hashlib.sha256(token.encode()).hexdigest()


def validate(access):
    check(
        access.get("version") == 1
        and isinstance(access.get("projects"), dict)
        and isinstance(access.get("spaces"), dict)
    )
    keys = [access.get("adminHash")]
    for pid, project in access["projects"].items():
        identifier(pid)
        keys.append(project.get("tokenHash"))
    check(
        all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in keys)
        and len(set(keys)) == len(keys),
        "INVALID_CREDENTIALS",
    )
    owners = set()
    paths = set()
    for sid, binding in access["spaces"].items():
        identifier(sid)
        owner = binding.get("owner")
        check(owner in access["projects"], "INVALID_OWNER")
        check(
            binding.get("readers", []) == [] and owner not in owners, "SHARING_DISABLED"
        )
        check(sid.lower() not in paths, "DUPLICATE_SPACE")
        owners.add(owner)
        paths.add(sid.lower())
    return access


def require_local(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("Unexpected linked service path")
    return path


def locate(root, sid):
    return require_local(require_local(root / "spaces") / identifier(sid))


def load(root):
    marker = settings.read(require_local(root / "service.json"))
    check(marker.get("format") == FORMAT, "WRONG_SERVICE_ROOT")
    return validate(settings.read(require_local(root / "access.json")))


def prepare(root, access):
    validate(access)
    (root / "spaces").mkdir()
    (root / "backups").mkdir()
    settings.save(root / "service.json", {"format": FORMAT})
    settings.save(root / "access.json", access)


def initialize(destination, token):
    if not token:
        raise ValueError("VEC_ADMIN_TOKEN required")
    with staging(destination) as root:
        prepare(
            root,
            {"version": 1, "adminHash": hashed(token), "projects": {}, "spaces": {}},
        )


def migrate_service(source, destination):
    source = source.resolve(strict=True)
    if (
        destination.resolve().is_relative_to(source)
        or (source / ".service.lock").exists()
    ):
        raise ValueError("Use an offline source and separate destination")
    access = validate(settings.read(require_local(source / "access.json")))
    report = {}
    with staging(destination) as root:
        prepare(root, access)
        for sid in access["spaces"]:
            old = locate(source, sid)
            folder = locate(root, sid)
            result = build_space(old, folder)
            config = settings.read(require_local(old / "settings.json"))
            settings.save(folder / "settings.json", config)
            report[sid] = {
                "messages": result["messages"],
                "vectors": result.get("vectors", {}).get("count", 0),
            }
        if access != settings.read(source / "access.json"):
            raise ValueError("Source access changed")
    return report


def add_project(root, access, pid):
    identifier(pid)
    if pid in access["projects"]:
        raise ProtocolError("ALREADY_EXISTS", "Project exists", 409)
    token = secrets.token_urlsafe(32)
    updated = {
        **access,
        "projects": {**access["projects"], pid: {"tokenHash": hashed(token)}},
    }
    settings.save(root / "access.json", validate(updated))
    return updated, token


def prepare_space(root, access, sid, owner):
    identifier(sid)
    identifier(owner)
    if sid.casefold() in {s.casefold() for s in access["spaces"]}:
        raise ProtocolError("ALREADY_EXISTS", "Space exists", 409)
    updated = validate(
        {**access, "spaces": {**access["spaces"], sid: {"owner": owner, "readers": []}}}
    )
    folder = locate(root, sid)
    if folder.exists():
        raise ProtocolError("ALREADY_EXISTS", "Space directory exists", 409)
    with staging(folder) as temp, connect(temp / "memory.sqlite", sid, init=True) as db:
        db.executescript(SCHEMA)
    return updated
