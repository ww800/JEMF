"""
系统稳定性体检（不只是"跑完了"，而是"跑得对、可续跑、不残留"）
=================================================================
对指定日期（或全部）的 run 目录做四层检查，输出一份可直接看的体检报告：

**第 1 层 · 进程**：是否有孤儿 python / pynguin 进程（父任务死后残留）

**第 2 层 · 状态**：
- `stale_running`：state 是 running 但早已没有进程在写它（被杀/崩溃后遗留）
  → 续跑会被 `.done` 挡住而跳过，是"静默缺失数据"的主要来源
- `completed` 但 `ER=0`：声称成功、生成的测试却一条都跑不过（假成功）

**第 3 层 · 断点一致性**（`.done` 与 states 谁说了算）：
- `dirty_done`：`.done` 里有这个 key，但 state 是 failed → 该撤回没撤回，续跑会跳过
- `ghost_done`：`.done` 有 key，但根本没有对应 state
- `unmarked`：state 已 completed，但 `.done` 里没有 → 下次会重复跑（浪费 token）

**第 4 层 · 执行证据**：超时取证条数、watchdog 触发次数（有没有"静默挂起"被抓住）

用法：
```bash
cd llm_test_gen
python -m scripts.stability_check                     # 全部 run
python -m scripts.stability_check --date 2026-11-18
python -m scripts.stability_check --date 2026-11-18 --out outputs/reports/STABILITY.md
```

判定口径：`clean` 无异常；`warn` 有可自愈问题（脏断点/漏标）；
`broken` 有 stale_running（数据缺失，必须 requeue 后补跑）。
"""

from __future__ import annotations

import argparse
import json
import subprocess
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

DEFAULT_RUNS = "outputs/runs"
DEFAULT_OUT = "outputs/reports/STABILITY.md"
TIMEOUT_INDEX = "outputs/logs/timeouts/index.jsonl"
DONE_STATUSES = {"completed", "success"}
# state 超过这么久没更新，就认为写它的进程已经没了
STALE_MINUTES = 10


def _orphan_processes() -> list[str]:
    """返回可疑的残留进程行（python / pynguin）。"""
    try:
        out = subprocess.run(
            ["tasklist"], capture_output=True, text=True, timeout=20, errors="ignore"
        ).stdout
    except Exception:  # noqa: BLE001
        try:
            out = subprocess.run(
                ["ps", "aux"], capture_output=True, text=True, timeout=20, errors="ignore"
            ).stdout
        except Exception:  # noqa: BLE001
            return []
    hits: list[str] = []
    for line in out.splitlines():
        low = line.lower()
        if ("python" in low or "pynguin" in low) and "stability_check" not in low:
            hits.append(line.strip()[:120])
    return hits


def _done_keys(path: Path) -> set[str]:
    if not path.exists():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line:
            keys.add(line)
    return keys


def _check_run(run_dir: Path, now: datetime, stale_minutes: int = STALE_MINUTES) -> dict:
    states_dir = run_dir / "states"
    result = {
        "run": run_dir.name,
        "tasks": 0,
        "completed": 0,
        "failed": 0,
        "skipped": 0,
        "running": 0,
        "stale_running": 0,
        "fake_success": 0,
        "dirty_done": 0,
        "ghost_done": 0,
        "unmarked": 0,
        "done_lines": 0,
        "stale_examples": [],
        "dirty_examples": [],
        "fake_examples": [],
    }
    if not states_dir.is_dir():
        return result

    done = _done_keys(run_dir / ".done")
    result["done_lines"] = len(done)
    state_keys: set[str] = set()

    for path in states_dir.glob("*.json"):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        result["tasks"] += 1
        status = state.get("status") or "?"
        sample = state.get("sample_id") or ""
        config = state.get("config_name") or ""
        key = f"{sample}::{config}"
        state_keys.add(key)

        if status in DONE_STATUSES:
            result["completed"] += 1
            if key not in done:
                result["unmarked"] += 1
            metrics = state.get("best_metrics") or {}
            er = metrics.get("executable_rate")
            passed = metrics.get("passed_count")
            if er == 0 and (passed in (0, None)):
                result["fake_success"] += 1
                if len(result["fake_examples"]) < 5:
                    result["fake_examples"].append(f"{sample} ({config})")
        elif status == "failed":
            result["failed"] += 1
            if key in done:
                result["dirty_done"] += 1
                if len(result["dirty_examples"]) < 5:
                    result["dirty_examples"].append(f"{sample} ({config})")
        elif status == "skipped":
            result["skipped"] += 1
        elif status in {"running", "pending"}:
            result["running"] += 1
            mtime = datetime.fromtimestamp(path.stat().st_mtime)
            if now - mtime > timedelta(minutes=stale_minutes):
                result["stale_running"] += 1
                if len(result["stale_examples"]) < 5:
                    result["stale_examples"].append(
                        f"{sample} ({config}) 最后更新 {mtime.strftime('%H:%M')}"
                    )

    result["ghost_done"] = len(done - state_keys)
    return result


def _timeout_evidence(date: Optional[str]) -> dict:
    path = Path(TIMEOUT_INDEX)
    if not path.exists():
        return {"total": 0, "by_label": {}, "by_sample": {}}
    labels: Counter = Counter()
    samples: Counter = Counter()
    total = 0
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        ts = str(record.get("ts") or "")
        if date and not ts.startswith(date):
            continue
        total += 1
        labels[record.get("label") or "?"] += 1
        context = record.get("context") or {}
        samples[f"{context.get('sample_id', '?')} ({context.get('config', '?')})"] += 1
    return {"total": total, "by_label": dict(labels), "by_sample": dict(samples)}


