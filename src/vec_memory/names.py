"""Entity surface ownership and request-local contact candidates."""

import json
import re
import unicodedata
from collections import defaultdict

from .messages import string
from .state import ProtocolError, check

ACCOUNT = re.compile(r"[1-9][0-9]{4,14}")


def directory(db):
    return {
        key: json.loads(data)
        for key, data in db.execute("SELECT id,data FROM entities")
    }


def manage(db, body):
    action = body.get("action")
    check(action in ("list", "add", "remove", "rebind"))
    preview = body.get("dryRun") is True
    with db:
        db.execute("BEGIN" if preview or action == "list" else "BEGIN IMMEDIATE")
        people = directory(db)
        labels = dict(db.execute("SELECT actor,label FROM actor_labels"))
        owners = defaultdict(list)
        for key, row in people.items():
            for name in dict.fromkeys(row.get("surfaces", [])):
                owners[name].append(key)
        if action == "list":
            slots = dict(
                db.execute("""SELECT actor,count(distinct json_extract(data,'$.key'))
                FROM person_fields GROUP BY actor""")
            )
            entities = [
                {
                    "id": key,
                    "label": labels.get(key),
                    "kind": row.get("kind", "person"),
                    "displayName": row.get("displayName") or key,
                    "slots": slots.get(key, 0),
                    "surfaces": row.get("surfaces", []),
                }
                for key, row in people.items()
                if row.get("kind") != "self"
            ]
            disputes = [
                {"surface": name, "owners": ids, "n": len(ids)}
                for name, ids in owners.items()
                if len(ids) > 1
            ]
            return {
                "action": action,
                "entityId": None,
                "entities": sorted(
                    entities, key=lambda e: (-e["slots"], e["label"] or "")
                ),
                "disputes": sorted(disputes, key=lambda d: -d["n"]),
            }
        key = string(body.get("entityId"), 400)
        if key not in people:
            matches = [
                k
                for k, row in people.items()
                if key in row.get("aliases", [])
                or k == "qq:" + key
                or labels.get(k) == key
            ]
            if len(matches) != 1:
                raise ProtocolError(
                    "UNKNOWN_ENTITY", "Unknown or ambiguous entity", 404
                )
            key = matches[0]
        batch = body.get("surfaces", [body.get("surface")])
        check(isinstance(batch, list) and 1 <= len(batch) <= 50)
        names = dict.fromkeys(string(v) for v in batch)
        check(key not in names and key.removeprefix("qq:") not in names)
        changes = []
        touched = set()
        for name in names:
            before = owners[name]
            after = [] if action == "remove" else [key]
            if action == "add":
                after = list(dict.fromkeys([*before, key]))
            unique = after[0] if len(after) == 1 else None
            changes.append(
                {
                    "surface": name,
                    "before": before,
                    "after": after,
                    "resolve": {
                        "kind": "entity"
                        if unique
                        else "ambiguous"
                        if after
                        else "ephemeral",
                        "label": labels.get(unique),
                        "ownerId": unique,
                        "ownerName": people.get(unique, {}).get("displayName")
                        or unique,
                        "note": None if unique else "多人同名" if after else "无归属",
                    },
                }
            )
            if preview:
                continue
            for actor in set(before) ^ set(after):
                row = people[actor]
                values = row.setdefault("surfaces", [])
                if actor in after:
                    values.append(name)
                else:
                    row["surfaces"] = [v for v in values if v != name]
                touched.add(actor)
        for actor in touched:
            row = people[actor]
            if (
                row.get("displayName") in names
                and row["displayName"] not in row["surfaces"]
            ):
                row["displayName"] = (row["surfaces"] or [actor])[0]
            db.execute(
                "UPDATE entities SET data=? WHERE id=?", (json.dumps(row), actor)
            )
        target = people[key]
        return {
            "action": action,
            "dryRun": preview,
            "entityId": key,
            "label": labels.get(key),
            "displayName": target.get("displayName") or key,
            "surfaces": target.get("surfaces", []),
            "changes": changes,
        }


def contacts(db, turn, context):
    """Candidates only. The Agent checks current membership against its live roster."""
    source = unicodedata.normalize("NFKC", turn)
    terms = defaultdict(dict)

    def add(value, key):
        term = unicodedata.normalize("NFKC", value or "").strip()
        if term and term in source:
            terms[term][key.removeprefix("qq:")] = None

    for key, row in directory(db).items():
        if row.get("kind", "person") in ("person", "self"):
            for value in (
                key,
                row.get("displayName"),
                *row.get("surfaces", []),
                *row.get("aliases", []),
            ):
                add(value, key)
    scoped = context.get("scopedNames")
    if isinstance(scoped, list):
        for entry in scoped[:8]:
            if not isinstance(entry, dict) or not isinstance(entry.get("ids"), list):
                continue
            term = entry.get("term")
            if (
                isinstance(term, str)
                and re.fullmatch(r"[\w·-]{1,24}", term)
                and term in turn
            ):
                for account in entry["ids"][:8]:
                    if isinstance(account, str) and ACCOUNT.fullmatch(account):
                        add(term, account)
    occupied = set()
    result = []
    for term in sorted(terms, key=len, reverse=True):
        boundary = (
            r"[a-zA-Z0-9_]" if term.isascii() else r"\w" if len(term) == 1 else None
        )
        pattern = re.escape(term)
        if boundary:
            pattern = f"(?<!{boundary}){pattern}(?!{boundary})"
        found = False
        for match in re.finditer(pattern, source):
            span = range(*match.span())
            if occupied.isdisjoint(span):
                occupied.update(span)
                found = True
        ids = list(terms[term])
        if found and len(term) <= 40 and all(ACCOUNT.fullmatch(v) for v in ids):
            result.append({"term": term, "ids": ids if len(ids) <= 8 else []})
            if len(result) == 8:
                break
    return result
