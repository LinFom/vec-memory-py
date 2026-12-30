"""Scene visibility follows explicit scope bindings. Names never bind identities."""

import json
from unicodedata import normalize

from .archive import trace
from .logical import append
from .messages import scope, string
from .state import ProtocolError, check
from .storage import digest

READ = ("state", "query", "scenes", "preview")


def key(s):
    s = scope(s)
    return s["kind"] + ":" + s["id"]


def bound(scene, chat):
    return any(key(s) == chat for s in scene["bindings"])


def source(scene):
    if scene.get("nameSource") in ("adapter", "manual", "generated"):
        return scene["nameSource"]
    return "generated" if scene["name"] == scene["sceneId"] else "legacy"


def visible(entry, chat):
    result = {
        k: v
        for k, v in entry.items()
        if k not in ("history", "legacyRecord", "sourceScope")
    }
    result["evidence"] = [r for r in entry["evidence"] if r["chatKey"] == chat]
    result["sourceVisibility"] = "restricted"
    if entry["sourceScope"] == chat:
        result.update(sourceScope=chat, sourceVisibility="visible")
    return result


def query(state, p):
    chat = key(p.get("scope"))
    scenes = state["scenes"]
    ids = {k for k, s in scenes.items() if bound(s, chat)}
    items = [
        e
        for e in state["entries"].values()
        if e["status"] != "retracted"
        and (e["status"] != "candidate" or p.get("includeCandidates") is True)
        and (e["sceneId"] in ids or e.get("shareable"))
        and (not p.get("sceneId") or e["sceneId"] == p["sceneId"])
    ]
    if p["action"] == "query":
        return {"entries": [visible(e, chat) for e in items]}
    ids.update(e["sceneId"] for e in items)
    return {
        "scenes": [
            {
                "sceneId": k,
                "name": s["name"],
                "nameSource": source(s),
                "type": s["type"],
            }
            for k, s in scenes.items()
            if k in ids
        ]
    }


def ensure(scenes, p):
    s = scope(p.get("scope"))
    sid = key(s)
    old = scenes.get(sid)
    name = string(p["name"]) if p.get("name") is not None else None
    cursor = string(p["previousName"]) if p.get("previousName") is not None else None
    manual = bool(old and source(old) in ("legacy", "manual"))
    stale = bool(
        old
        and name
        and name != old["name"]
        and not manual
        and (source(old) == "adapter" or cursor is not None)
        and cursor != old["name"]
    )
    changed = not old or bool(name and not manual and not stale and name != old["name"])
    if changed:
        scenes[sid] = {
            **(old or {"sceneId": sid, "type": "channel", "bindings": [s]}),
            "name": name or sid,
            "rev": old["rev"] + 1 if old else 1,
            "nameSource": "adapter" if name else "generated",
        }
    current = scenes[sid]
    return dict(
        nameSyncSupported=True,
        sceneId=sid,
        status="ensured",
        name=current["name"],
        nameSource=source(current),
        manualPreserved=manual,
        updated=changed,
        **({"staleName": True} if stale else {}),
    )


def preview(entries, root, person=False):
    if root not in entries and not person:
        raise ProtocolError("NOT_FOUND", "Unknown entry", 404)
    affected = {root: None}
    while True:
        n = len(affected)
        for k, e in entries.items():
            if any(i in affected for i in e["derivedFrom"]):
                affected[k] = None
        if n == len(affected):
            break
    if person:
        affected.pop(root, None)
    refs = {r["id"] for r in entries.get(root, {}).get("evidence", [])}
    suspected = [
        k
        for k, e in entries.items()
        if k not in affected and any(r["id"] in refs for r in e["evidence"])
    ]
    return {
        "entryId": root,
        "proven": list(affected),
        "suspected": suspected,
        "previewToken": digest([[k, entries[k]["rev"]] for k in affected]),
    }


def retire(state, plan, reason, skip=None):
    rejected = state.setdefault("rejectedSignatures", [])
    for k in plan["proven"]:
        e = state["entries"][k]
        if e["signature"] not in rejected:
            rejected.append(e["signature"])
        if k != skip:
            e["history"].append({a: b for a, b in e.items() if a != "history"})
            e.update(status="retracted", rev=e["rev"] + 1, reason=reason)


