"""Capture explicit tasks from immutable user messages, in the ingestion transaction."""

import calendar
import re
import unicodedata
from datetime import datetime, timedelta

from .observations import evidence, instant, observe, records
from .state import timestamp
from .storage import digest

DAY = re.compile(
    r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]|(今天|明天|大后天|后天|月底)|(?:(本|这|下)周|星期|周)([一二三四五六日天])"
)
CLOCK = re.compile(
    r"\s*(凌晨|早上|上午|中午|下午|晚上)?\s*([零一二两三四五六七八九十\d]{1,3})[点时:：](?:([零一二三四五六七八九十\d]{1,3})分?|半)?"
)
EXPLICIT = re.compile(
    r"(?:请)?提醒我[：:，,\s]+(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d))[：:，,\s]+([^\r\n]{1,160})"
)
ACTION = re.compile(
    "还|交|取|带|买|去|到|见|参加|提交|归还|发送|付款|缴|预约|复查|开会|考试|面试|出发|接|签|检查|完成|上线|发布|备份|提醒"
)
CHANGE = re.compile("改到|改成|改为|改期|推迟到|提前到|延期到")
DONE = re.compile(
    "完成了|办完了|(?:已经|已)(?:还|交|取|买|提交|归还|发送|付).*(?:了|完)|(?:还|交|取|买|提交|归还|发送|付).*(?:好了|完了|了)"
)


def number(value):
    if value.isdecimal():
        return int(value)
    if "十" in value:
        a, b = value.split("十")
        return (number(a) if a else 1) * 10 + (number(b) if b else 0)
    if len(value) != 1:
        raise ValueError("invalid numeral")
    return "零一二三四五六七八九".index(value.replace("两", "二"))


def resolve(text, at, zone):
    matches = list(DAY.finditer(text))
    if len(matches) != 1:
        return None
    m = matches[0]
    day = datetime.fromtimestamp(at / 1000, zone).date()
    year, month, d, relative, week, weekday = m.groups()
    if month:
        day = day.replace(year=int(year or day.year), month=int(month), day=int(d))
    elif relative == "月底":
        day = day.replace(day=calendar.monthrange(day.year, day.month)[1])
    elif relative:
        day += timedelta(days=["今天", "明天", "后天", "大后天"].index(relative))
    else:
        diff = "一二三四五六日".index(weekday.replace("天", "日")) - day.weekday()
        day += timedelta(
            days=diff + 7 if week == "下" or not week and diff < 0 else diff
        )
    tail = text[m.end() :]
    clock = CLOCK.match(tail)
    hour = minute = 0
    if clock:
        period, h, n = clock.groups()
        hour = number(h)
        minute = number(n) if n else 30 if clock[0].endswith("半") else 0
        if period and hour > 12:
            return None
        if (period in ("下午", "晚上") and hour < 12) or (
            period == "中午" and hour < 11
        ):
            hour += 12
        if period == "凌晨" and hour == 12:
            hour = 0
    elif re.match(r"\s*(凌晨|早上|上午|中午|下午|晚上)", tail):
        return None
    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
    if datetime.fromtimestamp(local.timestamp(), zone) != local:
        return None
    return (
        round(local.timestamp() * 1000),
        "minute" if clock else "day",
        text[: m.start()] + tail[clock.end() if clock else 0 :],
    )


def task(label):
    value = re.sub(
        r"^(.+?)(?:已经|已)(还|交|取|买)(?:好|完)?了$",
        r"\2\1",
        unicodedata.normalize("NFKC", label),
    )
    return re.sub(
        r"提醒我|记得|别忘了|已经|完成了|办完了|好了|完了|取消|[我将会要已了的把去再不必不用，,。.!！\s]",
        "",
        CHANGE.sub("", value),
    )


