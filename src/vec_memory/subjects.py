"""Scoped subject transactions. Observations keep their original evidence after correction."""

import json
import re
import unicodedata
from uuid import uuid4

from .continuity import evidence
from .logical import append
from .messages import string
from .state import ProtocolError, check, timestamp
from .storage import digest
from .workspace import key

STREAM = "subject-transactions"
KINDS = ("concept", "work", "case", "meme", "project", "object")


def norm(value):
    return unicodedata.normalize("NFC", value).lower()


def mentions(text, label):
    if re.fullmatch(r"[A-Za-z0-9 _.-]+", label):
        return bool(
            re.search(
                r"(?<![A-Za-z0-9_])" + re.escape(label) + r"(?![A-Za-z0-9_])",
                text,
                re.IGNORECASE,
            )
        )
    return label in text


def load(db, chat):
    found = {}
    observations = {}
    labels = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='scope_mapping'").fetchone():
        labels = {
            r[0]
            for r in db.execute(
                """SELECT label FROM scope_mapping WHERE chat=? AND
            (SELECT count(*) FROM scope_mapping m WHERE m.label=scope_mapping.label)=1""",
                (chat,),
            )
        }
    for stream, raw in db.execute(
        "SELECT stream,raw FROM journals WHERE stream IN (?,?) ORDER BY stream,seq",
        ("legacy-subjects", STREAM),
    ):
        accepted = labels if stream == "legacy-subjects" else {chat}
        d = json.loads(raw)["data"]
        for s in d["subjects"]:
            if s["scopeBinding"] in accepted:
                found[s["id"]] = s
        for o in d["observations"]:
            if o["sourceScope"] in accepted:
                observations[o["id"]] = o
    return found, observations


def resolve(subjects, sid):
    seen = set()
    while sid in subjects:
        s = subjects[sid]
        if s["status"] == "active":
            return sid
        if sid in seen:
            raise ProtocolError("STORAGE_UNAVAILABLE", "Subject merge cycle", 503)
        seen.add(sid)
        sid = s["mergedInto"]
    raise ProtocolError("NOT_FOUND", "Unknown subject", 404)


def read(db, scope, sid=None, q=""):
    subjects, obs = load(db, key(scope))
    if sid is None:
        return {
            "subjects": [
                s
                for _, s in sorted(subjects.items())
                if any(norm(q) in norm(n) for n in [s["label"], *s["aliases"]])
            ]
        }
    resolved = resolve(subjects, sid)
    items = [
        o
        for o in obs.values()
        if o["subjectId"] in subjects and resolve(subjects, o["subjectId"]) == resolved
    ]
    groups = {}
    for o in items:
        if o["status"] == "active":
            groups.setdefault(o["aspect"], []).append(o["id"])
    return {
        "subject": subjects[sid],
        "resolvedSubjectId": resolved,
        "observations": items,
        "groups": [
            {"aspect": a, "relation": "unknown", "observationIds": ids}
            for a, ids in groups.items()
        ],
    }


