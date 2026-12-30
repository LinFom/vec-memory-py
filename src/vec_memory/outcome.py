"""Trace a concrete follow-up to the same speaker's own result and earlier plan."""

import json
import re

from .archive import trace
from .observations import iso

QUESTION = re.compile(
    r"(?:(?:后来|最后|最终)(?:怎么样了?|怎样了?|如何了?|呢|花了多少钱?|多少钱|有结果了吗)|结果(?:怎么样了?|如何了?|呢|出来了吗)|有(?:什么)?(?:进展|后续)了?吗|进展如何了?)$"
)
HEARSAY = re.compile("听说|据说|[他她你]|别人|朋友|同事|室友|转发|[“”「」]|说[：:]")
UNCERTAIN = re.compile(
    "更正|还没|没确定|差点|以为|不算数|说错|搞错|发错|撤回|[?？]|如果|要是|假如|希望|估计|可能|应该|打算|计划|准备|争取|明天|下周|[吗么呢]|开玩笑|不是我|能不能|是不是"
)
RESULT = re.compile(
    "没通过|没考上|没拿到|没过|通过了|挂了|拿到|考上了|录取了|成功了|失败了|完成了|做完了|解决了|搞定了|结束了|取消了|放弃了|办好了|修好了|花了|用了|到账了|收到了|签了|定下来了|被拒了|没成|^(?:终于)?过了[！!。]*$"
)
REVISION = re.compile(
    "^(?:我)?(?:说错了|搞错了|更正一下)[，,：: ]+(?:其实|实际(?:上)?|应该是)?(.+)$"
)
PLAN = re.compile("打算|计划|准备|报名|正在|申请|想要|开始")
CORRECTION = re.compile("说错|搞错|发错|开玩笑|不算数|撤回")


def topic_of(turn, name=""):
    plain = re.sub(r"[呀啊嘛啦吧~！!。？?，,\s]+$", "", turn)
    suffix = QUESTION.search(plain)
    if not suffix:
        return ""
    topic = plain[: suffix.start()].strip().removeprefix(name)
    topic = re.sub(
        r"^(?:还记得|我|咱|的|之前|上次|当时|当初|那次|说过|说的|准备|打算|计划|[，,\s])+",
        "",
        topic,
    )
    topic = re.sub(r"(?:那件事|这件事|的事|那个事|[，,\s])+$", "", topic)
    if 2 <= len(topic) <= 32 and topic not in (
        "这个",
        "那个",
        "事情",
        "项目",
        "情况",
        "东西",
        "问题",
        "他们",
        "最近",
        "那件",
        "那事",
    ):
        return topic
    return ""


def trail(rows, topic, lookup):
    rows = sorted(rows, key=lambda m: m["timestamp"])
    by_id = {m["messageId"]: m for m in rows}

    def parent(m):
        key = m.get("replyTo")
        if not key:
            return None
        p = by_id.get(key) or lookup(key)
        if p and p["timestamp"] < m["timestamp"] and p["actorId"] == m["actorId"]:
            return p
        return None

    corrected = {
        m["replyTo"]
        for m in rows
        if m.get("replyTo")
        and ("更正一下" in m["text"] or CORRECTION.search(m["text"]))
        and parent(m)
    }

    def matches(m):
        text = m["text"]
        return (
            m["messageId"] not in corrected
            and topic in text
            and not CORRECTION.search(text)
            and not re.search("[?？]|如果|要是|假如", text)
        )

    plans = [
        m
        for m in rows
        if matches(m) and PLAN.search(m["text"]) and not RESULT.search(m["text"])
    ]
    latest = plans[-1] if plans else None
    threshold = latest["timestamp"] if latest else 0
    for end in reversed(rows):
        if end["timestamp"] <= threshold:
            break
        if end["messageId"] in corrected:
            continue
        text = end["text"]
        if end.get("replyTo") and (change := REVISION.match(text)):
            old = parent(end)
            if (
                not old
                or old["timestamp"] < threshold
                or not RESULT.search(change[1])
                or UNCERTAIN.search(change[1])
            ):
                continue
            plan = parent(old)
            if (
                plan
                and plan["timestamp"] >= threshold
                and PLAN.search(plan["text"])
                and matches(plan)
            ):
                return [end, plan], end["messageId"]
            if topic in old["text"]:
                return [end], end["messageId"]
            continue
        if UNCERTAIN.search(text) or not RESULT.search(text):
            continue
        chain = [end]
        while len(chain) < 3:
            step = parent(chain[-1])
            if (
                not step
                or step["messageId"] in corrected
                or step["timestamp"] < threshold
            ):
                break
            chain.append(step)
            if matches(step):
                return chain, end["messageId"]
            if UNCERTAIN.search(step["text"]) or not RESULT.search(step["text"]):
                break
        if not end.get("replyTo") and topic in text:
            return ([end, latest] if len(plans) == 1 else [end]), end["messageId"]
    return ([latest] if latest else []), None


