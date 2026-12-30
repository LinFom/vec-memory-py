"""Run selected acceptance stages and preserve independent, resumable evidence."""

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "private/acceptance"
SPACES = ("qq-main", "qq-secondary")
PY = sys.executable


def catalog(plugin):
    def tool(name, *args):
        return [PY, "tools/" + name + ".py", *map(str, args)]

    jobs = {
        "T1.tests": [PY, "-m", "pytest", "-q", "--tb=short"],
        "T1.lint": ["uv", "run", "--frozen", "ruff", "check"],
        "T1.format": ["uv", "run", "--frozen", "ruff", "format", "--check"],
        "T2.contracts": tool("check_contracts"),
        "T2.migrate": tool("check_service"),
        "T2.portable": tool("check_portable"),
        "T2.people": tool("check_people"),
        "T2.observations": tool(
            "check_observations",
            "../vec-memory/src/standalone/observations.mjs",
            *[f"private/{s}.sqlite" for s in SPACES],
        ),
        "T2.graph": tool("check_graph"),
        "T3.labelled": tool("check_labelled"),
        "T3.replay": [
            "uv",
            "run",
            "--with",
            "psutil",
            "python",
            "tools/replay_quality.py",
        ],
        "T3.auto": [
            "uv",
            "run",
            "--with",
            "psutil",
            "python",
            "tools/replay_quality.py",
            "--auto",
        ],
        "T3.score": tool("score_replay"),
        "T4.cognition": [
            PY,
            "-m",
            "pytest",
            "-q",
            "tests/test_cognition.py",
            "tests/test_reflection.py",
            "tests/test_acceptance.py::test_120_cognition_timelines",
        ],
        "T5.isolation": [
            PY,
            "-m",
            "pytest",
            "-q",
            "tests/test_service.py",
            "tests/test_diagnostics.py",
            "tests/test_acceptance.py::test_1000_read_only_checks",
        ],
        "T6.http": [
            "uv",
            "run",
            "--with",
            "psutil",
            "python",
            "tools/bench_http.py",
            "--output",
            str(OUT),
        ],
        "T6.load": ["uv", "run", "--with", "psutil", "python", "tools/check_load.py"],
        "T7.faults": [
            PY,
            "-m",
            "pytest",
            "-q",
            "tests/test_backup.py",
            "tests/test_work.py",
            "tests/test_vectors.py",
            "tests/test_acceptance.py::test_interrupted_archive_never_publishes_partial_state",
            "tests/test_acceptance.py::test_writer_contention_retry",
            "tests/test_acceptance.py::test_killed_writer_recovery",
            "tests/test_acceptance.py::test_sqlite_full_rolls_back_whole_batch",
        ],
        "T7.rollback": tool("check_rollback"),
        "T8.autostart": tool("check_autostart", plugin / "index.js"),
        "T8.bridge": [
            "uv",
            "run",
            "--with",
            "playwright",
            "python",
            "tools/bridge.py",
            str(plugin / "protocol-v1.mjs"),
            "--managed",
            "--ui",
        ],
        "T8.hook": tool("check_hook", plugin / "index.js"),
    }
    for space in SPACES:
        jobs["T2.vectors-" + space] = tool(
            "check_vectors", "private/" + space, "private/" + space + ".sqlite"
        )
        jobs["T7.backup-" + space] = tool(
            "check_backup", "private/" + space + ".sqlite", space
        )
    return jobs


def save(name, data):
    path = OUT / name
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(path)


def read(name):
    p = OUT / name
    return json.loads(p.read_bytes()) if p.exists() else {}


def performance():
    data = {}
    for sid in SPACES:
        raw = read(sid + "-5-http-v2.json")
        if not raw or any(len(raw[k]) != 5 for k in ("node", "python")):
            continue
        summary = {}
        for name in ["node", "python"]:
            runs = raw[name]
            if runs[-1].get("queries") != 200:
                raise ValueError("incorrect sample count")
            summary[name] = {
                k: statistics.median(r[k] for r in runs)
                for k in ("ready_ms", "first_ms")
            }
            summary[name].update(
                p95_ms=runs[-1]["p95_ms"],
                tree_peak_mib=max(r["tree_peak_mib"] for r in runs),
            )
        ratio = {
            k: round(summary["python"][k] / v, 5) for k, v in summary["node"].items()
        }
        data[sid] = {
            **summary,
            "pythonOverNode": ratio,
            "noRegression": max(ratio.values()) <= 1 and min(ratio.values()) <= 0.8,
        }
    return {
        "keyword": data,
        "load": read("load.json"),
        "endurance": read("endurance.json"),
        "hybrid": "pending",
    }