def revise(entries, p):
    plan = preview(entries, string(p.get("entryId")))
    if plan["previewToken"] != p.get("previewToken"):
        raise ProtocolError("STALE_REVISION", "Preview changed", 409)
    return plan


def entry(db, state, p, admin):
    entries = state["entries"]
    chat = key(p.get("scope"))
    support = p["action"] == "support"
    old = entries.get(string(p["entryId"])) if p.get("entryId") else None
    if (support or p.get("entryId")) and (not old or old["status"] == "retracted"):
        raise ProtocolError("NOT_FOUND", "Active entry required", 404)
    sid = old["sceneId"] if support else string(p.get("sceneId"))
    scene = state["scenes"].get(sid)
    if not scene or (old and old["sceneId"] != sid):
        raise ProtocolError("NOT_FOUND", "Unknown scene", 404)
    same = bound(scene, chat)
    if not admin and (
        not same or (not support and (old or p.get("confirm") or p.get("shareable")))
    ):
        raise ProtocolError("FORBIDDEN", "Administrator required", 403)
    ids = p.get("evidenceIds", [])
    check(
        isinstance(ids, list) and (ids or (admin and not support)), "EVIDENCE_REQUIRED"
    )
    refs = []
    for mid in dict.fromkeys(string(i) for i in ids):
        m = trace(db, "messages", mid)
        check(
            m
            and m[0]["role"] == "user"
            and key(m[0]["scope"]) == chat
            and (not support or (same and old["text"] in m[0]["text"])),
            "INVALID_EVIDENCE",
        )
        refs.append({"type": "message", "id": mid, "chatKey": chat})
    if not support:
        kind = string(p.get("kind", "impression"), 80)
        text = string(p.get("text"), 4000)
        signature = digest([sid, kind, normalize("NFKC", text).strip()])
        if not old and signature in state.get("rejectedSignatures", []):
            return {
                "blocked": True,
                "reason": "Previously corrected or retracted impression",
            }
    duplicate = (
        old
        if support
        else next(
            (e for e in entries.values() if not old and e["signature"] == signature),
            None,
        )
    )
    if duplicate:
        merged = {(r["chatKey"], r["id"]): r for r in duplicate["evidence"] + refs}
        promote = support and duplicate["status"] == "candidate"
        changed = len(merged) != len(duplicate["evidence"]) or promote
        if changed:
            duplicate.update(evidence=list(merged.values()), rev=duplicate["rev"] + 1)
        if promote:
            duplicate["status"] = "observed"
        if not admin and not support:
            return {"duplicate": True, "entryId": duplicate["id"]}
        return {
            "entry": duplicate if admin else visible(duplicate, chat),
            "duplicate": not support or not changed,
        }
    from .people import dependency

    deps = p.get("derivedFrom", [])
    check(
        isinstance(deps, list)
        and all(
            isinstance(i, str)
            and (
                (i.startswith("person:") and dependency(db, i, chat))
                or (
                    i in entries
                    and entries[i]["status"] != "retracted"
                    and (admin or bound(state["scenes"][entries[i]["sceneId"]], chat))
                )
            )
            for i in deps
        ),
        "INVALID_DEPENDENCY",
    )
    history = []
    if old:
        if p.get("expectedRev") != old["rev"]:
            raise ProtocolError("STALE_REVISION", "Reload entry", 409)
        plan = revise(entries, p)
        check(not set(deps).intersection(plan["proven"]), "INVALID_DEPENDENCY")
        retire(state, plan, "Source entry corrected", old["id"])
        history = old["history"] + [{k: v for k, v in old.items() if k != "history"}]
    eid = old["id"] if old else "scene-" + digest([sid, p["operationId"]])
    e = {
        "id": eid,
        "sceneId": sid,
        "kind": kind,
        "text": text,
        "signature": signature,
        "rev": old["rev"] + 1 if old else 1,
        "status": "confirmed"
        if admin and p.get("confirm") is True
        else "observed"
        if same and refs
        else "candidate",
        "shareable": admin and p.get("shareable") is True,
        "sourceScope": chat,
        "evidence": refs,
        "authority": "manual" if admin else "source",
        "derivedFrom": deps,
        "legacy": admin and p.get("legacy") is True,
        "history": history,
    }
    if e["legacy"]:
        e["legacyRecord"] = p.get("legacyRecord", {})
    entries[eid] = e
    return {"entry": e}