def discover(db, p, chat, op):
    label = string(p.get("name") or p.get("label"))
    kind = p.get("kind", "concept")
    ids = p.get("evidenceIds")
    aliases = p.get("aliases", [])
    check(isinstance(ids, list) and 1 <= len(ids) <= 30, "EVIDENCE_REQUIRED")
    check(
        kind in KINDS and isinstance(aliases, list) and len(aliases) <= 30,
        "INVALID_DISCOVERY",
    )
    aliases = list(dict.fromkeys(string(a) for a in aliases))
    ids = list(dict.fromkeys(string(mid) for mid in ids))
    messages = [evidence(db, chat, mid) for mid in ids]
    check(all(messages), "INVALID_EVIDENCE")
    texts = [m["text"] for m in messages]
    check(any(mentions(t, label) for t in texts), "INVALID_DISCOVERY")
    quote = p.get("quote") or next(
        (t for t in texts if all(mentions(t, a) for a in [label, *aliases])), ""
    )
    sense = p.get("interpretation") or (
        "definition" if p.get("statement") else "mention"
    )
    claim = p.get("claimType", "fact")
    check(
        sense in ("mention", "definition", "usage")
        and claim in ("fact", "opinion", "pattern"),
        "INVALID_DISCOVERY",
    )
    mention = sense == "mention"
    if aliases or not mention:
        check(
            isinstance(quote, str)
            and any(quote in t for t in texts)
            and all(mentions(quote, a) for a in [label, *aliases]),
            "INVALID_DISCOVERY",
        )
    statement = (
        f"出现过“{label}”，含义待确认" if mention else string(p.get("statement"), 2000)
    )
    aspect = string(p.get("aspect") or ("待解释" if mention else "含义"), 100)
    times = [m["timestamp"] for m in messages]
    refs = [
        {
            "type": "message",
            "id": mid,
            "chatKey": chat,
            "fromTs": min(times),
            "toTs": max(times),
            "matchMethod": "discovery-evidence-id",
        }
        for mid in ids
    ]
    subjects, obs = load(db, chat)
    active = [s for s in subjects.values() if s["status"] == "active"]
    names = {norm(n) for n in [label, *aliases]}
    matches = [
        s for s in active if any(norm(n) in names for n in [s["label"], *s["aliases"]])
    ]
    ambiguous = len(matches) > 1 or bool(matches and matches[0]["kind"] != kind)
    identity = digest([chat, kind, norm(label)])
    subject = (
        next((s for s in active if s.get("discoveryKey") == identity), None)
        if ambiguous
        else next(iter(matches), None)
    )
    if not subject:
        subject = {
            "id": str(uuid4()),
            "label": label,
            "aliases": [],
            "scopeBinding": chat,
            "kind": kind,
            "status": "active",
            "mergedInto": None,
            "rev": 1,
            "knowledgeStatus": "candidate",
            "discovered": True,
        }
        if ambiguous:
            subject["discoveryKey"] = identity
    sid = subject["id"]
    others = {
        norm(n) for s in active if s["id"] != sid for n in [s["label"], *s["aliases"]]
    }
    safe = [a for a in aliases if norm(a) not in others]
    current = [
        o for o in obs.values() if o["subjectId"] == sid and o["status"] == "active"
    ]
    manual = next(
        (o for o in current if o["aspect"] == aspect and o["authority"] == "manual"),
        None,
    )
    status = "candidate" if mention or ambiguous or manual else "observed"
    for o in current:
        if (o["aspect"], o["statement"], o["claimType"], o["provenance"]) == (
            aspect,
            statement,
            claim,
            refs,
        ):
            return (
                [],
                [],
                {
                    "saved": True,
                    "discoveries": [
                        {"subjectId": sid, "observationId": o["id"], "duplicate": True}
                    ],
                },
            )
    changed = []
    if status == "observed":
        for o in current:
            if o.get("interpretation") == "mention" and o["authority"] != "manual":
                changed.append(
                    {
                        **o,
                        "status": "retracted",
                        "rev": o["rev"] + 1,
                        "resolutionReason": "definition-added",
                    }
                )
        subject["knowledgeStatus"] = "observed"
    subject.update(
        rev=subject["rev"] + 1, aliases=list(dict.fromkeys(subject["aliases"] + safe))
    )
    item = {
        "id": str(uuid4()),
        "subjectId": sid,
        "aspect": aspect,
        "statement": statement,
        "claimType": claim,
        "sourceScope": chat,
        "reporterLabel": None,
        "provenance": refs,
        "observedAt": max(times),
        "operationId": op,
        "status": "active",
        "rev": 1,
        "authority": "automatic",
        "knowledgeStatus": status,
        "interpretation": sense,
    }
    if ambiguous:
        item.update(
            reviewReason="ambiguous-name", possibleSubjectIds=[s["id"] for s in matches]
        )
    elif manual:
        item.update(reviewReason="manual-override", conflictsWith=manual["id"])
    changed.append(item)
    return (
        [subject],
        changed,
        {
            "saved": True,
            "discoveries": [
                {
                    "subjectId": sid,
                    "observationId": item["id"],
                    "knowledgeStatus": status,
                    "ambiguous": ambiguous,
                }
            ],
        },
    )