def report(results):
    perf = performance()
    save("performance.json", perf)
    for prefix, file in [("T2.", "compatibility.json"), ("T7.", "recovery.json")]:
        save(file, {k: v for k, v in results.items() if k.startswith(prefix)})
    text = [
        "# 本地验收记录",
        "",
        "仅记录实际执行过的测试。未列出的检查没有本次结果。",
        "",
        "| 检查 | 状态 | 耗时（秒） |",
        "|---|---|---:|",
    ]
    for k, row in sorted(results.items()):
        text.append(f"| {k} | {row['status']} | {row.get('seconds', '')} |")
    for path, label in (
        ("recall-quality.json", "关键词"),
        ("recall-auto.json", "离线自动模式"),
    ):
        for sid, entry in read(path).items():
            text.append(
                f"\n{sid} {label}目标消息直接引用次数 "
                + "，".join(
                    f"{name} {entry[name]['evidenceHits']}/{entry[name]['positives']}"
                    for name in ("node", "python")
                )
            )
    scores = read("scores.json")
    if scores:
        text.append(
            f"\n盲评进度 {sum(v['reviewed'] for v in scores.values())}/{200 * len(scores)} 组输出。"
        )
    for sid, value in perf["keyword"].items():
        text.append(f"\n{sid} 关键词性能门槛通过情况 {value['noRegression']}")
    if perf["endurance"]:
        stats = perf["endurance"]
        text.append(
            f"\n稳定性测试写入 {stats.get('written', 0)} 条，已运行 {stats['elapsedSeconds']:.0f} 秒，完成 {stats['checks']} 次周期查询。"
        )
    text.append(
        "\n稳定性测试完成情况 " + str(perf["endurance"].get("complete", "未运行"))
    )
    text.append(
        "\n自动证据匹配不能代替语义盲评。在线混合检索、完整增量回退和生产切换需另行验收。"
    )
    (OUT / "test-report.md").write_text("\n".join(text), encoding="utf8")


def main():
    os.chdir(ROOT)
    parser = argparse.ArgumentParser()
    parser.add_argument("stages", nargs="*")
    parser.add_argument(
        "--plugin",
        type=Path,
        default=Path("../linfun-agent/plugins/memory-vec"),
    )
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = catalog(args.plugin.resolve())
    results = read("runs.json")
    if args.report:
        report(results)
        return
    stages = args.stages or ([] if args.retry else ["T1"])
    for name in stages:
        if name not in jobs and name not in {k.split(".")[0] for k in jobs}:
            parser.error("Unknown job " + name)
    failed = False
    for name, cmd in jobs.items():
        if stages and not any(name == s or name.startswith(s + ".") for s in stages):
            continue
        if args.retry and results.get(name, {}).get("status") not in (
            "failed",
            "interrupted",
            "running",
        ):
            continue
        start = time.monotonic()
        row = {"status": "running", "started": time.time()}
        results[name] = row
        save("runs.json", results)
        print(name, flush=True)
        try:
            with (OUT / (name + ".log")).open("wb") as log:
                result = subprocess.run(
                    cmd,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                    env={**os.environ, "PYTHONUTF8": "1", "PYTHONOPTIMIZE": "0"},
                )
            row["status"] = "passed" if result.returncode == 0 else "failed"
            failed |= bool(result.returncode)
        except OSError as exc:
            row.update(status="failed", error=type(exc).__name__)
            failed = True
        except KeyboardInterrupt:
            row["status"] = "interrupted"
            raise
        finally:
            row["seconds"] = round(time.monotonic() - start, 2)
            save("runs.json", results)
            report(results)
        print(row["status"], flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
