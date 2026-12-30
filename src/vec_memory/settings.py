"""Per-world settings. Preserve legacy fields and keep provider credentials local."""

import json
import math
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .embedding import QueryEncoder
from .reflection import Provider
from .state import ProtocolError, check

FIELDS = {
    f["key"]: f
    for f in json.loads(Path(__file__).with_name("settings-fields.json").read_bytes())
}
for key, label in [
    ("localVL", "本机 Qwen3-VL 图文向量（优先于云端）"),
    ("indexMessages", "编码新增用户消息"),
    ("indexEvents", "编码整理事件"),
    ("indexRecent", "编码近期记忆"),
]:
    FIELDS[key] = {
        "key": key,
        "label": label,
        "group": "嵌入模型",
        "type": "boolean",
        "restart": True,
    }
ACTIVE = {
    "localVL",
    "embedBaseURL",
    "embedApiKey",
    "embedModel",
    "embedDimensions",
    "embedTimeoutMs",
    "queryInstruction",
    "llmBaseURL",
    "llmModel",
    "llmApiKey",
    "llmEndpointKind",
    "consolidateThinkingMode",
    "consolidateEnabled",
    "indexMessages",
    "indexEvents",
    "indexRecent",
    "sceneCultureEnabled",
    "reminderTimeZone",
    "injectEnabled",
    "rememberEnabled",
}


def save(file, data):
    with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(
                json.dumps(data, ensure_ascii=True, indent=2, allow_nan=False).encode()
            )
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, file)
    finally:
        temp.unlink(missing_ok=True)


def read(file):
    if not file.exists():
        return {}
    check(not file.is_symlink())
    data = json.loads(file.read_bytes())
    check(isinstance(data, dict))
    return data


def validate(key, v):
    if key not in FIELDS:
        raise ProtocolError("INVALID_SETTING", "Unsupported setting")
    if v is None:
        return None
    field = FIELDS[key]
    typ = field["type"]
    if typ == "boolean":
        check(type(v) is bool)
        return v
    if typ in ("integer", "number"):
        if v == "" and field.get("empty"):
            return v
        check(
            type(v) in (int, float)
            and field["min"] <= v <= field["max"]
            and math.isfinite(v)
            and (typ != "integer" or int(v) == v)
        )
        return int(v) if typ == "integer" else v
    check(
        isinstance(v, str)
        and len(v) <= (4096 if typ == "secret" else 2000)
        and not re.search(r"[\r\n\x00]", v)
    )
    v = v.strip()
    if typ == "select":
        check(v in [o[0] for o in field["options"]])
    if typ == "url" and v:
        try:
            url = urlsplit(v)
            check(
                url.scheme in ("http", "https")
                and url.hostname
                and url.username is None
                and url.password is None
                and not url.query
                and not url.fragment
                and (url.port is None or url.port > 0)
            )
            if key in ("embedBaseURL", "llmBaseURL"):
                check(
                    url.scheme == "https"
                    or url.hostname in ("127.0.0.1", "::1", "localhost")
                )
        except ValueError as e:
            raise ProtocolError("INVALID_ARGUMENT", "Invalid endpoint") from e
    if key == "reminderTimeZone":
        try:
            ZoneInfo(v)
        except (ValueError, ZoneInfoNotFoundError) as e:
            raise ProtocolError("INVALID_ARGUMENT", "Invalid IANA time zone") from e
    if key == "recentMemoryShares":
        check(v in ("", "[]"), "SHARING_DISABLED")
    return v


def update(file, patch):
    check(isinstance(patch, dict))
    data = read(file)
    changed = []
    for k, v in patch.items():
        value = validate(k, v)
        if value == "" and FIELDS[k]["type"] == "secret":
            continue
        if value is None:
            data.pop(k, None)
        else:
            data[k] = value
        changed.append(k)
    save(file, data)
    return {
        "changed": True,
        "keys": changed,
        "restartRequired": any(k in ACTIVE for k in changed),
        "storedOnly": [k for k in changed if k not in ACTIVE],
    }


def describe(file):
    values = {}
    secrets = {}
    for k, v in read(file).items():
        if (
            re.search("key|token|secret|password", k, re.IGNORECASE)
            or FIELDS.get(k, {}).get("type") == "secret"
        ):
            secrets[k] = bool(v)
        elif k in FIELDS:
            values[k] = v
    return {
        "fields": [
            {**f, "restart": True, "activeInPython": k in ACTIVE}
            for k, f in FIELDS.items()
        ],
        "values": values,
        "secrets": secrets,
    }


def options(file, models):
    s = read(file)
    result = {
        "reminder_timezone": s.get("reminderTimeZone") or "UTC",
        "scene_culture": s.get("sceneCultureEnabled") is True,
        "remember_enabled": s.get("rememberEnabled") is not False,
        "inject_enabled": s.get("injectEnabled") is not False,
    }
    if not models:
        return result
    if s.get("localVL") is True:
        from .local_vl import LocalEncoder

        result["encoder"] = LocalEncoder(s)
    elif s.get("embedBaseURL") and s.get("embedModel"):
        result["encoder"] = QueryEncoder(
            {
                "endpoint": s["embedBaseURL"],
                "model": s["embedModel"],
                "dimensions": int(s.get("embedDimensions") or 0),
                "apiKey": s.get("embedApiKey", ""),
                "instruction": s.get("queryInstruction"),
                "revision": s.get("embedRevision", ""),
                "timeout": max(
                    1, (float(s.get("embedTimeoutMs") or 0) or 30000) / 1000
                ),
                **{
                    k: s.get(k) for k in ("indexMessages", "indexEvents", "indexRecent")
                },
            }
        )
    if (
        s.get("llmEndpointKind") in ("local", "external")
        and s.get("llmBaseURL")
        and s.get("llmModel")
    ):
        if s["llmEndpointKind"] == "local":
            check(
                urlsplit(s["llmBaseURL"]).hostname in ("localhost", "127.0.0.1", "::1")
            )
        result["provider"] = Provider(
            {
                "endpoint": s["llmBaseURL"],
                "model": s["llmModel"],
                "apiKey": s.get("llmApiKey", ""),
                "thinkingMode": s.get("consolidateThinkingMode", "auto"),
                "automatic": s.get("consolidateEnabled") is True,
            }
        )
    return result
