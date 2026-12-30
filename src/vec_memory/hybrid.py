"""Rank same-conversation passages and merge exact and dense candidates."""

import json
import re
from collections import Counter
from math import log

import httpx
import numpy as np

from .recent import active_event


def tokens(value):
    parts = re.findall(r"[a-z0-9_]{2,}|[\u3400-\u9fff]+", value.lower())
    return {
        s[i : i + 2] for s in parts if not s.isascii() for i in range(len(s) - 1)
    } | {s for s in parts if s.isascii()}


def local_query(index, chat, query):
    start, entries = index.chats[chat]
    terms = tokens(query[:160])
    if not terms:
        return None
    # Use matching passages as positive examples, not as model-generated query vectors.
    matches = [
        (i, {term for term in terms if term in content})
        for i, r in enumerate(entries)
        for content in (r["text"].lower(),)
    ]
    freq = Counter(t for _, hits in matches for t in hits)
    weights = {t: log((len(entries) + 1) / (n + 0.5)) for t, n in freq.items()}
    seeds = []
    for i, hits in matches:
        if not hits:
            continue
        exact = query.lower() in entries[i]["text"].lower()
        if not exact and len(hits) < max(2, len(terms) * 0.35):
            continue
        if not exact and max(weights[t] for t in hits) < 1:
            continue
        seeds.append((sum(weights[t] for t in hits) + (5 if exact else 0), i))
    if not seeds:
        return None
    best = sorted(seeds, reverse=True)[:4]
    return np.average(
        index.matrix[[start + i for _, i in best]], axis=0, weights=[w for w, _ in best]
    )


def candidates(db, index, encoder, chat, query, body, limit):
    if index is None or index.error:
        return [], None, index.error if index else "not_imported"
    if chat not in index.chats or body.get("actorIds"):
        return [], None, "no_eligible_vectors"
    failure = None
    hits = None
    if encoder and not body.get("preview"):
        if encoder.encoding != index.info["encoding"]:
            failure = "encoding_mismatch"
        else:
            try:
                vec = encoder.encode(db, query)
                hits = index.nearest(
                    chat,
                    vec,
                    max(limit * 3, 12),
                    encoder.encoding,
                    0.65 if getattr(encoder, "local_vl", False) else 0.55,
                )
            except (
                httpx.HTTPError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                AttributeError,
            ):
                failure = "embedding_unavailable"
    method = "embedding"
    if hits is None:
        method = "local-centroid"
        seed = local_query(index, chat, query)
        if seed is None or np.linalg.norm(seed) < 1e-8:
            return [], None, failure or "no_local_seed"
        hits = index.nearest(
            chat, seed, max(limit * 3, 12), index.info["encoding"], 0.67
        )
    out = []
    for row, score in hits:
        if row["kind"] == "event":
            local = "event:" + row["id"]
            event = db.execute(
                "SELECT body,refs FROM recalled_history WHERE chat=? AND id=?",
                (chat, local),
            ).fetchone()
            if not event or not active_event(db, local, chat):
                continue
            content, refs = event[0], json.loads(event[1])
        else:
            local = "hour:" + row["id"]
            content = row["text"]
            refs = [
                {
                    "type": "hour",
                    "id": row["id"],
                    "chatKey": chat,
                    "sourceHash": row["sourceHash"],
                    "when": row["when"],
                }
            ]
        if content.strip() and not (
            body.get("purpose") == "automatic" and content.strip() == query
        ):
            out.append((local, content, refs, score))
    return out, method, failure


def fuse(items, dense, method, space, limit, automatic):
    # Weighted reciprocal rank fusion. Preserve authoritative exact facts at the top.
    ranks = {}
    pool = {}
    for i, item in enumerate(items):
        key = item["localId"]
        pool[key] = item
        ranks[key] = (1.5 if item["layer"] in ("semantic", "profile") else 1) / (12 + i)
    for i, (key, content, refs, score) in enumerate(dense):
        item = pool.setdefault(
            key,
            {
                "localId": key,
                "id": space + ":" + key,
                "spaceId": space,
                "layer": "working" if key.startswith("message:") else "episodic",
                "text": content[: 180 if automatic else 240],
                "sourceRefs": refs,
            },
        )
        item.update(matchMethod=method, score=round(score, 6))
        ranks[key] = ranks.get(key, 0) + 0.95 / (12 + i)
    result = []
    seen = set()
    for key in sorted(pool, key=ranks.get, reverse=True):
        item = pool[key]
        norm = "".join(item["text"].split())
        if norm in seen:
            continue
        seen.add(norm)
        result.append(item)
        if len(result) >= limit:
            break
    return result
