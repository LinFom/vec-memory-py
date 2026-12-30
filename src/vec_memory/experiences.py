"""Role-specific lessons. Only a single fully matched verified lesson can surface automatically."""

from .messages import string
from .state import ProtocolError, check

STREAM = "experiences"


def validate(ok):
    check(ok, "INVALID_EXPERIENCE")


def change(p, ctx, eid, previous, evidence):
    if p.get("id") is not None and (
        not previous or any(previous[k] != v for k, v in ctx.items())
    ):
        raise ProtocolError("NOT_FOUND", "Experience not found", 404)
    if previous and (
        type(p.get("expectedRevision")) is not int
        or p["expectedRevision"] != previous["revision"]
    ):
        raise ProtocolError("STALE_REVISION", "Reload experience", 409)
    status = p.get("status")
    validate(status in ("taught", "tested", "verified", "corrected", "withdrawn"))
    revision = previous["revision"] + 1 if previous else 1
    if status == "withdrawn":
        validate(previous)
        return {**previous, "revision": revision, "status": status, "portable": False}
    raw = p.get("cues")
    validate(isinstance(raw, list) and 2 <= len(raw) <= 5)
    cues = list(dict.fromkeys(string(c, 36).lower() for c in raw))
    validate(
        len(cues) >= 2
        and all(
            len(c.encode("utf-16-le")) >= 4
            and not any(c != other and c in other for other in cues)
            for c in cues
        )
    )
    raw = p.get("evidenceRefs")
    validate(isinstance(raw, list) and 1 <= len(raw) <= 12)
    refs = []
    trials = set()
    samples = set()
    for r in raw:
        validate(isinstance(r, dict))
        mid = string(r.get("id"))
        ref = {"type": r.get("type"), "id": mid}
        if ref["type"] == "message":
            validate(evidence(ctx["chatKey"], mid))
        else:
            validate(ref["type"] == "trial")
            ref["sampleId"] = string(r.get("sampleId"))
            trials.add(mid)
            samples.add(ref["sampleId"])
        refs.append(ref)
    outcome = string(p["outcome"], 240) if p.get("outcome") else ""
    required = {"tested": 1, "verified": 2}.get(status, 0)
    validate(not required or (outcome and min(len(trials), len(samples)) >= required))
    return {
        **ctx,
        "id": eid,
        "status": status,
        "summary": string(p.get("summary"), 500),
        "conditions": string(p.get("conditions"), 240),
        "outcome": outcome,
        "revision": revision,
        "cues": cues,
        "evidenceRefs": refs,
        "portable": status == "verified" and p.get("portable") is True,
    }


def query(p, ctx, rows, evidence):
    q = str(p.get("query") or "")[:1000].lower()
    auto = p.get("purpose") == "automatic"
    offset = p.get("offset", 0)
    validate(type(offset) is int and 0 <= offset < 2**53)
    items = []
    for row in rows:
        same = row["chatKey"] == ctx["chatKey"]
        if (
            row["roleId"] != ctx["roleId"]
            or (not same and not row["portable"])
            or (p.get("id") and row["id"] != p["id"])
        ):
            continue
        if auto:
            if row["status"] != "verified" or not all(c in q for c in row["cues"]):
                continue
        elif (
            not p.get("id")
            and not p.get("includeWithdrawn")
            and row["status"] == "withdrawn"
        ) or (
            q
            and not any(
                q in s.lower()
                for s in (row["summary"], row["conditions"], *row["cues"])
            )
        ):
            continue
        if any(
            r["type"] == "message" and not evidence(row["chatKey"], r["id"])
            for r in row["evidenceRefs"]
        ):
            continue
        if not auto and offset:
            offset -= 1
            continue
        items.append(
            {k: row[k] for k in ("id", "revision", "summary", "conditions", "status")}
            if auto or not same
            else row
        )
        if len(items) > (1 if auto else 20):
            break
    if auto:
        return {"items": items if len(items) == 1 else []}
    return {
        "items": items[:20],
        "nextOffset": p.get("offset", 0) + 20 if len(items) > 20 else None,
    }
