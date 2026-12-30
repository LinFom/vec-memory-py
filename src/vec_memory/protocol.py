"""Evidence-bound explicit memories and scoped retrieval."""

import json
import re
import uuid

import httpx

from . import (
    channel,
    contextual,
    coverage,
    historical,
    names,
    observations,
    outcome,
    people,
    recent,
    reflection,
    subjects,
    work,
    workspace,
)
from .archive import trace
from .cognition import HISTORICAL, cognition
from .cognition import SCHEMA as COGNITION_SCHEMA
from .embedding import SharedQuery
from .hybrid import candidates, fuse
from .incremental import SCHEMA as INCREMENTAL_SCHEMA
from .incremental import nearest
from .messages import scope, string
from .projection import SCHEMA as PROJECTION_SCHEMA
from .retrieval import search
from .state import ProtocolError, check, text, timestamp
from .storage import digest
from .vectors import SCHEMA as VECTOR_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons(key TEXT PRIMARY KEY,revision TEXT,n INTEGER,data TEXT);
CREATE TABLE IF NOT EXISTS documents(key TEXT PRIMARY KEY,data TEXT);
CREATE TABLE IF NOT EXISTS entities(id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS claims(op TEXT PRIMARY KEY, fingerprint TEXT, chat TEXT, actor TEXT, kind TEXT, slot TEXT, content TEXT, refs TEXT, rev INTEGER, at INTEGER, result TEXT);
CREATE INDEX IF NOT EXISTS claims_scope ON claims(chat,actor,kind,slot,rev);
CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, principal TEXT, expires INTEGER, items TEXT);
CREATE TABLE IF NOT EXISTS adopted(receipt TEXT,item TEXT,at INTEGER, PRIMARY KEY(receipt,item));
"""


SCHEMA += (
    INCREMENTAL_SCHEMA
    + PROJECTION_SCHEMA
    + VECTOR_SCHEMA
    + COGNITION_SCHEMA
    + historical.SCHEMA
    + work.SCHEMA
    + coverage.SCHEMA
    + reflection.SCHEMA
    + observations.SCHEMA
)


def chat_key(body):
    s = scope(body.get("scope"))
    return s["kind"] + ":" + s["id"]


def account_key(db, key):
    # Imported directories may use qq:<number> as the ID or as a bound alias.
    if not key.isascii() or not key.isdigit():
        return key
    rows = db.execute(
        """SELECT id FROM entities e WHERE id IN (?,?) OR
            EXISTS(SELECT 1 FROM json_each(e.data,'$.aliases') WHERE value IN (?,?))
            LIMIT 2""",
        (key, "qq:" + key, key, "qq:" + key),
    ).fetchall()
    if len(rows) > 1:
        raise ProtocolError("ENTITY_ALIAS_CONFLICT", "Ambiguous account binding", 409)
    return rows[0][0] if rows else key


def entity(db, key, body):
    key = string(key)
    with db:
        db.execute("BEGIN IMMEDIATE")
        incoming = key
        key = account_key(db, key)
        existing = db.execute("SELECT data FROM entities WHERE id=?", (key,)).fetchone()
        data = (
            json.loads(existing[0])
            if existing
            else {"id": key, "kind": "person", "displayName": key}
        )
        for field in ("kind", "displayName", "name"):
            if field in body:
                data["displayName" if field == "name" else field] = string(body[field])
        check(data["kind"] in ("person", "group", "self", "other"), "INVALID_ENTITY")
        for field in ("surfaces", "aliases"):
            values = body.get(field, [])
            check(
                isinstance(values, list) and all(text(i, 200) for i in values),
                "INVALID_ENTITY",
            )
            data[field] = list(dict.fromkeys(data.get(field, []) + values))
        if incoming != key and incoming not in data["aliases"]:
            data["aliases"].append(incoming)
        for candidate in [key, *data["aliases"]]:
            if db.execute(
                """SELECT 1 FROM entities e WHERE id<>? AND
               (id=? OR EXISTS(SELECT 1 FROM json_each(e.data,'$.aliases') WHERE value=?))""",
                (key, candidate, candidate),
            ).fetchone():
                raise ProtocolError(
                    "ENTITY_ALIAS_CONFLICT", "Alias belongs to another entity", 409
                )
        db.execute(
            "INSERT OR REPLACE INTO entities VALUES(?,?)", (key, json.dumps(data))
        )
        return {"entityId": incoming, "label": data["displayName"]}


def remember(db, body):
    fp = digest(body)
    op = string(body.get("operationId") or body.get("deliveryId") or fp)
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            """SELECT fingerprint,result FROM claims WHERE op=? UNION ALL
          SELECT fingerprint,json_extract(cast(raw as text),'$.result') FROM journals
          WHERE stream='memory-operations' AND operation=?""",
            (op, op),
        ).fetchone()
        if old:
            if old[0] != fp:
                raise ProtocolError(
                    "OPERATION_CONFLICT", "Operation content differs", 409
                )
            return {**json.loads(old[1]), "replayed": True}
        chat = chat_key(body)
        actor = string(body.get("actorId") or body.get("userId"))
        content = string(body.get("text"), 12000)
        kind = body.get("kind", "preference")
        check(
            kind
            in (
                "trait",
                "speaker_profile",
                "event",
                "topic",
                "promise",
                "joke",
                "grudge",
                "preference",
            ),
            "INVALID_KIND",
        )
        person = db.execute(
            "SELECT data FROM entities WHERE id=?", (account_key(db, actor),)
        ).fetchone()
        check(person, "UNKNOWN_ENTITY")
        slot = body.get("attr") or body.get("itemKey") or body.get("aspect") or ""
        check(isinstance(slot, str) and (kind != "trait" or bool(slot.strip())))
        source = body.get("source", "assistant")
        ids = body.get("evidenceIds", [])
        check(
            source in ("manual", "assistant", "evidence")
            and isinstance(ids, list)
            and all(text(i, 200) for i in ids)
            and (ids or source == "manual"),
            "INVALID_EVIDENCE",
        )
        refs = []
        for mid in dict.fromkeys(ids):
            result = trace(db, "messages", mid)
            check(
                result
                and chat_key(result[0]) == chat
                and (source == "manual" or result[0]["role"] == "user"),
                "INVALID_EVIDENCE",
            )
            m = result[0]
            refs.append(
                {
                    "type": "message",
                    "id": mid,
                    "chatKey": chat,
                    "reporterId": m["actorId"],
                    "aboutActorId": actor,
                    "attribution": "self-report"
                    if m["actorId"] == actor
                    else "third-party",
                    "fromTs": m["timestamp"],
                    "toTs": m["timestamp"],
                }
            )
        if source == "manual":
            refs.append({"type": "manual", "id": op, "chatKey": chat})
        rev = db.execute(
            "SELECT coalesce(max(rev),0)+1 FROM claims WHERE chat=? AND actor=? AND kind=? AND slot=?",
            (chat, actor, kind, slot),
        ).fetchone()[0]
        response = {
            "saved": True,
            "rev": rev,
            "action": "update",
            "speaker": json.loads(person[0])["displayName"],
            "kind": kind,
            "itemKey": slot or None,
        }
        db.execute(
            "INSERT INTO claims VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                op,
                fp,
                chat,
                actor,
                kind,
                slot,
                content,
                json.dumps(refs),
                rev,
                timestamp(),
                json.dumps(response),
            ),
        )
        return response


def recall(db, space, principal, body, index=None, encoder=None, scene_culture=False):
    chat = chat_key(body)
    if body.get("sharedSpaceIds"):
        raise ProtocolError("FORBIDDEN", "Cross-space recall disabled", 403)
    if "observations" in body:
        check(body.get("purpose") == "query")
        return observations.query(db, scope(body["scope"]), body["observations"])
    query = body.get("query", "")
    limit = body.get("limit", 3)
    actors = body.get("actorIds", [])
    check(
        isinstance(query, str)
        and len(query) <= 12000
        and type(limit) is int
        and 1 <= limit <= 100
    )
    check(isinstance(actors, list) and all(text(a, 200) for a in actors))
    automatic = body.get("purpose") == "automatic"
    query = query.strip()
    if "queryImage" in body:
        from .local_vl import image_bytes

        check(
            getattr(encoder, "local_vl", False)
            and not body.get("preview")
            and body.get("mode") != "keyword"
        )
        image_bytes(body["queryImage"])
    natural = automatic and body.get("natural") is not False
    ctx = body.get("context")
    turn = ctx.get("turnText") if isinstance(ctx, dict) else None
    turn = (turn.strip() if isinstance(turn, str) and turn.strip() else query)[-600:]
    if natural:
        limit = outcome.natural_limit(body, turn)
    elif body.get("agentView"):
        limit = 1 if automatic else min(limit, 8)
    contacts = []
    special = None
    overview = None
    if natural and body.get("agentView"):
        if (
            chat.startswith("group:")
            and isinstance(ctx, dict)
            and ctx.get("resolveContacts") is True
        ):
            contacts = names.contacts(db, turn, ctx)
        special = outcome.follow_up(db, body, turn, chat, timestamp())
        if special is None:
            special = contextual.states(db, body, chat, turn) or None
        if body.get("includeOverview") is True and body.get("conversationId"):
            overview = contextual.overview(
                db, chat, body["conversationId"], timestamp()
            )
    if special is not None:
        items = [
            {**item, "spaceId": space, "id": space + ":" + item["localId"]}
            for item in special[:limit]
        ]
        method = failure = None
        stats = {"contextual": True}
    else:
        items, stats, method, failure = collect(
            db,
            space,
            body,
            index,
            encoder,
            scene_culture,
            chat,
            query,
            limit,
            actors,
            automatic,
            natural,
            turn,
        )
    if natural:
        for item in items:
            if item.get("score", 0) >= 0.72 and any(
                r.get("imageSha256") for r in item.get("sourceRefs", [])
            ):
                item["layer"] = "recent"
            if item["layer"] == "episodic" and item["localId"].startswith(
                ("reflection:", "event:")
            ):
                item["layer"] = "recent"
        items = [
            i
            for i in items
            if i["layer"]
            in ("observation", "recent", "subject", "semantic", "profile", "scene")
        ]
    if body.get("agentView"):
        unique = {}
        for item in items:
            unique.setdefault(item["text"], item)
        items = list(unique.values())[:limit]
    receipt = None
    reminders = (
        automatic
        and body.get("natural") is not False
        and body.get("suppressReminder") is not True
    )
    if not body.get("preview") and (not body.get("displayOnly") or reminders):
        receipt = str(uuid.uuid4())
        with db:
            db.execute("BEGIN IMMEDIATE")
            now = timestamp()
            due = (
                observations.reserve_due(db, space, chat, now, receipt)
                if reminders
                else None
            )
            if due:
                items = [due, *items][:limit]
            elif body.get("displayOnly"):
                receipt = None
            if receipt:
                db.execute("DELETE FROM receipts WHERE expires<=?", (now,))
                db.execute(
                    "INSERT INTO receipts VALUES(?,?,?,?)",
                    (
                        receipt,
                        principal,
                        now
                        + (
                            900000
                            if any(i["layer"] == "recent" for i in items)
                            else 60000
                        ),
                        json.dumps([it["id"] for it in items]),
                    ),
                )
    block = "\n".join(
        it["text"]
        if body.get("agentView")
        else f"[{space}]【{it['layer']}】{it['text']}"
        for it in items
    )
    if automatic and not body.get("agentView") and block:
        block = "<!--mv-inject-->\n" + block
    return {
        **({"contacts": contacts} if contacts else {}),
        **({"debug": stats} if body.get("debug") else {}),
        **({"overview": overview} if overview is not None else {}),
        "items": items,
        "block": block,
        "receiptId": receipt,
        "actualMode": {space: "hybrid" if method else "keyword"},
        "degraded": {space: failure}
        if failure and failure not in ("no_local_seed", "no_eligible_vectors")
        else {},
        "sources": [space],
    }


def adopt(db, principal, body):
    rid = string(body.get("receiptId"))
    with db:
        db.execute("BEGIN IMMEDIATE")
        r = db.execute(
            "SELECT principal,expires,items FROM receipts WHERE id=?", (rid,)
        ).fetchone()
        now = timestamp()
        if not r or r[1] <= now:
            raise ProtocolError("INVALID_RECEIPT", "Receipt missing or expired", 409)
        if principal != r[0]:
            raise ProtocolError("FORBIDDEN", "Receipt belongs to another project", 403)
        allowed = json.loads(r[2])
        selected = body.get("itemIds", allowed)
        check(isinstance(selected, list) and all(i in allowed for i in selected))
        n = 0
        for item in dict.fromkeys(selected):
            if db.execute(
                "INSERT OR IGNORE INTO adopted VALUES(?,?,?)", (rid, item, now)
            ).rowcount:
                n += 1
                local = item.partition(":")[2]
                if local.startswith("recent:"):
                    recent.use(db, local, now)
        db.executemany(
            "UPDATE reminders SET delivered=? WHERE receipt=? AND item=? AND delivered IS NULL",
            [(now, rid, i) for i in selected],
        )
        return {"adopted": n, "replayed": not n}


def collect(
    db,
    space,
    body,
    index,
    encoder,
    scene_culture,
    chat,
    query,
    limit,
    actors,
    automatic,
    natural,
    turn,
):
    kind, sid = chat.split(":", 1)
    if encoder and not body.get("preview") and body.get("mode") != "keyword":
        encoder = SharedQuery(encoder, body.get("queryImage"), automatic)
    else:
        encoder = None
    items = []
    stats = {
        "claimsChecked": 0,
        "messagesChecked": 0,
        "actorMismatch": 0,
        "queryMismatch": 0,
        "otherRole": 0,
        "otherConversation": 0,
        "echo": 0,
    }

    def add(local, layer, content, refs):
        items.append(
            {
                "id": space + ":" + local,
                "localId": local,
                "spaceId": space,
                "layer": layer,
                "text": content[: 180 if automatic else 240],
                "sourceRefs": refs,
            }
        )

    if query and not actors:
        for obs, content, conflict in subjects.hits(db, chat, query, automatic):
            add("subject:" + obs["id"], "subject", content, obs["provenance"])
            items[-1].update(
                authority=obs["authority"],
                knowledgeStatus=obs.get("knowledgeStatus", "observed"),
                claimType=obs["claimType"],
                possibleConflict=conflict,
            )
            if len(items) >= min(limit, 4):
                break
    edits = people.overrides(db)
    for op, actor, content, refs, slot in db.execute(
        """SELECT op,actor,content,refs,slot FROM claims c WHERE chat=?
       AND NOT EXISTS(SELECT 1 FROM claims n WHERE n.chat=c.chat AND n.actor=c.actor
       AND n.kind=c.kind AND n.slot=c.slot AND n.rev>c.rev) ORDER BY at DESC""",
        (chat,),
    ):
        if len(items) >= limit:
            break
        change = (
            edits.get(people.field_id("claim:" + op, slot or None)) if edits else None
        )
        if change and change["op"] == "hide":
            continue
        if change and change["op"] == "replace":
            content = change["value"]
            refs = json.dumps(
                [
                    *json.loads(refs),
                    {"type": "manual", "id": change["operationId"], "chatKey": chat},
                ]
            )
        stats["claimsChecked"] += 1
        if actors and actor not in actors:
            stats["actorMismatch"] += 1
            continue
        if (
            query
            and query not in content
            and not any(w in content for w in re.findall(r"\w{2,}", query))
        ):
            stats["queryMismatch"] += 1
            continue
        add("claim:" + op, "semantic", content, json.loads(refs))
        if len(items) >= limit:
            break
    if len(items) < limit:
        for local, layer, content, refs, meta in cognition(
            db, chat, actors, query, limit - len(items)
        ):
            add(local, layer, content, refs)
            items[-1].update(meta)
    if query and len(items) < limit:
        found = recent.hits(db, chat, query, limit - len(items), actors)
        if encoder and not actors and len(found) < limit - len(items):
            dense_recent = (
                recent.query(
                    db,
                    {
                        "scope": body["scope"],
                        "query": query,
                        "limit": limit,
                        "mode": "semantic",
                    },
                    encoder,
                )
                if len(query) <= 600
                else {}
            )
            if not dense_recent.get("degraded"):
                seen = {i["id"] for i in found}
                for hit in dense_recent.get("items", []):
                    if hit["id"] not in seen:
                        found.append(hit)
                        stats["recentSemantic"] = True
        for hit in found[: limit - len(items)]:
            add(hit["id"], "recent", hit["text"], hit["sourceRefs"])
            items[-1].update(
                title=hit["title"], detail=hit["detail"], score=hit["score"]
            )
    if query and len(items) < limit:
        seen_refs = {
            ref["id"]
            for item in items
            for ref in item["sourceRefs"]
            if ref.get("type") == "message"
        }
        for local, layer, content, refs, meta in reflection.hits(
            db, chat, actors, query, bool(HISTORICAL.search(query))
        ):
            if (
                all(r["id"] in seen_refs for r in refs)
                and meta["origin"] == "self-report"
            ):
                continue
            add(local, layer, content, refs)
            items[-1].update(meta)
            if len(items) >= limit:
                break
    stats["historyMatched"] = 0
    if query and len(items) < limit:
        rows = db.execute(
            """SELECT id,layer,body,refs FROM recalled_history
        WHERE chat=? AND instr(body,?)>0 AND (?=0 OR actor IN (SELECT value FROM json_each(?)))
        ORDER BY (layer='profile') DESC,stamp DESC,id""",
            (chat, query, len(actors), json.dumps(actors)),
        )
        for local, layer, content, refs in rows:
            if local.startswith("event:") and not recent.active_event(db, local, chat):
                continue
            stats["historyMatched"] += 1
            add(local, layer, content, json.loads(refs))
            if len(items) >= limit:
                break
    if query and body.get("purpose") == "query" and len(items) < limit:
        for eid, content, refs in historical.lookup(
            db, chat, actors, query, limit - len(items)
        ):
            add("import:" + eid, "historical", "[历史导入·未核验] " + content, refs)
            items[-1].update(verified=False, unverified=True)
    stats["superseded"] = 0
    mentioned = {
        ref["id"]
        for item in items
        for ref in item["sourceRefs"]
        if ref.get("type") == "message" and ref.get("stance") != "counter"
    }
    if not natural and query and len(items) < limit:
        for m in search(db, kind, sid, query, 100):
            stats["messagesChecked"] += 1
            if m["messageId"] in mentioned:
                continue
            if (
                not HISTORICAL.search(query)
                and db.execute(
                    """SELECT 1 FROM statements old JOIN statements newer
                    ON old.actor=newer.actor AND old.chat=newer.chat AND old.topic=newer.topic
                    AND old.form=newer.form AND (newer.at,newer.message)>(old.at,old.message)
                    WHERE old.message=? LIMIT 1""",
                    (m["messageId"],),
                ).fetchone()
            ):
                stats["superseded"] += 1
                continue
            if m["role"] != "user":
                stats["otherRole"] += 1
                continue
            if actors and m["actorId"] not in actors:
                stats["actorMismatch"] += 1
                continue
            if (
                body.get("conversationId")
                and body["conversationId"] != m["conversationId"]
            ):
                stats["otherConversation"] += 1
                continue
            if automatic and query == m["text"].strip():
                stats["echo"] += 1
                continue
            add(
                "message:" + m["messageId"],
                "working",
                m["text"],
                [
                    {
                        "id": m["messageId"],
                        "type": "message",
                        "chatKey": chat,
                        "reporterId": m["actorId"],
                        "fromTs": m["timestamp"],
                        "toTs": m["timestamp"],
                    }
                ],
            )
            if len(items) >= limit:
                break
    if (
        not natural
        and not actors
        and (query or body.get("sceneId"))
        and len(items) < limit
    ):
        state = workspace.load_state(db)
        for e in workspace.query(
            state,
            {"scope": body["scope"], "sceneId": body.get("sceneId"), "action": "query"},
        )["entries"]:
            scene = state["scenes"][e["sceneId"]]
            if not body.get("sceneId") and not workspace.bound(scene, chat):
                continue
            content = f"{scene['name']} - {e['kind']}: {e['text']}"
            if query and query not in content:
                continue
            add(e["id"], "scene", content, e["evidence"])
            items[-1].update(
                {
                    k: e[k]
                    for k in ("sceneId", "status", "sourceScope", "sourceVisibility")
                    if k in e
                }
            )
            if len(items) >= limit:
                break
    method = None
    failure = None
    dense = []
    if (query or body.get("queryImage")) and body.get("mode") != "keyword":
        dense, method, failure = candidates(
            db, index, encoder, chat, query, body, limit
        )
        if encoder and encoder.index_kinds:
            try:
                additions = nearest(db, encoder, chat, query, body, limit)
                if additions:
                    if method == "local-centroid":
                        dense = additions
                    else:
                        dense = sorted(dense + additions, key=lambda hit: -hit[3])
                    method = "embedding"
                    stats["incrementalCandidates"] = len(additions)
                    if failure in (
                        "not_imported",
                        "no_eligible_vectors",
                        "no_local_seed",
                    ):
                        failure = None
            except (
                httpx.HTTPError,
                ValueError,
                TypeError,
                IndexError,
                KeyError,
                AttributeError,
            ):
                failure = "embedding_unavailable"
        if dense:
            items = fuse(items, dense, method, space, limit, automatic)
    if stats.get("recentSemantic") and not method:
        method = "recent-embedding"
        if failure in ("not_imported", "no_eligible_vectors"):
            failure = None
    stats.update(vectorMethod=method, vectorCandidates=len(dense), vectorIssue=failure)
    if (
        natural
        and scene_culture
        and body.get("agentView") is True
        and not actors
        and kind in ("group", "channel")
        and body.get("conversationId") == chat
    ) and (
        turn
        and len(turn) <= 12000
        and not re.fullmatch(
            r"(?:你好|早安|晚安|早上好|大家好|嗨|hello|hi)[！!。~～ ]*",
            turn,
            re.IGNORECASE,
        )
    ):
        scenes = channel.impressions(db, scope(body["scope"]), chat, turn, timestamp())
        if scenes:
            pos = next(
                (
                    i
                    for i, item in enumerate(items)
                    if item["layer"] != "observation"
                    and (len(scenes) > 1 or item["layer"] not in ("subject", "profile"))
                ),
                len(items),
            )
            original = items
            items = []
            for local, content, refs in scenes:
                add(local, "scene", content, refs)
            items = (original[:pos] + items + original[pos:])[:limit]
    return items, stats, method, failure
