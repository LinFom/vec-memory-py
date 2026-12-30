"""Single-space graph projection. An interaction is never proof of a relationship."""

import json
import re
from collections import Counter, defaultdict
from itertools import combinations

from . import graph_index, people, workspace
from .archive import trace
from .logical import append
from .messages import string
from .state import ProtocolError, check, timestamp
from .storage import digest

LABEL = {
    "group": "未命名群聊",
    "private": "未命名私聊",
    "game": "游戏场景",
    "channel": "未命名频道",
}
REL = "relationships"
PROOF = "graph-identities"


def ledger(db, stream):
    for (raw,) in db.execute(
        "SELECT raw FROM journals WHERE stream=? ORDER BY seq", (stream,)
    ):
        yield json.loads(raw)["data"]


def relations(db):
    return {d["record"]["id"]: d["record"] for d in ledger(db, REL)}


def visible(record, chat):
    return record["status"] != "retracted" and (
        chat is None
        or (
            record["evidence"] and all(e["chatKey"] == chat for e in record["evidence"])
        )
    )


def evidence(db, p, admin):
    ids = p.get("ids")
    check(isinstance(ids, list) and len(ids) <= 30)
    chat = None if admin else workspace.key(p.get("scope"))
    return {
        "messages": [
            m
            for mid in ids
            for m in trace(db, "messages", string(mid))
            if not chat or workspace.key(m["scope"]) == chat
        ]
    }


def require_admin(admin):
    if not admin:
        raise ProtocolError("FORBIDDEN", "Administrator required", 403)


def edit(db, p, admin, stream):
    require_admin(admin)
    op = string(p.get("operationId"))
    fp = digest(p)
    viewing = stream == REL and p.get("action") == "preview"
    with db:
        db.execute("BEGIN" if viewing else "BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT fingerprint,raw FROM journals WHERE stream=? AND operation=?",
            (stream, op),
        ).fetchone()
        if old:
            if old[0] != fp:
                raise ProtocolError("OPERATION_CONFLICT", "Operation changed", 409)
            return {**json.loads(old[1])["result"], "replayed": True}
        if stream == PROOF:
            node = string(p.get("nodeId"), 400)
            platform = string(p.get("platform"), 80).lower()
            stable = string(p.get("stableId"))
            check(
                node.startswith(("channel:", "actor:"))
                and re.fullmatch("[a-z][a-z0-9_-]*", platform)
            )
            data = {
                "nodeId": node,
                "identity": None
                if p.get("revoke")
                else json.dumps(
                    [platform, stable], ensure_ascii=False, separators=(",", ":")
                ),
            }
            result = {"ok": True}
        else:
            prev = relations(db).get(string(p["id"])) if p.get("id") else None
            if viewing:
                return {
                    "record": prev,
                    "previewToken": digest(prev),
                    "affected": [prev["id"]] if prev else [],
                }
            if prev and (
                type(p.get("expectedRev")) is not int
                or prev["rev"] != p["expectedRev"]
                or p.get("previewToken") != digest(prev)
            ):
                raise ProtocolError(
                    "STALE_REVISION", "Preview current relationship", 409
                )
            if p.get("id") and not prev:
                raise ProtocolError("NOT_FOUND", "Unknown relationship", 404)
            data = {"record": revision(db, p, op, prev or {})}
            result = {"ok": True, **data}
        append(db, stream, op, fp, data, result)
        return result