def revise(db, p, chat, op):
    subjects, obs = load(db, chat)
    sid = string(p.get("subjectId"))
    if resolve(subjects, sid) != sid:
        raise ProtocolError("SUBJECT_MERGED", "Use active subject", 409)
    subject = subjects[sid]
    old = obs.get(string(p.get("observationId")))
    if not old or resolve(subjects, old["subjectId"]) != sid:
        raise ProtocolError("NOT_FOUND", "Unknown observation", 404)
    if (
        old["status"] != "active"
        or type(p.get("expectedRev")) is not int
        or p["expectedRev"] != old["rev"]
        or p.get("expectedSubjectRev", subject["rev"]) != subject["rev"]
    ):
        raise ProtocolError("STALE_REVISION", "Reload current observation", 409)
    check(p.get("action") in ("correct", "retract"))
    reason = string(p.get("reason"), 1000)
    at = p.get("observedAt", timestamp())
    check(type(at) is int and 0 <= at < 2**53)
    prior = {
        **old,
        "status": "retracted",
        "rev": old["rev"] + 1,
        "retractionReason": reason,
    }
    item = None
    if p["action"] == "correct":
        item = {
            **old,
            "id": str(uuid4()),
            "statement": string(p.get("statement"), 2000),
            "rev": 1,
            "operationId": op,
            "observedAt": at,
            "authority": "manual",
            "knowledgeStatus": "observed",
            "supersedes": old["id"],
            "originalProvenance": old["provenance"],
            "provenance": [{"type": "manual", "id": op, "reason": reason}],
        }
    subject["rev"] += 1
    return (
        [subject],
        [prior] + ([item] if item else []),
        {
            "subject": subject,
            "retracted": prior,
            "observation": item,
            "operationId": op,
        },
    )


def write(db, body, sid=None):
    p = {**body, "subjectId": sid} if sid is not None else body
    op = ("subject-revision:" if sid is not None else "thing:") + digest(
        string(p.get("operationId") or (digest(p) if sid is None else None))
    )
    fp = digest(p)
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT fingerprint,raw FROM journals WHERE stream='memory-operations' AND operation=?",
            (op,),
        ).fetchone()
        if old:
            if old[0] != fp:
                raise ProtocolError("OPERATION_CONFLICT", "Operation changed", 409)
            return {**json.loads(old[1])["result"], "replayed": True}
        chat = key(p.get("scope"))
        changed, observations, result = (revise if sid is not None else discover)(
            db, p, chat, op
        )
        for s in changed:
            s["scopeBinding"] = chat
        for o in observations:
            o["sourceScope"] = chat
        record = {
            "type": "subject-transaction",
            "subjects": changed,
            "observations": observations,
        }
        result = {"ok": True, "replayed": False, **result}
        append(db, STREAM, op, fp, record, result)
        append(db, "memory-operations", op, fp, {"scope": chat}, result)
        if sid is not None:
            db.execute("DELETE FROM receipts")
        return result


def hits(db, chat, q, auto):
    subjects, obs = load(db, chat)
    selected = {
        resolve(subjects, s["id"])
        for s in subjects.values()
        if any(mentions(q, n) for n in [s["label"], *s["aliases"]])
    }
    rows = [
        o
        for o in obs.values()
        if o["status"] == "active"
        and o["subjectId"] in subjects
        and resolve(subjects, o["subjectId"]) in selected
    ]
    for o in sorted(
        rows, key=lambda o: (o["authority"] == "manual", o["observedAt"]), reverse=True
    ):
        candidate = o.get("knowledgeStatus") == "candidate"
        if auto and candidate:
            continue
        conflict = any(
            r["aspect"] == o["aspect"]
            and r["subjectId"] == o["subjectId"]
            and r["statement"] != o["statement"]
            for r in rows
        )
        label = (
            "待确认"
            if candidate
            else "人工修订"
            if o["authority"] == "manual"
            else "来源观察"
        )
        if o["claimType"] == "opinion":
            label += "·主观观点"
        content = (
            f"【{label}】"
            + ("【存在不同说法】" if conflict else "")
            + subjects[o["subjectId"]]["label"]
            + " · "
            + o["aspect"]
            + "："
            + o["statement"]
        )
        yield o, content, conflict
