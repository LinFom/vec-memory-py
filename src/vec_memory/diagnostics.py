"""Local diagnostic evidence only. No provider requests or write-capable SQL."""

import json
from collections import Counter

from . import workspace
from .storage import doctor


def evidence_counts(db):
    missing = Counter()
    checked = Counter()

    def inspect(layer, chat, refs):
        for ref in refs:
            if ref.get("type") != "message":
                continue
            checked[layer] += 1
            row = db.execute(
                "SELECT scope_kind,scope_id FROM messages WHERE id=?", (ref["id"],)
            ).fetchone()
            if not row or ":".join(row) != chat:
                missing[layer] += 1

    for chat, raw in db.execute("SELECT chat,refs FROM claims"):
        inspect("claims", chat, json.loads(raw))
    for entry in workspace.load_state(db)["entries"].values():
        for ref in entry["evidence"]:
            inspect("workspace", ref.get("chatKey"), [ref])
    for stream, raw in db.execute("""SELECT stream,raw FROM journals WHERE stream IN
        ('recent-memory','temporal-memory','continuity-tasks','role-notes','relationships','experiences','observations','subject-transactions','legacy-subjects')"""):
        d = json.loads(raw)["data"]
        if stream == "relationships":
            for r in d["record"]["evidence"]:
                inspect(stream, r["chatKey"], [{"type": "message", "id": r["id"]}])
        elif stream in ("subject-transactions", "legacy-subjects"):
            for o in d["observations"]:
                for r in o["provenance"]:
                    inspect(stream, r.get("chatKey"), [r])
        elif stream == "observations":
            inspect(
                stream,
                d["chatKey"],
                [
                    {"type": "message", "id": ref["key"]["id"]}
                    for ref in d["record"].get("references", [])
                    if ref["relation"] == "vec-memory.evidence"
                ],
            )
        else:
            inspect(
                stream,
                d.get("chatKey"),
                [d["sourceRef"]]
                if stream == "temporal-memory"
                else d.get("sourceRefs", d.get("evidenceRefs", [])),
            )
    for chat, raw in db.execute("SELECT chat,record FROM observations"):
        inspect(
            "observations",
            chat,
            [
                {"type": "message", "id": r["key"]["id"]}
                for r in json.loads(raw).get("references", [])
                if r["relation"] == "vec-memory.evidence"
            ],
        )
    for chat, refs in db.execute("SELECT chat,refs FROM reflections"):
        inspect("reflections", chat, json.loads(refs))
    for chat, mid in db.execute("SELECT chat,message FROM statements"):
        inspect("statements", chat, [{"type": "message", "id": mid}])
    return {"checked": dict(checked), "missing": dict(missing)}