def revision(db, p, op, prev):
    action = p.get("action", "create")
    check(action in ("create", "correct", "confirm", "retract"), "INVALID_OPERATION")
    if action != "create":
        check(prev, "INVALID_OPERATION")
    r = {**prev}
    for field, n in (
        ("sourceActorId", 200),
        ("targetActorId", 200),
        ("predicate", 80),
        ("statement", 2000),
    ):
        r[field] = string(p.get(field) or prev.get(field), n)
    check(r["sourceActorId"] != r["targetActorId"], "UNKNOWN_ENTITY")
    for actor in (r["sourceActorId"], r["targetActorId"]):
        person = db.execute("SELECT data FROM entities WHERE id=?", (actor,)).fetchone()
        check(
            person and json.loads(person[0])["kind"] in ("person", "self"),
            "UNKNOWN_ENTITY",
        )
    r["kind"] = p.get("kind", prev.get("kind", "relationship"))
    check(r["kind"] in ("relationship", "attitude"))
    ids = p.get("evidenceIds", prev.get("evidenceIds", []))
    check(isinstance(ids, list) and len(ids) <= 100, "INVALID_EVIDENCE")
    refs = []
    for mid in ids:
        rows = trace(db, "messages", string(mid))
        check(rows and rows[0]["role"] == "user", "INVALID_EVIDENCE")
        m = rows[0]
        refs.append(
            {
                "id": m["messageId"],
                "chatKey": workspace.key(m["scope"]),
                "reporterId": m["actorId"],
                "timestamp": m["timestamp"],
            }
        )
    history = list(prev.get("history", []))
    if prev:
        history.append({k: v for k, v in prev.items() if k != "history"})
    r.update(
        id=prev.get("id", "relation:" + digest(op)),
        history=history,
        rev=prev.get("rev", 0) + 1,
        status="retracted"
        if action == "retract"
        else "candidate"
        if action != "confirm" and p.get("candidate")
        else "confirmed",
        authority="manual",
        updatedAt=timestamp(),
        reason=p.get("reason", ""),
        evidenceIds=ids,
        evidence=refs,
        evidenceRole="superseded-claim" if action == "correct" else "supporting-claim",
        blockedSignatures=prev.get("blockedSignatures", []),
        negated=p.get("negated", prev.get("negated")) is True,
    )
    return r


def memories(db, p, admin):
    require_admin(admin)
    chat = workspace.key(p["scope"]) if p.get("scope") else None
    actors = p.get("actorIds", [])
    check(isinstance(actors, list) and all(isinstance(a, str) for a in actors))
    edits = people.overrides(db)
    ids = actors or [
        r[0]
        for r in db.execute(
            "SELECT actor FROM person_fields UNION SELECT actor FROM claims"
        )
    ]
    items = []
    for base in people.fields(db, ids, chat):
        f = people.render(base, edits.get(base["id"]))
        if not f["hidden"]:
            items.append(
                {
                    "id": f["id"][7:],
                    "actorId": f["accountId"],
                    "kind": f["kind"],
                    "text": f["value"],
                    "sourceRefs": f["sourceRefs"],
                }
            )
    if not actors:
        state = workspace.load_state(db)
        for e in state["entries"].values():
            if e["status"] != "retracted" and (
                not chat or workspace.bound(state["scenes"][e["sceneId"]], chat)
            ):
                items.append(
                    {
                        "id": e["id"],
                        "kind": e["kind"],
                        "text": e["text"],
                        "chatKey": chat or e["sourceScope"],
                    }
                )
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='archive'").fetchone():
            for (raw,) in db.execute("SELECT raw FROM archive WHERE kind='events'"):
                row = json.loads(raw)
                if (
                    not row.get("retiredAt")
                    and not row.get("supersededBy")
                    and (not chat or row["chatKey"] == chat)
                ):
                    items.append(
                        {
                            "id": row["id"],
                            "kind": "event",
                            "text": row.get("summary", ""),
                            "chatKey": row["chatKey"],
                        }
                    )
    return {"memories": items}


