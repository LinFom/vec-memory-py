"""Offline import@1 validation and transactional ingestion of unverified records."""

import json
import re
from pathlib import Path

from .archive import trace
from .messages import normalize, scope
from .storage import digest, insert_message, js_json

RULES = json.loads(Path(__file__).with_name("import-contract.schema.json").read_bytes())
SCHEMA = """
CREATE TABLE IF NOT EXISTS historical_imports(
 id TEXT PRIMARY KEY, chat TEXT, actor TEXT, content TEXT, record BLOB, origin BLOB);
CREATE INDEX IF NOT EXISTS historical_scope ON historical_imports(chat,actor);
"""


def validate(doc):
    errors = []
    warnings = []

    def issue(code, path, warning=False, **extra):
        match = re.match(r"^(?:entries|messages)\[(\d+)\]", path)
        if match:
            extra["index"] = int(match[1])
        (warnings if warning else errors).append(
            {
                "code": code,
                "path": path,
                "message": code.replace("_", " ").lower(),
                **extra,
            }
        )

    def walk(value, rule, path):
        kind = rule["type"]
        expected = {
            "string": str,
            "array": list,
            "object": dict,
            "boolean": bool,
            "integer": int,
        }[kind]
        if type(value) is not expected and not (
            kind == "integer" and isinstance(value, float) and value.is_integer()
        ):
            issue("INVALID_FIELD", path)
            return
        if "const" in rule and value != rule["const"]:
            issue("INVALID_FIELD", path)
        if "enum" in rule and value not in rule["enum"]:
            issue("INVALID_FIELD", path)
        if kind == "string":
            n = len(value.encode("utf-16-le", "surrogatepass")) // 2
            if not rule.get("minLength", 0) <= n <= rule.get("maxLength", n) or (
                "pattern" in rule and not re.fullmatch(rule["pattern"], value)
            ):
                issue("INVALID_FIELD", path)
        elif kind == "integer" and value < rule.get("minimum", value):
            issue("INVALID_FIELD", path)
        elif kind == "array":
            if (
                not rule.get("minItems", 0)
                <= len(value)
                <= rule.get("maxItems", len(value))
            ):
                issue("INVALID_FIELD", path)
            for i, item in enumerate(value):
                walk(item, rule["items"], f"{path}[{i}]")
        elif kind == "object":
            prefix = path + "." if path else ""
            for k in rule["required"]:
                if k not in value:
                    issue("MISSING_FIELD", prefix + k)
            for k, sub in rule["properties"].items():
                if k in value:
                    walk(value[k], sub, prefix + k)
            for k in value:
                if k not in rule["properties"]:
                    vector = re.search(
                        r"embedding|vector|vec[-_]?dims?", k, re.IGNORECASE
                    )
                    issue(
                        "FORBIDDEN_VECTOR_FIELD" if vector else "FORBIDDEN_FIELD",
                        prefix + k,
                    )

    walk(doc, RULES, "")
    obj = doc if isinstance(doc, dict) else {}
    entries = obj.get("entries")
    entries = entries if isinstance(entries, list) else []
    messages = obj.get("messages")
    batch = isinstance(messages, list)
    messages = messages if batch else []
    if isinstance(doc, dict) and not batch:
        issue("NO_EVIDENCE_BATCH", "messages", True)
    roles = {}
    for m in messages:
        if isinstance(m, dict) and isinstance(m.get("messageId"), str):
            roles.setdefault(m["messageId"], m.get("role"))
    missing = []
    traced = unverified = 0
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            continue
        path = f"entries[{i}]"
        origin = e.get("origin")
        if isinstance(origin, dict):
            unverified += origin.get("verified") is False
            src = origin.get("source")
            traced += int(
                isinstance(src, dict)
                and isinstance(src.get("locator"), str)
                and bool(src["locator"])
            )
        refs = e.get("evidenceIds")
        if not isinstance(refs, list) or not refs:
            if batch:
                issue("NO_EVIDENCE_REF", path + ".evidenceIds", True)
        elif not batch:
            issue("EXTERNAL_EVIDENCE_REF", path + ".evidenceIds", True)
        else:
            for j, mid in enumerate(refs):
                if isinstance(mid, str) and roles.get(mid) != "user":
                    issue(
                        "UNRESOLVED_EVIDENCE"
                        if mid not in roles
                        else "INVALID_EVIDENCE_ROLE",
                        f"{path}.evidenceIds[{j}]",
                    )
        if not isinstance(e.get("actorId"), str) or not e["actorId"].strip():
            eid = e.get("id") if isinstance(e.get("id"), str) and e["id"] else path
            missing.append(eid)
            issue("UNATTRIBUTED_ENTRY", path, True, id=eid, usableAsEvidence=False)
            if (
                isinstance(e.get("subject"), dict)
                and e["subject"].get("kind") == "person"
            ):
                issue("UNATTRIBUTED_PERSON", path + ".actorId", id=eid)
    return {
        "ok": not errors,
        "contract": obj.get("contract"),
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "spaceId": obj.get("spaceId"),
            "entries": len(entries),
            "messages": len(messages),
            "unverified": unverified,
            "traced": traced,
            "unattributed": missing,
        },
    }


