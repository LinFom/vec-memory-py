"""Rebuild current V1 facts from immutable versions, additions and field revisions."""

import hmac
import json
from collections import defaultdict

from . import people
from .archive import ROOT
from .storage import connect, digest

ALIASES = {
    alt: canonical
    for canonical, alts in {
        "职业": "工作 干的活 做什么的 行业 job",
        "年龄": "岁数 年纪 多大 几几年的",
        "爱好": "兴趣 喜好 喜欢做的事",
        "技能": "特长",
        "忌口": "不吃 过敏 讨厌吃 忌讳",
        "所在地": "城市 在哪 住哪 老家",
        "性取向": "性别取向 取向",
    }.items()
    for alt in alts.split()
}


def normalize(key):
    key = "".join(str(key or "").split()).replace("：", ":")
    return ALIASES.get(key, key)


def base_items(rec):
    c = rec["content"]
    if "items" in c:
        return [(normalize(i.get("k")), str(i.get("v") or "")) for i in c["items"]]
    if "text" in c:
        return [(None, c["text"])]
    if rec["fact_kind"] == "pattern":
        label = c.get("pattern_type", "")
        label = {
            "sincere": "表达真诚、说到做到",
            "joke": "爱开玩笑、玩梗",
            "ambiguous": "表达意图不太好猜",
        }.get(label, label)
        example = c.get("exemplar", "").strip()
        raw = example.encode("utf-16-le", "surrogatepass")
        if len(raw) > 96:
            example = raw[:94].decode("utf-16-le", "surrogatepass") + "…"
        if label:
            return [(None, label + ('（例："' + example + '"）' if example else ""))]
    return []


def project(versions, changes, merged, inspect=None):
    winners = {}

    def rank(r):
        return (int(r.get("evidence_n") or 0), int(r.get("rev") or 0))

    for rec in versions:
        key = rec["key"]
        if key not in merged and (key not in winners or rank(rec) > rank(winners[key])):
            winners[key] = rec
    additions = defaultdict(dict)
    edits = defaultdict(dict)
    for change in changes:
        key = change["key"]
        attr = change["itemKey"]
        if change["type"] == "addition":
            winners.setdefault(key, change["record"])
            additions[key][attr] = change
        elif change["type"] == "revision" and change["op"] in (
            "replace",
            "hide",
            "restore",
        ):
            edits[key][attr] = change
        else:
            raise ValueError("unsupported manual edit")
    for key, record in winners.items():
        fields = {}
        for attr, value in base_items(record):
            fields.setdefault(attr, value)
        for attr, add in additions[key].items():
            fields[attr] = add["value"]
        for attr in edits[key]:
            fields.setdefault(attr, None)
        for attr, value in fields.items():
            edit = edits[key].get(attr, {})
            source = additions[key].get(attr, {})
            if inspect:
                inspect(record, attr, value, source, edit)
            if edit.get("op") == "hide":
                continue
            if edit.get("op") == "replace":
                source = edit
                value = edit["value"]
            if value is not None:
                yield record, attr, value, source.get("operationId")


def scope_label(secret, chat):
    prefix = "group" if chat.startswith("group:") else "private"
    mac = hmac.digest(secret, ("scope\0" + chat).encode(), "sha256")
    return prefix + ":C" + str(int.from_bytes(mac[:4], "big") % 9999 + 1)