def similar(owners, items):
    terms = defaultdict(set)
    for item in items:
        owner = owners.get(item.get("actorId"))
        if not owner:
            continue
        for token in re.findall(r"[a-z]{3,}|[一-鿿]{2,}", item["text"].lower()):
            if len(terms[owner]) >= 200:
                break
            if token.isascii():
                terms[owner].add(token)
            else:
                for i in range(len(token) - 1):
                    if len(terms[owner]) >= 200:
                        break
                    terms[owner].add(token[i : i + 2])
    postings = defaultdict(set)
    for actor, words in terms.items():
        for w in words:
            postings[w].add(actor)
    pairs = Counter(
        pair
        for ids in postings.values()
        if len(ids) <= 30
        for pair in combinations(sorted(ids), 2)
    )
    degree = Counter()
    for score, a, b, n in sorted(
        (
            (n / (len(terms[a]) + len(terms[b]) - n), a, b, n)
            for (a, b), n in pairs.items()
            if n >= 3
        ),
        reverse=True,
    ):
        if score >= 0.3 and max(degree[a], degree[b]) < 3:
            degree[a] += 1
            degree[b] += 1
            yield {
                "id": "similarity:" + json.dumps([a, b], separators=(",", ":")),
                "source": a,
                "target": b,
                "count": 1,
                "weight": score,
                "shared": n,
                "method": "keyword-jaccard",
                "type": "similarity",
            }


def project(db, p, admin, space):
    if p.get("sharedSpaceIds"):
        raise ProtocolError("FORBIDDEN", "Cross-space graph disabled", 403)
    db.execute("BEGIN")
    chat = None if admin else workspace.key(p.get("scope"))
    now = timestamp()
    start = p.get("from", now - 90 * 86400000)
    end = p.get("to", now)
    check(type(start) in (int, float) and type(end) in (int, float) and start <= end)
    state = workspace.load_state(db)
    entities = {k: json.loads(v) for k, v in db.execute("SELECT id,data FROM entities")}
    aliases = {alias: k for k, e in entities.items() for alias in e.get("aliases", [])}
    parent = {}

    def resolve(actor):
        actor = aliases.get(actor, actor)
        while actor in parent:
            actor = parent[actor]
        return actor

    for link in state["links"].values():
        if link["active"]:
            a, b = resolve(link["a"]), resolve(link["b"])
            if a != b:
                parent[b] = a
    nodes = {}
    edges = {}

    def person(actor):
        root = resolve(actor)
        e = entities.get(root, {})
        if e.get("kind", "person") not in ("person", "self"):
            return None
        k = "actor:" + root
        if k not in nodes:
            nodes[k] = {
                "id": k,
                "type": "person",
                "label": e.get("displayName") or actor,
                "accounts": [],
                "activity": 0,
            }
        if actor not in nodes[k]["accounts"]:
            nodes[k]["accounts"].append(actor)
        return k

    if admin:
        for actor in entities:
            person(actor)
    channels = defaultdict(set)
    labels = {}
    for scene in state["scenes"].values():
        for binding in scene["bindings"]:
            k = workspace.key(binding)
            if chat and chat != k:
                continue
            channels[k]
            rank = {"manual": 3, "legacy": 3, "adapter": 2, "generated": 0}[
                workspace.source(scene)
            ]
            if rank > labels.get(k, (0, None))[0]:
                labels[k] = (rank, scene["name"])

    def add(a, b, kind, room, n, at, last, refs):
        if not a or not b or a == b:
            return
        k = (a, b, kind, room)
        if k not in edges:
            edges[k] = {
                "id": digest(list(k)),
                "source": a,
                "target": b,
                "type": kind,
                "channel": room,
                "first": at,
                "last": at,
                "count": 0,
                "evidence": [],
            }
        edge = edges[k]
        edge["count"] += n
        edge["first"] = min(at, edge["first"])
        edge["last"] = max(last, edge["last"])
        edge["evidence"].extend(refs[: 8 - len(edge["evidence"])])
        nodes[a]["activity"] += n

    count, unresolved, groups = graph_index.read(db, chat)
    for room, actor, other, n, first, last, refs in groups:
        channels[room].add(actor)
        if last < start or first > end:
            continue
        a = person(actor)
        if other is None:
            add(a, "channel:" + room, "appearance", room, n, first, last, refs)
        else:
            add(a, person(other), "interaction", room, n, first, last, refs)
    for room, actors in channels.items():
        k = "channel:" + room
        kind, sid = room.split(":", 1)
        name = labels.get(room, (0, None))[1]
        group = entities.get(room, {})
        if (
            not name
            and group.get("kind") == "group"
            and group.get("displayName") not in (room, sid)
        ):
            name = group.get("displayName")
        if not name and kind == "private" and len(actors) == 1:
            name = entities.get(resolve(next(iter(actors))), {}).get("displayName")
        nodes[k] = {
            "id": k,
            "type": "channel",
            "label": name or LABEL[kind],
            "unnamed": not name,
            "scope": {"kind": kind, "id": sid},
            "scopeId": room,
            "rootKind": kind,
            "activity": 0,
        }
    rows = [r for r in relations(db).values() if visible(r, chat)]
    conflicts = defaultdict(list)

    def group_key(r):
        return (r["sourceActorId"], r["targetActorId"], r["kind"], r["predicate"])

    for r in rows:
        conflicts[group_key(r), bool(r.get("negated"))].append(r["id"])
    for r in rows:
        a, b = person(r["sourceActorId"]), person(r["targetActorId"])
        if not a or not b or a == b:
            continue
        data = {k: v for k, v in r.items() if admin or k not in ("history", "quote")}
        data["conflicts"] = conflicts[group_key(r), not r.get("negated")]
        edges[r["id"]] = {
            "id": r["id"],
            "source": a,
            "target": b,
            "type": r["kind"],
            "record": data,
            "count": 1,
            "evidence": r["evidenceIds"],
        }
    if admin and (p.get("includeMemories") or p.get("includeSimilarity")):
        items = memories(db, {}, True)["memories"]
        owners = {
            account: k for k, n in nodes.items() for account in n.get("accounts", [])
        }
        if p.get("includeSimilarity"):
            for e in similar(owners, items):
                edges[e["id"]] = e
        if p.get("includeMemories"):
            for item in items:
                owner = owners.get(item.get("actorId")) or "channel:" + item.get(
                    "chatKey", ""
                )
                if owner not in nodes:
                    continue
                k = "memory:" + item["id"]
                nodes[k] = {
                    "id": k,
                    "type": "memory",
                    "label": item["text"][:50],
                    "activity": 0,
                    "memory": item,
                }
                edges[k] = {
                    "id": "edge:" + k,
                    "source": owner,
                    "target": k,
                    "type": "memory",
                    "count": 1,
                }
    proofs = {r["nodeId"]: r["identity"] for r in ledger(db, PROOF)}
    output, links = union(space, nodes, edges, proofs)
    return {
        "nodes": output,
        "edges": links,
        "range": {"from": start, "to": end},
        "sources": [
            {
                "spaceId": space,
                "stats": {"indexedMessages": count, "unresolvedReplies": unresolved},
            }
        ],
    }