def load_state(db):
    row = db.execute(
        "SELECT raw FROM journals WHERE stream='workspace' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    return (
        json.loads(row[0])["data"]["state"]
        if row
        else {"version": 1, "scenes": {}, "entries": {}, "links": {}}
    )


def workspace(db, body, admin):
    p = {k: v for k, v in body.items() if k != "admin"}
    action = p.get("action")
    if not admin and action in ("scene", "state", "preview", "retract", "link"):
        raise ProtocolError("FORBIDDEN", "Administrator required", 403)
    with db:
        db.execute("BEGIN" if action in READ else "BEGIN IMMEDIATE")
        state = load_state(db)
        scenes = state["scenes"]
        if action == "state":
            return dict(
                **state,
                accounts=[
                    json.loads(r[0]) for r in db.execute("SELECT data FROM entities")
                ],
            )
        if action in ("query", "scenes"):
            return query(state, p)
        if action == "preview":
            return preview(state["entries"], string(p.get("entryId")))
        if action == "ensureScene":
            result = ensure(scenes, p)
            if not result["updated"]:
                return result
            op = "ensure:" + digest(
                [result["sceneId"], scenes[result["sceneId"]]["rev"]]
            )
            fp = digest(p)
        else:
            op = string(p.get("operationId"))
            fp = digest([admin, p])
            replay = db.execute(
                "SELECT fingerprint,raw FROM journals WHERE stream='workspace' AND operation=?",
                (op,),
            ).fetchone()
            if replay:
                if replay[0] != fp:
                    raise ProtocolError("OPERATION_CONFLICT", "Operation changed", 409)
                return {**json.loads(replay[1])["result"], "replayed": True}
            if action == "link":
                a, b = string(p.get("a")), string(p.get("b"))
                check(a != b and p.get("confirmed") is True, "CONFIRMATION_REQUIRED")
                for account in (a, b):
                    check(
                        (":" in account or account.isdecimal())
                        and db.execute(
                            "SELECT 1 FROM entities WHERE id=?", (account,)
                        ).fetchone(),
                        "UNKNOWN_ENTITY",
                    )
                lid = digest(sorted([a, b]))
                previous = state["links"].get(lid)
                if previous and p.get("expectedRev") != previous["rev"]:
                    raise ProtocolError("STALE_REVISION", "Reload account link", 409)
                from datetime import UTC, datetime

                link = {
                    "id": lid,
                    "a": a,
                    "b": b,
                    "active": p.get("active") is not False,
                    "rev": previous["rev"] + 1 if previous else 1,
                    "confirmedAt": datetime.now(UTC).isoformat(),
                }
                state["links"][lid] = link
                result = {"link": link}
            elif action == "scene":
                sid = string(p.get("sceneId"))
                check(sid not in ("__proto__", "constructor", "prototype", "toString"))
                old = scenes.get(sid, {})
                if old and p.get("expectedRev") != old["rev"]:
                    raise ProtocolError("STALE_REVISION", "Reload scene", 409)
                bindings = p.get("bindings", old.get("bindings"))
                check(isinstance(bindings, list) and 1 <= len(bindings) <= 50)
                scenes[sid] = {
                    "sceneId": sid,
                    "name": string(p.get("name")),
                    "type": string(p.get("type", "channel"), 80),
                    "bindings": [scope(b) for b in bindings],
                    "rev": old.get("rev", 0) + 1,
                    "nameSource": "manual",
                }
                result = {"scene": scenes[sid]}
            elif action == "retract":
                plan = revise(state["entries"], p)
                retire(state, plan, string(p.get("reason"), 1000))
                result = {"affected": plan["proven"], "suspected": plan["suspected"]}
            elif action in ("entry", "support"):
                result = entry(db, state, p, admin)
            else:
                raise ProtocolError("INVALID_OPERATION", "Unsupported workspace action")
        append(db, "workspace", op, fp, {"state": state}, {"ok": True, **result})
        return result