def ingest_document(db, doc):
    report = validate(doc)
    if not report["ok"]:
        raise ValueError("Invalid import document")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT space FROM identity").fetchall() != [(doc["spaceId"],)]:
            raise ValueError("Wrong import space")
        for sql in SCHEMA.split(";"):
            if sql.strip():
                db.execute(sql)
        written = inserted = 0
        for raw in doc.get("messages", []):
            m = normalize(raw)
            if any(
                raw[k] != m[k]
                for k in ("messageId", "actorId", "scope", "conversationId")
            ):
                raise ValueError("Noncanonical message identity")
            old = db.execute(
                "SELECT fingerprint FROM messages WHERE id=?", (m["messageId"],)
            ).fetchone()
            fp = digest(m)
            if old and old[0] != fp:
                raise ValueError("Message conflict")
            if not old:
                insert_message(db, m, fp)
                inserted += 1
        for e in doc["entries"]:
            s = scope(e["scope"])
            actor = e.get("actorId", "").strip()
            if s != e["scope"] or (actor and actor != e["actorId"]):
                raise ValueError("Noncanonical entry identity")
            for mid in e.get("evidenceIds", []):
                row = trace(db, "messages", mid)
                if (
                    not row
                    or row[0]["scope"] != s
                    or row[0]["role"] != "user"
                    or (actor and row[0]["actorId"] != actor)
                ):
                    raise ValueError("Evidence mismatch")
            old = db.execute(
                "SELECT record FROM historical_imports WHERE id=?", (e["id"],)
            ).fetchone()
            record = js_json(e)
            if old:
                if old[0] != record:
                    raise ValueError("Entry conflict")
                continue
            db.execute(
                "INSERT INTO historical_imports VALUES(?,?,?,?,?,?)",
                (
                    e["id"],
                    s["kind"] + ":" + s["id"],
                    actor or None,
                    e["text"],
                    record,
                    js_json(doc["origin"]),
                ),
            )
            written += 1
    return {**report, "entriesWritten": written, "messagesWritten": inserted}


def lookup(db, chat, actors, query, limit):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='historical_imports'"
    ).fetchone():
        return
    rows = db.execute(
        """SELECT id,actor,content,record FROM historical_imports
        WHERE chat=? AND actor IS NOT NULL AND instr(content,?)>0
        AND (?=0 OR actor IN (SELECT value FROM json_each(?))) ORDER BY rowid DESC LIMIT ?""",
        (chat, query, len(actors), json.dumps(actors), limit),
    )
    for eid, actor, content, raw in rows:
        entry = json.loads(raw)
        refs = [
            {"type": "message", "id": mid, "chatKey": chat, "reporterId": actor}
            for mid in entry.get("evidenceIds", [])
        ]
        yield eid, content, refs