def union(space, nodes, edges, proofs):
    identities = {}
    origins = {}
    merged = {}
    for k, n in nodes.items():
        accounts = n.get("accounts", [])
        keys = ["actor:" + x for x in accounts] or [k]
        verified = sorted({proofs[x] for x in keys if proofs.get(x)})
        target = next(
            (
                identities[n["type"], x]
                for x in verified
                if (n["type"], x) in identities
            ),
            space + "::" + k,
        )
        for x in verified:
            identities[n["type"], x] = target
        origins[k] = target
        out = merged.setdefault(
            target,
            {
                **n,
                "id": target,
                "originId": k,
                "spaceId": space,
                "origins": [],
                "accounts": [],
                "activity": 0,
                "verifiedIdentities": [],
            },
        )
        out["origins"].append({"originId": k, "spaceId": space, "accounts": accounts})
        out["accounts"] += accounts
        out["verifiedIdentities"] = sorted(set(out["verifiedIdentities"] + verified))
        out["activity"] += n["activity"]
    links = []
    adj = defaultdict(set)
    for e in edges.values():
        a, b = origins[e["source"]], origins[e["target"]]
        if a != b:
            links.append(
                {
                    **e,
                    "source": a,
                    "target": b,
                    "id": space + "::" + e["id"],
                    "spaceId": space,
                    "originId": e["id"],
                }
            )
            adj[a].add(b)
            adj[b].add(a)
    for k, n in merged.items():
        n["degree"] = len(adj[k])
    return list(merged.values()), links