def _verdict(row: dict) -> tuple[str, str]:
    if row["stale_running"]:
        return "broken", f"stale_running={row['stale_running']}（数据缺口，需 requeue 后补跑）"
    problems = []
    if row["dirty_done"]:
        problems.append(f"dirty_done={row['dirty_done']}")
    if row["ghost_done"]:
        problems.append(f"ghost_done={row['ghost_done']}")
    if row["unmarked"]:
        problems.append(f"unmarked={row['unmarked']}")
    if row["fake_success"]:
        problems.append(f"fake_success={row['fake_success']}")
    if problems:
        return "warn", "，".join(problems)
    return "clean", "—"


def main() -> int:
    parser = argparse.ArgumentParser(description="系统稳定性体检")
    parser.add_argument("--runs", default=DEFAULT_RUNS)
    parser.add_argument("--date", default=None, help="只检查指定日期前缀，如 2026-11-18")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--stale-minutes", type=int, default=STALE_MINUTES)
    args = parser.parse_args()

    now = datetime.now()
    runs_root = Path(args.runs)
    run_dirs = [
        d for d in sorted(runs_root.iterdir())
        if d.is_dir() and (d / "states").is_dir() and not d.name.startswith("_")
        and (not args.date or d.name.startswith(args.date))
    ]
    if not run_dirs:
        print("[空] 没有匹配的 run 目录")
        return 1

    rows = [_check_run(d, now, args.stale_minutes) for d in run_dirs]
    evidence = _timeout_evidence(args.date)
    orphans = _orphan_processes()

    for row in rows:
        row["verdict"], row["reason"] = _verdict(row)

    counts = Counter(r["verdict"] for r in rows)
    total_tasks = sum(r["tasks"] for r in rows)
    total_done = sum(r["completed"] + r["failed"] + r["skipped"] for r in rows)
    closure = (total_done / total_tasks * 100) if total_tasks else 0.0

    print(f"run 目录 {len(rows)} 个，任务 {total_tasks} 个，收口 {total_done} 个（{closure:.1f}%）")
    print(f"孤儿进程 {len(orphans)} 个 | 超时取证 {evidence['total']} 条")
    print(f"判定：clean {counts.get('clean', 0)} / warn {counts.get('warn', 0)} / broken {counts.get('broken', 0)}")
    print()
    head = f"{'run':<52}{'task':>5}{'ok':>5}{'fail':>5}{'run':>5}{'stale':>6}{'fake':>5}{'dirty':>6}{'ghost':>6}{'unmk':>5}  判定"
    print(head)
    print("-" * len(head))
    for row in rows:
        if row["verdict"] == "clean" and not args.date:
            continue
        print(
            f"{row['run'][:50]:<52}{row['tasks']:>5}{row['completed']:>5}{row['failed']:>5}"
            f"{row['running']:>5}{row['stale_running']:>6}{row['fake_success']:>5}"
            f"{row['dirty_done']:>6}{row['ghost_done']:>6}{row['unmarked']:>5}  {row['verdict']}"
        )
        for detail in row["stale_examples"] + row["dirty_examples"] + row["fake_examples"]:
            print(f"    - {detail}")
    if orphans:
        print("\n[孤儿进程]")
        for line in orphans[:10]:
            print(f"  {line}")

    if evidence["total"]:
        print(f"\n[超时取证] {evidence['total']} 条：{evidence['by_label']}")
        for sample, count in sorted(evidence["by_sample"].items(), key=lambda kv: -kv[1])[:8]:
            print(f"  {sample} × {count}")

    # ---- 报告 ----
    lines = [
        "# 系统稳定性体检报告",
        "",
        f"> 生成时间 {now.strftime('%Y-%m-%d %H:%M')}　范围 `{args.date or '全部 run'}`",
        "> 由 `python -m scripts.stability_check` 生成。",
        "",
        "## 总览",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| run 目录 | {len(rows)} |",
        f"| 任务总数 | {total_tasks} |",
        f"| 收口数（completed+failed+skipped） | {total_done}（{closure:.1f}%） |",
        f"| 孤儿进程 | {len(orphans)} |",
        f"| 超时取证 | {evidence['total']} 条 |",
        f"| 判定 clean / warn / broken | {counts.get('clean', 0)} / {counts.get('warn', 0)} / {counts.get('broken', 0)} |",
        "",
        "## 判定口径",
        "",
        "- `broken`：存在 `stale_running`——state 卡在 running 但进程早没了，`.done` 会挡住续跑，**数据会静默缺失**；",
        "- `warn`：`dirty_done`（failed 却占着断点）、`ghost_done`（断点无对应 state）、`unmarked`（completed 但没写断点，会重复烧 token）、`fake_success`（声称成功但测试一条都跑不过）；",
        "- `clean`：四层检查全过。",
        "",
        "## 明细",
        "",
        "| run | 任务 | 完成 | 失败 | running | stale | 假成功 | 脏断点 | 幽灵断点 | 漏标 | 判定 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            f"| {row['run']} | {row['tasks']} | {row['completed']} | {row['failed']} | {row['running']} "
            f"| {row['stale_running']} | {row['fake_success']} | {row['dirty_done']} | {row['ghost_done']} "
            f"| {row['unmarked']} | {row['verdict']} |"
        )

    if evidence["total"]:
        lines += ["", "## 超时取证", "", "| 样本 | 次数 |", "| --- | --- |"]
        for sample, count in sorted(evidence["by_sample"].items(), key=lambda kv: -kv[1]):
            lines.append(f"| {sample} | {count} |")
        lines += ["", f"取证明细：`outputs/logs/timeouts/`（label 分布 {evidence['by_label']}）"]

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n[写出] {args.out}")
    return 0 if counts.get("broken", 0) == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
