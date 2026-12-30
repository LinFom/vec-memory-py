"""Score exact message references separately from offline, blinded relevance labels."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from vec_memory.storage import connect, digest

OUT = Path("private/acceptance")


def aggregate(rows):
    n = len(rows)
    relevant = sum(sum(v > 0 for v in labels) for labels, expected in rows)
    positives = sum(expected for _, expected in rows)
    ranks = [
        next((i for i, v in enumerate(labels, 1) if v > 0), 0)
        for labels, expected in rows
        if expected
    ]
    return {
        "n": n,
        "precisionAt5": relevant / (5 * n) if n else None,
        "recallAt5": sum(len({v for v in labels if v > 0}) for labels, _ in rows)
        / positives
        if positives
        else None,
        "MRR": sum(1 / i for i in ranks if i) / len(ranks) if ranks else None,
        "incorrectQueries": sum(0 in labels for labels, _ in rows),
        "outdatedQueries": sum(-1 in labels for labels, _ in rows),
        "identityErrors": sum(-2 in labels for labels, _ in rows),
    }


def score(space, mode):
    name = space + mode
    rows = json.loads((OUT / (name + "-blind.json")).read_bytes())
    keys = json.loads((OUT / (name + "-key.json")).read_bytes())
    summary = json.loads((OUT / (name + "-quality.json")).read_bytes())
    assert (
        digest([{k: v for k, v in r.items() if k != "candidates"} for r in rows])
        == summary["sample"]
    )
    assert len(rows) == len(keys) == 200
    template = []
    evidence = defaultdict(list)
    windows = defaultdict(int)
    with connect(
        Path("private/bench-v1") / space / "python/memory.sqlite", space, readonly=True
    ) as db:
        for row, order in zip(rows, keys, strict=True):
            assert sorted(order) == ["node", "python"]
            req = row["request"]
            scope = req["scope"]
            chat = scope["kind"] + ":" + scope["id"]
            expected = row["expected"]
            source = None
            if expected:
                source, ts = db.execute(
                    "SELECT body,time FROM messages WHERE id=? AND scope_kind=? AND scope_id=? AND conversation=?",
                    (expected, scope["kind"], scope["id"], req["conversationId"]),
                ).fetchone()
                assert ts == row["timestamp"] and ts <= row["snapshotEnd"]
            candidates = []
            for key, items in zip(order, row["candidates"], strict=True):
                labels = []
                covered = False
                for item in items:
                    refs = item.get("sourceRefs", [])
                    labels.append(
                        int(
                            bool(expected)
                            and any(
                                ref.get("type") == "message"
                                and ref.get("id") == expected
                                and ref.get("chatKey") == chat
                                for ref in refs
                            )
                        )
                    )
                    if expected and any(
                        ref.get("type") == "window"
                        and ref.get("chatKey") == chat
                        and (ref.get("fromTs") or 0)
                        <= row["timestamp"]
                        <= (ref.get("toTs") or 0)
                        for ref in refs
                    ):
                        covered = True
                windows[key] += covered
                evidence[key].append((labels, int(expected is not None)))
                candidates.append([i["text"] for i in items])
            template.append(
                {
                    "id": digest([row, order]),
                    "query": req["query"],
                    "tag": row["tag"],
                    "source": source,
                    "answers": candidates,
                    "expectedCount": int(expected is not None),
                    "labels": [[None] * len(v) for v in candidates],
                    "reviewed": False,
                }
            )
    version = digest(template)[:16]
    file = OUT / (name + "-review-" + version + ".json")
    if not file.exists():
        file.write_text(
            json.dumps(template, ensure_ascii=False, indent=2),
            encoding="utf8",
            errors="backslashreplace",
        )
    reviewed = json.loads(file.read_bytes())
    grades = defaultdict(list)
    for fresh, row, order in zip(template, reviewed, keys, strict=True):
        for k in ("id", "query", "source", "answers", "tag"):
            if row[k] != fresh[k]:
                raise ValueError("Review inputs changed")
        if row["reviewed"] is not True:
            continue
        n = row["expectedCount"]
        if type(n) != int or n < 0:
            raise ValueError("Invalid target count")
        for key, answers, labels in zip(
            order, row["answers"], row["labels"], strict=True
        ):
            if len(labels) != len(answers) or not all(
                type(v) == int and -2 <= v <= n for v in labels
            ):
                raise ValueError("Each answer requires a valid label")
            grades[key].append((labels, n))
    return {
        "sample": summary["sample"],
        "reviewFile": file.name,
        "directEvidence": {
            k: {
                metric: value
                for metric, value in aggregate(v).items()
                if metric in ("n", "precisionAt5", "recallAt5", "MRR")
            }
            for k, v in evidence.items()
        },
        "estimatedTokens": {
            k: round(summary[k]["meanCharacters"] / 2.5, 1) for k in keys[0]
        },
        "windowContainsTimestamp": dict(windows),
        "reviewed": len(grades.get("node", [])),
        "relevance": {k: aggregate(v) for k, v in grades.items()},
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--keyword-only", action="store_true")
    args = p.parse_args()
    report = {}
    for mode in [""] if args.keyword_only else ["", "-auto"]:
        for space in ("qq-main", "qq-secondary"):
            result = score(space, mode)
            report[space + mode] = result
            print(
                space, mode, result["directEvidence"], result["windowContainsTimestamp"]
            )
    (OUT / "scores.json").write_text(json.dumps(report, indent=2), encoding="utf8")
