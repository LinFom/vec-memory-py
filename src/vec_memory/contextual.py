"""Read-only contextual additions to automatic recall."""

import json
import re

from . import continuity, recent
from .archive import trace
from .observations import iso


def states(db, body, chat, turn):
    ctx = body.get("context")
    if not isinstance(ctx, dict):
        return []
    targets = body.get("actorIds") or ctx.get("mentions") or []
    if not targets and (re.search("我|咱|自己", turn) or chat.startswith("private:")):
        targets = [ctx.get("speakerId")]
    if not isinstance(targets, list):
        return []
    history = bool(
        re.search(
            "以前|从前|最初|第一次|当初|过去|为什么|上次|那时|之前|曾经|答应|承诺|说过",
            turn,
        )
    )
    portrait = bool(re.search("印象|什么样的人|档案|介绍一下|怎么看|是谁", turn))
    out = []
    for actor in targets[:4]:
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
            continue
        row = db.execute("SELECT data FROM entities WHERE id=?", (actor,)).fetchone()
        entity = json.loads(row[0]) if row else {}
        if entity.get("kind") == "self":
            continue
        name = entity.get("displayName") or (
            "本人" if actor == ctx.get("speakerId") else "该用户"
        )
        unresolved = set()
        found = continuity.timeline(
            db,
            {"allAttributes": True, "view": "history" if history else "current"},
            {"actorId": actor, "chatKey": chat},
            unresolved,
        )["items"]
        for attr in sorted(unresolved):
            if portrait or attr in turn:
                out.append(
                    {
                        "localId": "state:unknown:"
                        + json.dumps(
                            [actor, attr], ensure_ascii=False, separators=(",", ":")
                        ),
                        "layer": "semantic",
                        "matchMethod": "state",
                        "text": f"【当前状态待确认】{name}的{attr}缺少有效依据，请勿沿用旧值。",
                        "sourceRefs": [],
                    }
                )
        counts = {}
        for r in found:
            attr = r["attribute"]
            if (
                not (portrait or attr in turn or r["value"] in turn)
                or counts.get(attr, 0) >= 5
            ):
                continue
            mid = r["sourceRefs"][0]["id"]
            if (
                body.get("conversationId")
                and trace(db, "messages", mid)[0]["conversationId"]
                != body["conversationId"]
            ):
                continue
            label = (
                "单次例外"
                if r.get("exception")
                else "历史自述"
                if history
                else "临时自述"
                if r.get("expiresAt")
                else "当前自述"
            )
            out.append(
                {
                    "localId": "state:" + r["id"],
                    "layer": "semantic",
                    "matchMethod": "state",
                    "text": f"【{label} · {iso(r['statedAt'])[:10]}】{name}的{attr}：{r['value']}",
                    "sourceRefs": r["sourceRefs"],
                }
            )
            counts[attr] = counts.get(attr, 0) + 1
    return out


def overview(db, chat, conversation, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='archive'").fetchone():
        return []
    titles = {}
    normal = promoted = 0
    for (key,) in db.execute(
        """SELECT id FROM recalled_history WHERE chat=? AND layer='episodic' AND id LIKE 'event:%' ORDER BY stamp DESC""",
        (chat,),
    ):
        event = recent.active_event(db, key, chat)
        if not event or not event.get("evidenceIds"):
            continue
        long_term = bool(event.get("promotedAt"))
        if normal >= 24 and (not long_term or promoted >= 8):
            if promoted >= 8:
                break
            continue
        normal += 1
        promoted += int(long_term)
        start, end = event.get("fromTs"), event.get("toTs")
        title = " ".join((event.get("title") or "").split())
        if (
            not title
            or re.search(r"〔[A-Z]\d+〕", title)
            or not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
            or end > now
        ):
            continue
        for mid in event["evidenceIds"]:
            rows = trace(db, "messages", mid)
            if not rows:
                break
            m = rows[0]
            quote = event.get("quote")
            if (
                m["messageId"] != mid
                or m["conversationId"] != conversation
                or m["scope"]["kind"] + ":" + m["scope"]["id"] != chat
                or not start <= m["timestamp"] <= end
                or (quote is not None and (not quote or quote not in m["text"]))
            ):
                break
        else:
            windows, flag = titles.setdefault(title, (set(), False))
            windows.add(event.get("windowId") or event["id"])
            titles[title] = (windows, flag or long_term)
    return [
        {"text": title, "recurring": len(windows) > 1, "longTerm": flag}
        for title, (windows, flag) in titles.items()
    ]