def report(db, space, index, encoder, enabled, provider=None):
    db.execute("BEGIN")
    result = doctor(db)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    checks = []

    def add(code, level, title, impact, **details):
        checks.append(
            {
                "code": code,
                "level": level,
                "title": title,
                "impact": impact,
                "evidence": details,
            }
        )

    if result["integrity"] != "ok":
        add(
            "SQLITE",
            "error",
            "存储完整性异常",
            "当前查询结果可能不完整。",
            result=result["integrity"],
        )
    fts = "message_fts" in tables
    if not fts:
        add("FTS_MISSING", "warning", "未建立全文索引", "原文查询需要扫描会话记录。")
    else:
        indexed = (
            db.execute("SELECT count(*) FROM message_fts_docsize").fetchone()[0]
            if "message_fts_docsize" in tables
            else None
        )
        if indexed != result["messages"] or "index_message" not in tables:
            add(
                "FTS_LAG",
                "error",
                "全文索引与消息不同步",
                "按关键词查询可能遗漏原话。",
                indexed=indexed,
                messages=result["messages"],
                trigger="index_message" in tables,
            )
    if "graph_snapshot" in tables:
        tail = db.execute(
            "SELECT coalesce(max(tail),0) FROM graph_snapshot"
        ).fetchone()[0]
        delta = db.execute(
            "SELECT count(*) FROM messages WHERE rowid>?", (tail,)
        ).fetchone()[0]
        if delta:
            add(
                "GRAPH_TAIL",
                "info",
                "关系图存在新消息",
                "查询时会合并尚未汇总的消息。",
                unindexed=delta,
            )
    pending = result["pending"]
    if pending:
        orphan = db.execute("""SELECT count(*) FROM jobs j LEFT JOIN messages m ON j.id=m.id
             WHERE j.state='pending' AND m.id IS NULL""").fetchone()[0]
        if orphan or not enabled:
            add(
                "QUEUE_BLOCKED",
                "error",
                "后台队列无法推进",
                "待加工消息尚未形成新认知。",
                pending=pending,
                missingMessages=orphan,
                workerEnabled=enabled,
            )
        else:
            add(
                "QUEUE_PENDING",
                "info",
                "有消息等待加工",
                "单次快照不能判断处理是否停滞。",
                pending=pending,
            )
    if index.error:
        add(
            "VECTOR_INDEX",
            "warning",
            "主向量索引不可用",
            "旧事件和小时摘要无法进行向量召回。",
            reason=index.error,
        )
    elif encoder and encoder.encoding != index.info.get("encoding"):
        add(
            "VECTOR_ENCODING",
            "warning",
            "嵌入模型与旧索引不匹配",
            "不能用当前模型直接查询旧向量。",
        )
    if not encoder:
        add("MODEL_OFFLINE", "info", "未启用远程嵌入", "只使用本地检索能力。")
    else:
        last = getattr(encoder, "last_request", None)
        failures = db.execute(
            "SELECT count(*) FROM recent_vectors WHERE encoding=? AND vector IS NULL",
            (encoder.encoding,),
        ).fetchone()[0]
        failures += db.execute(
            "SELECT count(*) FROM document_vectors WHERE encoding=? AND error IS NOT NULL",
            (encoder.encoding,),
        ).fetchone()[0]
        if failures or (last and last["error"]):
            add(
                "MODEL_FAILED",
                "warning",
                "最近一次嵌入调用失败或存在失败记录",
                "部分语义查询可能退回关键词检索。",
                lastRequest=last,
                retryRecords=failures,
            )
        elif not last:
            add(
                "MODEL_UNTESTED",
                "info",
                "尚无嵌入请求记录",
                "自检不会主动调用外部模型。",
            )
    jobs = dict(db.execute("SELECT status,count(*) FROM analysis_jobs GROUP BY status"))
    waiting = jobs.get("queued", 0) + jobs.get("running", 0)
    if jobs.get("failed") or (waiting and not (provider and enabled)):
        add(
            "ANALYSIS_BLOCKED",
            "warning",
            "模型加工有未完成任务",
            "原话仍可查询，部分事件和印象尚未形成。",
            **jobs,
        )
    work = dict(db.execute("SELECT status,count(*) FROM work GROUP BY status"))
    if work.get("failed") or (
        not enabled and (work.get("queued") or work.get("running"))
    ):
        add(
            "JOB_ISSUE",
            "warning",
            "有失败或停滞的手动任务",
            "请查看任务详情。自检不会重新运行任务。",
            **work,
        )
    refs = evidence_counts(db)
    if refs["missing"]:
        add(
            "MISSING_EVIDENCE",
            "error",
            "部分引用无法回查",
            "相关记忆缺少同会话原文，不能据此确认事实。",
            **refs["missing"],
        )
    if "legacy_projection" in tables:
        row = db.execute("SELECT report FROM legacy_projection LIMIT 1").fetchone()
        if row and (unresolved := json.loads(row[0]).get("unresolved")):
            add(
                "UNRESOLVED_PROFILE",
                "warning",
                "人物字段缺少唯一映射",
                "这些字段只保留在归档中，不参与召回。",
                count=unresolved,
            )
    return {
        **result,
        "space": space,
        "vectors": {**index.info, "error": index.error},
        "fts": fts,
        "claims": db.execute("SELECT count(*) FROM claims").fetchone()[0],
        "entities": db.execute("SELECT count(*) FROM entities").fetchone()[0],
        "checks": checks,
        "evidence": refs,
        "readOnly": True,
    }