def prior(db, m, label):
    s = m["scope"]
    latest = {}
    for row in records(db, s["kind"] + ":" + s["id"]):
        k = row["key"]
        latest[k["namespace"], k["id"]] = row
    for row in latest.values():
        p = row.get("payload") or {}
        if (
            row["operation"] != "put"
            or p.get("subject") != m["actorId"]
            or p.get("predicate") != "reminder"
            or p.get("status") != "planned"
            or not row["key"]["id"].startswith("reminder:")
            or not p.get("reminder")
        ):
            continue
        ids = [ref["key"]["id"] for ref in row["references"]]
        key = task(p["reminder"]["label"])
        if (m.get("replyTo") in ids or len(key) >= 2 and task(label) == key) and all(
            (evidence(db, i, s, m["timestamp"]) or {}).get("actorId") == m["actorId"]
            for i in ids
        ):
            yield row


def capture(db, m, zone):
    if m["role"] != "user" or m["timestamp"] > timestamp():
        return
    text = m["text"].strip()
    suffix = digest(m["messageId"])
    op = "capture:" + suffix
    if db.execute(
        """SELECT 1 FROM observations WHERE op=? UNION ALL
        SELECT 1 FROM journals WHERE stream='observations' AND operation=?""",
        (op, op),
    ).fetchone():
        return "replayed"
    explicit = EXPLICIT.fullmatch(text)
    status = "planned"
    previous = {}
    if explicit:
        due, precision, label = instant(explicit[1]), "minute", explicit[2].strip()
    else:
        if (
            len(text) > 240
            or re.search(
                r'[?？“”「」『』"\n]|如果|假如|可能|也许|不一定|打个比方|比如说|据说|听说|能不能|要不要|是否',
                text,
            )
            or not ACTION.search(text)
        ):
            return
        if re.search("取消|不(?:用|要|再).*了", text):
            status = "cancelled"
        elif DONE.search(text):
            status = "completed"
        date = resolve(text, m["timestamp"], zone)
        if (
            status == "planned"
            and not date
            and not re.search("提醒我|记得|别忘了|我(?:要|会|打算|计划)", text)
        ):
            return
        due, precision, body = date or (None, None, text)
        label = re.sub(
            r"^[，,\s]*(?:我(?:要|会|将)?|请|记得|别忘了|提醒我|要|会|将)+",
            "",
            body.strip(),
        ).strip("，,。！! \t")
        if not label or label not in text or len(label) > 160:
            label = text
        if len(label) > 160:
            return
        if CHANGE.search(text) or status != "planned":
            candidates = list(prior(db, m, label))
            if len(candidates) != 1 or (status == "planned" and not date):
                return
            previous = candidates[0]
            old = previous["payload"]
            label = old["reminder"]["label"]
            if not date:
                due, precision = old["dueAt"], old.get("duePrecision")
        elif not ACTION.match(label):
            return
    origin = None
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='portable_origin'"
    ).fetchone():
        origin = db.execute("SELECT namespace FROM portable_origin").fetchone()
    key = previous.get(
        "key",
        {
            "namespace": origin[0] if origin else "vec-memory.capture",
            "id": "reminder:" + suffix,
        },
    )
    refs = previous.get("references", []) + [
        {
            "key": {"namespace": key["namespace"], "id": m["messageId"]},
            "revision": 1,
            "relation": "vec-memory.evidence",
        }
    ]
    payload = {
        "subject": m["actorId"],
        "predicate": "reminder",
        "status": status,
        "effectiveFrom": m["timestamp"],
        "occurredAt": m["timestamp"],
        "dueAt": due,
        "reminder": {"enabled": status == "planned", "label": label},
    }
    if precision:
        payload.update(
            duePrecision=precision,
            timeZone=zone.key if explicit or date else old["timeZone"],
        )
    record = {
        "protocol": "vec-memory/record@1",
        "kind": "vec-memory.observation",
        "schemaVersion": 2,
        "operation": "put",
        "key": key,
        "revision": previous.get("revision", 0) + 1,
        "references": refs[:1] + refs[-19:] if len(refs) > 20 else refs,
        "payload": payload,
    }
    observe(db, {"scope": m["scope"], "operationId": op, "record": record})
    return "written"
