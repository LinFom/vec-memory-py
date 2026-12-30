"""Compare current Node and Python scene recall with frozen local data only."""

import json
from pathlib import Path

from check_contracts import node

from vec_memory.archive import trace
from vec_memory.channel import anchors, impressions
from vec_memory.storage import connect
from vec_memory.workspace import load_state, query

JS = """
import {channelImpression} from './src/standalone/channel-impression.mjs';
import fs from 'node:fs';
const {entries,chatKey,now,rows,sources,turns}=JSON.parse(fs.readFileSync(0,'utf8'));
const result=turns.map(turn=>channelImpression({turn,chatKey,now,entries,lookup:id=>sources[id],history:()=>rows}));
console.log(JSON.stringify(result));
"""


def run(space):
    total = hits = rooms = 0
    with connect(Path("private") / (space + ".sqlite"), space, readonly=True) as db:
        state = load_state(db)
        now = db.execute("SELECT max(time) FROM messages").fetchone()[0]
        for chat in sorted({e["sourceScope"] for e in state["entries"].values()}):
            kind, sid = chat.split(":", 1)
            if kind not in ("group", "channel"):
                continue
            scope = {"kind": kind, "id": sid}
            entries = query(
                state, {"action": "query", "scope": scope, "sceneId": chat}
            )["entries"]
            sources = {}
            for e in entries:
                for ref in e["evidence"]:
                    mid = ref["id"]
                    if msgs := trace(db, "messages", mid):
                        sources[mid] = msgs[0]
            rows = []
            for raw, payload in db.execute(
                """SELECT j.raw,m.payload FROM messages m LEFT JOIN journals j
              ON j.stream='messages' AND j.seq=m.seq WHERE scope_kind=? AND scope_id=? AND conversation=? AND time<=?
              ORDER BY time DESC LIMIT 60000""",
                (kind, sid, chat, now),
            ):
                rows.append(
                    json.loads(raw)["data"]["message"] if raw else json.loads(payload)
                )
            turns = ["你对这个群有什么印象？", "你对这个群里的小明有什么印象？", "早安"]
            turns.extend(
                t + "是什么梗"
                for t in list(
                    dict.fromkeys(t for e in entries for t in anchors(e["text"]))
                )[:6]
            )
            expected = node(
                JS,
                {
                    "entries": entries,
                    "chatKey": chat,
                    "now": now,
                    "rows": rows[::-1],
                    "sources": sources,
                    "turns": turns,
                },
            )
            rooms += 1
            for turn, want in zip(turns, expected, strict=True):
                got = impressions(db, scope, chat, turn, now)
                assert got == [(r["id"], r["text"], r["sourceRefs"]) for r in want], (
                    space,
                    rooms,
                    total,
                    len(got),
                    len(want),
                )
                total += 1
                hits += bool(got)
    print(space, rooms, "rooms", total, "queries", hits, "nonempty", flush=True)


if __name__ == "__main__":
    for space in ("qq-main", "qq-secondary"):
        run(space)
