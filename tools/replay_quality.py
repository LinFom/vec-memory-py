"""Offline, snapshot-end evidence probes. Relevance requires separate blind labels."""

import argparse
import json
import random
import re
import secrets
from collections import Counter
from pathlib import Path

from bench_http import execute, run

from vec_memory.storage import connect, digest

OUT = Path("private/acceptance")
SYN = {
    "电脑": "计算机",
    "工作": "上班",
    "游戏": "打游戏",
    "图片": "照片",
    "手机": "移动电话",
    "视频": "影像",
    "吃饭": "用餐",
    "睡觉": "休息",
    "喜欢": "喜爱",
    "学习": "读书",
    "朋友": "好友",
}
PATTERNS = {
    "person": r"我(?:喜欢|觉得|想要|平时|一般|经常|最爱|最近)",
    "change": r"现在|以前|后来|之前|原来",
    "event": r"昨天|明天|今天|刚才|上次|终于",
    "relation": r"朋友|同学|家人|同事|队友|老师|室友",
    "correction": r"不是|不对|说错|改成|其实|纠正",
}


def cases(file, space):
    rng = random.Random(417)
    rows = []
    counts = Counter()
    used = set()
    with connect(file, space, readonly=True) as db:
        names = Counter(
            n
            for (raw,) in db.execute("SELECT data FROM entities")
            for n in set(json.loads(raw).get("surfaces", []))
            if re.fullmatch(r"[一-鿿]{2,10}", n)
        )
        ambiguous = sorted(
            [n for n, v in names.items() if v > 1], key=lambda n: (-len(n), n)
        )
        match = re.compile("|".join(map(re.escape, ambiguous))) if ambiguous else None
        n = db.execute("SELECT count(*) FROM messages").fetchone()[0]
        low, high = db.execute("SELECT min(time),max(time) FROM messages").fetchone()
        for i in rng.sample(range(1, n + 1), min(n, 120000)):
            row = db.execute(
                "SELECT id,scope_kind,scope_id,conversation,time,body,seq FROM messages WHERE rowid=?",
                (i,),
            ).fetchone()
            if not row:
                continue
            mid, kind, sid, conv, at, body, seq = row
            if not 5 <= len(body) <= 120 or not re.search("[一-鿿]{3}", body):
                continue
            options = {}
            if counts["homonym"] < 20 and match and (m := match.search(body)):
                options["homonym"] = m.group()
            if counts["paraphrase"] < 20:
                for word, syn in SYN.items():
                    if word in body and syn not in body:
                        options["paraphrase"] = syn
                        break
            for tag, pattern in PATTERNS.items():
                if counts[tag] < 20 and (m := re.search(pattern, body)):
                    words = re.findall("[一-鿿]{3,9}", body[max(0, m.start() - 1) :])
                    if words:
                        options[tag] = words[0]
            word = re.search("[一-鿿]{3,8}", body).group()
            if at < low + (high - low) * 0.25:
                options["historical"] = word
            if kind == "group":
                options["group"] = word
            options["absent"] = "缺失样本" + digest([space, i])[:16]
            for tag, q in options.items():
                if counts[tag] >= 20 or (sid, q) in used:
                    continue
                raw = db.execute(
                    "SELECT raw FROM journals WHERE stream='messages' AND seq=?", (seq,)
                ).fetchone()
                if json.loads(raw[0])["data"]["message"]["role"] != "user":
                    break
                if (
                    tag == "absent"
                    and db.execute(
                        "SELECT 1 FROM message_fts(?) LIMIT 1", (q,)
                    ).fetchone()
                ):
                    continue
                rows.append(
                    {
                        "tag": tag,
                        "expected": mid if tag != "absent" else None,
                        "snapshotEnd": high,
                        "timestamp": at,
                        "request": {
                            "query": q,
                            "scope": {"kind": kind, "id": sid},
                            "conversationId": conv,
                            "purpose": "query",
                            "agentView": True,
                            "preview": True,
                            "limit": 5,
                            "mode": "keyword",
                        },
                    }
                )
                used.add((sid, q))
                counts[tag] += 1
                break
            if len(rows) == 200:
                break
    print(space, dict(counts), flush=True)
    if len(rows) != 200:
        raise RuntimeError("insufficient independent evidence samples")
    return rows


def save(name, data):
    p = OUT / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=True, indent=2), encoding="utf8")
    tmp.replace(p)


def metrics(rows, outputs):
    ranks = []
    false = 0
    chars = 0
    for row, out in zip(rows, outputs, strict=True):
        items = out["items"][:5]
        chars += len(out.get("block", ""))
        if row["expected"] is None:
            false += bool(items)
            continue
        ranks.append(
            next(
                (
                    i
                    for i, item in enumerate(items, 1)
                    if any(
                        ref.get("id") == row["expected"]
                        or ref.get("messageId") == row["expected"]
                        for ref in item.get("sourceRefs", [])
                    )
                ),
                0,
            )
        )
    return {
        "evidenceHits": sum(bool(r) for r in ranks),
        "positives": len(ranks),
        "MRR": round(sum(1 / r for r in ranks if r) / len(ranks), 4),
        "absentNonempty": false,
        "meanCharacters": chars / len(rows),
    }


def compare(commands, token, space, file, mode="keyword"):
    if mode == "auto":
        rows = json.loads((OUT / (space + "-blind.json")).read_bytes())
        for row in rows:
            row.pop("candidates")
        if (
            digest(rows)
            != json.loads((OUT / (space + "-quality.json")).read_bytes())["sample"]
        ):
            raise ValueError("Source sample changed")
        for row in rows:
            row["request"]["mode"] = "auto"
    else:
        rows = cases(file, space)
    name = space if mode == "keyword" else space + "-auto"
    responses = {}
    report = {
        "sample": digest(rows),
        "n": len(rows),
        "mode": mode,
        "labelStatus": "unreviewed",
    }
    for key, cmd in commands.items():
        result = []
        execute(cmd, token, space, [r["request"] for r in rows], False, result.append)
        responses[key] = result
        report[key] = metrics(rows, result)
        report[key]["actualModes"] = dict(
            Counter(
                str(out.get("actualMode", {}).get(space, "unknown"))
                if isinstance(out.get("actualMode"), dict)
                else str(out.get("actualMode"))
                for out in result
            )
        )
        print(space, key, report[key], flush=True)
    blind = []
    keymap = []
    for i, r in enumerate(rows):
        order = ["python", "node"]
        secrets.SystemRandom().shuffle(order)
        keymap.append(order)
        blind.append({**r, "candidates": [responses[k][i]["items"][:5] for k in order]})
    save(name + "-blind.json", blind)
    save(name + "-key.json", keymap)
    save(name + "-quality.json", report)
    return report


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    parser = argparse.ArgumentParser()
    parser.add_argument("--auto", action="store_true")
    auto = parser.parse_args().auto
    summary = {}

    def replay(*args):
        return compare(*args, mode="auto" if auto else "keyword")

    for space in ("qq-main", "qq-secondary"):
        summary[space] = run(Path("private/bench-v1"), space, 1, replay=replay)
        save("recall-auto.json" if auto else "recall-quality.json", summary)