def follow_up(db, body, turn, chat, now):
    ctx = body.get("context")
    conversation = body.get("conversationId")
    if (
        not isinstance(ctx, dict)
        or not conversation
        or not QUESTION.search(re.sub(r"[呀啊嘛啦吧~！!。？?，,\s]+$", "", turn))
    ):
        return None
    targets = body.get("actorIds") or ctx.get("mentions") or []
    if not isinstance(targets, list) or len(targets) > 1:
        return None
    actor = (
        targets[0]
        if targets
        else ctx.get("speakerId")
        if re.search("我|咱|自己", turn) or chat.startswith("private:")
        else None
    )
    if not isinstance(actor, str) or not actor or len(actor) > 200:
        return None
    person = db.execute("SELECT data FROM entities WHERE id=?", (actor,)).fetchone()
    data = json.loads(person[0]) if person else {}
    if data.get("kind") == "self":
        return None
    topic = topic_of(turn, data.get("displayName") or "")
    if not topic:
        return None
    scope = body["scope"]

    def eligible(m):
        return (
            m["role"] == "user"
            and m["conversationId"] == conversation
            and m["scope"] == scope
            and m["actorId"] == actor
            and m["timestamp"] <= now
            and m["text"].strip() != turn
            and len(m["text"]) <= 120
            and not HEARSAY.search(m["text"])
        )

    def lookup(mid):
        found = trace(db, "messages", mid)
        return found[0] if found and eligible(found[0]) else None

    rows = []
    for payload, raw in db.execute(
        """WITH window AS MATERIALIZED (
      SELECT id,seq,payload,actor,conversation FROM messages
      WHERE scope_kind=? AND scope_id=? AND time<=? ORDER BY time DESC LIMIT 12000)
      SELECT m.payload,j.raw FROM window m LEFT JOIN journals j
      ON j.stream='messages' AND j.seq=m.seq WHERE m.actor=? AND m.conversation=?""",
        (*chat.split(":", 1), now, actor, conversation),
    ):
        m = json.loads(payload) if payload else json.loads(raw)["data"]["message"]
        if eligible(m):
            rows.append(m)
        if len(rows) == 300:
            break
    chain, result = trail(rows, topic, lookup)
    items = []
    for m in chain:
        mid = m["messageId"]
        at = m["timestamp"]
        items.append(
            {
                "localId": "evidence:" + mid,
                "layer": "recent",
                "matchMethod": "outcome" if mid == result else "progress",
                "text": f"[{iso(at)}] 用户原话：{m['text']}",
                "sourceRefs": [
                    {
                        "type": "message",
                        "id": mid,
                        "chatKey": chat,
                        "fromTs": at,
                        "toTs": at,
                        "reporterId": actor,
                        "matchMethod": "source-quote",
                    }
                ],
            }
        )
    return items


def natural_limit(body, turn):
    cap = 3
    if isinstance(body.get("context"), dict):
        if re.search("详细|回顾|全过程|第一次", turn):
            cap = 8
        elif re.search("以前|过去|为什么|印象|经历|上次|承诺|后来", turn):
            cap = 5
    limit = body.get("naturalLimit", body.get("limit"))
    return min(cap, max(1, limit)) if type(limit) is int else cap
