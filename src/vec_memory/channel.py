"""Local room impressions. Participation never counts as independent user evidence."""

import re
from datetime import datetime

from . import workspace
from .archive import trace

ROOM = re.compile(
    r"群里平时|群里的氛围|(?:这(?:个)?|咱(?:们)?(?:的)?|我们(?:的)?|本)(?:群|频道|渠道)(?!里?的(?!氛围|风格|特点|印象|感觉|特色|群文化)|友|员|主|里[有哪谁])"
)
ASK = re.compile(
    "印象|感觉|氛围|风格|评价|特色|特点|怎么看|怎么样|什么样|喜欢|平时|经常|常聊|什么梗|群文化|群像|熟悉|概括|总结|好玩|热闹|气氛|聊些啥"
)
GENERIC = {
    "这个",
    "那个",
    "我们",
    "你们",
    "他们",
    "自己",
    "什么",
    "怎么",
    "可以",
    "就是",
    "一个",
    "群里",
    "群友",
    "大家",
    "有人",
    "对方",
    "一起",
    "时候",
    "不是",
    "没有",
    "一下",
    "今天",
    "回复",
    "表示",
    "被用来",
    "开玩笑",
    "什么意思",
    "不知道",
    "为什么",
    "干嘛",
    "了个",
    "你看",
    "好的",
    "没事",
    "谢谢",
    "早安",
    "晚安",
}
DAY = 86400000


def anchors(text):
    words = re.findall(r'[“「『"]([^”」』"\n]{2,18})[”」』"]', text)
    words.extend(re.findall(r"[a-z][a-z0-9_+.-]{2,20}", text, re.IGNORECASE | re.ASCII))
    return dict.fromkeys(
        w.lower() for w in words if w not in GENERIC and any(c.isalpha() for c in w)
    )


def clean(text):
    return " ".join(text.split())


def candidates(db, scope, chat, turn, broad, now):
    state = workspace.load_state(db)
    scene = state["scenes"].get(chat)
    if not scene or not workspace.bound(scene, chat):
        return
    explain = re.search("梗|什么意思|怎么用|指什么|啥意思|为什么", turn)
    for e in state["entries"].values():
        if (
            e["sceneId"] != chat
            or e["sourceScope"] != chat
            or e["status"] not in ("observed", "confirmed")
        ):
            continue
        words = anchors(e["text"])
        match = next(
            (
                w
                for w in words
                if w in turn
                and (explain or len(w) >= 3 and re.search(r"[\u3400-\u9fff]", w))
            ),
            "",
        )
        if not broad and not match:
            continue
        refs = []
        for ref in e["evidence"]:
            if ref.get("chatKey") != chat:
                continue
            rows = trace(db, "messages", ref["id"])
            if rows:
                m = rows[0]
                if (
                    m["scope"] == scope
                    and m["role"] == "user"
                    and m["conversationId"] == chat
                    and m["timestamp"] <= now
                ):
                    refs.append(ref)
            if len(refs) == 6:
                break
        if refs:
            yield {"entry": e, "words": words, "match": match, "refs": refs}


def impressions(db, scope, chat, turn, now):
    broad = ROOM.search(turn) and ASK.search(turn)
    rows = list(candidates(db, scope, chat, turn.lower(), broad, now))
    if not rows:
        return []

    def example(r, prefix):
        return r["entry"]["id"], prefix + clean(r["entry"]["text"]), r["refs"]

    if not broad:
        return [
            example(
                max(rows, key=lambda r: len(r["match"])),
                "本场曾有这种说法（可能已变）：",
            )
        ]
    stats = {}
    for r in rows:
        for word in r["words"]:
            stats.setdefault(
                word, {"row": r, "days": set(), "authors": set(), "own": None}
            )
    pattern = (
        re.compile("|".join(map(re.escape, sorted(stats, key=len, reverse=True))))
        if stats
        else None
    )
    user_days, bot_days = set(), set()
    feeling = None
    history = db.execute(
        """SELECT id,time,actor,body,coalesce(json_extract(cast(payload as text),'$.role'),
        json_extract(cast(raw as text),'$.data.message.role'))
        FROM messages m LEFT JOIN journals j ON j.stream='messages' AND j.seq=m.seq
        WHERE scope_kind=? AND scope_id=? AND conversation=? AND time BETWEEN ? AND ?
        ORDER BY time DESC LIMIT 60000""",
        (scope["kind"], scope["id"], chat, now - 90 * DAY, now),
    )
    for mid, at, actor, text, role in history:
        if role not in ("user", "assistant"):
            continue
        day = datetime.fromtimestamp(at / 1000).date()
        bot = role == "assistant"
        (bot_days if bot else user_days).add(day)
        if (
            bot
            and not feeling
            and len(text) <= 100
            and ROOM.search(text)
            and re.search("我.{0,8}(喜欢|觉得|感觉|习惯|印象|不太适应|待在)", text)
            and not re.search(r"[？?]|https?:|\d{6,}", text)
        ):
            feeling = (mid, text)
        if not pattern:
            continue
        for word in set(pattern.findall(text[:400].lower())):
            stat = stats[word]
            if not bot:
                stat["days"].add(day)
                stat["authors"].add(actor)
            elif (
                not stat["own"]
                and len(text) <= 80
                and not re.search(r"https?:|\d{6,}|\[图片\]", text)
            ):
                stat["own"] = (mid, text)
    sample = {}
    for word, s in sorted(
        stats.items(), key=lambda x: (-len(x[1]["days"]), -len(x[1]["authors"]))
    ):
        if (
            len(s["days"]) < 2
            or len(s["authors"]) < 2
            or any(
                k in word or word in k or t["row"] is s["row"]
                for k, t in sample.items()
            )
        ):
            continue
        sample[word] = s
        if len(sample) == 6:
            break
    summary = (
        "不同日子里多人提过"
        + "、".join(f"「{w}」{len(s['days'])}天" for w, s in sample.items())
        if sample
        else "暂时看不出哪些话题长期反复出现"
    )
    result = [
        (
            "channel:" + chat,
            f"本场近90天抽样，有群友发言的日子共{len(user_days)}天，你参与过{len(bot_days)}天。{summary}。从自己的经历说感受，不用报数字，别把一次玩笑当常态。",
            [s["row"]["refs"][0] for s in sample.values()],
        )
    ]
    own = feeling or next((s["own"] for s in sample.values() if s["own"]), None)
    if own:
        result.append(
            (
                "participation:" + own[0],
                "你自己曾说过（旧话，感受可以变化）：" + clean(own[1]),
                [{"type": "message", "id": own[0], "chatKey": chat}],
            )
        )
    examples = [s["row"] for s in sample.values()] + [
        r
        for r in reversed(rows)
        if not sample or r["entry"]["kind"] in ("rule", "topic", "impression")
    ]
    kinds = set()
    for r in examples:
        kind = r["entry"]["kind"]
        if kind not in kinds:
            result.append(example(r, "本场曾有的说法或习惯（可能已变）："))
            kinds.add(kind)
        if len(kinds) == 3:
            break
    return result