def capture_mapping(source, target):
    """Read the original key locally. Store only label mappings, never the key."""
    root = source / ROOT
    key = (root / "normalizer/secret.key").read_bytes().strip()
    if not key:
        raise ValueError("missing normalization secret")
    entities = json.loads((root / "normalizer/entities.json").read_bytes())["entities"]
    merged = root / "facts/merged.json"
    with connect(target, source.name, readonly=True) as db:
        chats = [
            f"{a}:{b}"
            for a, b in db.execute("SELECT DISTINCT scope_kind,scope_id FROM messages")
        ]
    return {
        "space": source.name,
        "chats": {chat: scope_label(key, chat) for chat in chats},
        "actors": {e["label"]: e["id"] for e in entities},
        "merged": json.loads(merged.read_bytes()) if merged.exists() else {},
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS actor_labels(label TEXT PRIMARY KEY,actor TEXT);
CREATE TABLE IF NOT EXISTS scope_mapping(chat TEXT PRIMARY KEY,label TEXT);
CREATE INDEX IF NOT EXISTS scope_label_index ON scope_mapping(label);
CREATE TABLE IF NOT EXISTS recalled_history(
 id TEXT PRIMARY KEY,chat TEXT,actor TEXT,layer TEXT,body TEXT,refs TEXT,stamp INTEGER);
CREATE INDEX IF NOT EXISTS recalled_chat ON recalled_history(chat,stamp DESC);
CREATE TABLE IF NOT EXISTS legacy_projection(fingerprint TEXT PRIMARY KEY,report TEXT);
"""


SCHEMA += people.SCHEMA


def rebuild(target, mapping):
    space = mapping["space"]
    labels = defaultdict(list)
    for chat, label in mapping["chats"].items():
        labels[label].append(chat)
    with connect(target, space) as db, db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")

        def rows(kind):
            for (raw,) in db.execute(
                "SELECT raw FROM archive WHERE kind=? ORDER BY line", (kind,)
            ):
                yield json.loads(raw)

        db.execute("DELETE FROM actor_labels")
        db.executemany(
            "INSERT INTO actor_labels VALUES(?,?)", mapping["actors"].items()
        )
        db.execute("DELETE FROM scope_mapping")
        db.executemany(
            "INSERT INTO scope_mapping VALUES(?,?)", mapping["chats"].items()
        )
        db.execute("DELETE FROM recalled_history")

        def write(local, chat, actor, layer, body, refs, stamp):
            clean = body.encode("utf-16-le", "surrogatepass").decode(
                "utf-16-le", "replace"
            )
            db.execute(
                "INSERT INTO recalled_history VALUES(?,?,?,?,?,?,?)",
                (local, chat, actor, layer, clean, json.dumps(refs), stamp),
            )

        checks = []
        edits = [r["data"] for r in rows("revisions")]
        db.execute("DELETE FROM person_fields")
        overrides = people.overrides(db)
        unresolved = 0

        def save_field(rec, attr, original, addition, edit):
            nonlocal unresolved
            choices = labels[rec["scope"]]
            actor = mapping["actors"].get(rec["speaker"])
            hidden = edit.get("op") == "hide"
            value = edit.get("value") if edit.get("op") == "replace" else original
            if len(choices) != 1 or not actor:
                unresolved += int(not hidden and value is not None)
                return
            chat = choices[0]
            key = rec["key"]
            pid = people.field_id(key, attr)
            refs = [
                {
                    "type": "slot",
                    "id": key,
                    "itemKey": attr,
                    "rev": rec["rev"],
                    "chatKey": chat,
                    "aboutActorId": actor,
                }
            ]
            for source in (addition, edit):
                if source.get("operationId"):
                    refs.append(
                        {"type": "manual", "id": source["operationId"], "chatKey": chat}
                    )
            base = {
                "id": pid,
                "key": key,
                "itemKey": attr,
                "accountId": actor,
                "scope": chat,
                "rev": rec["rev"],
                "kind": rec.get("fact_kind", "trait"),
                "sourceRefs": refs,
                "originalValue": original,
                "value": value,
                "hidden": hidden or value is None,
                "operationId": edit.get("operationId"),
                "manualRevision": edit.get("revision", 0),
                "humanCreated": bool(addition),
                "origin": "manual"
                if edit.get("op") in ("replace", "hide")
                else "human"
                if addition
                else "machine",
                "editable": "items" in rec["content"] or "text" in rec["content"],
                "sourceState": "current",
                "conflicts": [],
            }
            people.persist(db, base, overrides.get(pid))

        for rec, attr, value, _ in project(
            rows("slots"), edits, mapping["merged"], save_field
        ):
            checks.append(digest([rec["key"], attr, value]))
        events = 0
        for event in rows("events"):
            if (
                event.get("retiredAt")
                or event.get("supersededBy")
                or event["chatKey"] not in mapping["chats"]
            ):
                continue
            chat = event["chatKey"]
            body = " ".join(s for s in (event.get("title"), event.get("summary")) if s)
            if not body:
                continue
            refs = [
                {
                    "type": "event",
                    "id": event["id"],
                    "chatKey": chat,
                    "fromTs": event.get("fromTs"),
                    "toTs": event.get("toTs"),
                }
            ]
            write(
                "event:" + event["id"],
                chat,
                None,
                "episodic",
                body,
                refs,
                event.get("toTs") or 0,
            )
            events += 1
        report = {
            "visible": len(checks),
            "unresolved": unresolved,
            "events": events,
            "digest": digest(sorted(checks)),
        }
        db.execute("DELETE FROM legacy_projection")
        db.execute(
            "INSERT INTO legacy_projection VALUES(?,?)",
            (digest(mapping), json.dumps(report)),
        )
        return report
