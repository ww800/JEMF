"""
实验数据台账（DATA MANIFEST）生成器
===================================
扫描 `outputs/runs/*/states/*.json`，为每个 run 目录生成一行台账，自动标注
**该批数据是在哪一版代码上跑的**，避免论文/汇总时误用被 bug 污染的旧批次。

代码版本判定口径（2026-11-18 的四个修复时间点，按 state 文件的最后写入时间归类）：

- `pre-router-fix`    < 2026-11-18 15:49  缺 bug #23（R4 过早终止）+ bug #24（no_signal 明细丢失）
- `router-fixed`      15:49 – 16:42       已有 bug #23/#24 修复，但缺 patience 满分终止
- `patience-fixed`    16:42 – 17:29       有 #23/#24，patience 首版（含 UnboundLocalError 事故）
- `final`             >= 2026-11-18 17:29 全部修复（#21–#25 + patience + B4(sub)）

注意：B1/B2/B3/B4 不走路由迭代（单轮生成 / pynguin / 人工），bug #23/#24/patience
不影响它们的指标，旧批次仍可用；B5–B10 必须用 `final` 批次做对比。

用法：
```bash
cd llm_test_gen
python -m scripts.data_manifest                       # 输出 markdown + CSV
python -m scripts.data_manifest --out outputs/reports/DATA_MANIFEST.md
```
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional

DEFAULT_RUNS = "outputs/runs"
DEFAULT_OUT = "outputs/reports/DATA_MANIFEST.md"
DEFAULT_CSV = "outputs/reports/data_manifest.csv"
DONE_STATUSES = {"completed", "success"}

# 代码版本分界（本地时间，与 core/ 下文件的最后修改时间一致）
_EPOCHS = [
    (datetime(2026, 11, 18, 17, 29), "final"),
    (datetime(2026, 11, 18, 16, 42), "patience-fixed"),
    (datetime(2026, 11, 18, 15, 49), "router-fixed"),
]
_PRE = "pre-router-fix"

ROUTING_CONFIGS = {"B8", "B9", "B10"}


def _version_of(mtime: datetime) -> str:
    for cut, label in _EPOCHS:
        if mtime >= cut:
            return label
    return _PRE


def scan(runs_root: Path) -> list[dict]:
    rows: list[dict] = []
    for run_dir in sorted(runs_root.iterdir()):
        states_dir = run_dir / "states"
        if not states_dir.is_dir():
            continue
        if run_dir.name.startswith("_"):
            continue
        parts = run_dir.name.split("_")
        if len(parts) < 3:
            continue
        date, config, seed = parts[0], parts[1], parts[2]
        model = "_".join(parts[3:]) or "-"

        files = sorted(states_dir.glob("*.json"))
        if not files:
            continue

        status = Counter()
        mtimes: list[datetime] = []
        has_routing = 0
        resolutions = Counter()
        tokens: list[float] = []
        for path in files:
            mtimes.append(datetime.fromtimestamp(path.stat().st_mtime))
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            status[state.get("status") or "?"] += 1
            decisions = state.get("route_decisions") or []
            if decisions:
                has_routing += 1
                for d in decisions:
                    resolutions[d.get("resolution") or "?"] += 1
            tk = state.get("token_used")
            if isinstance(tk, (int, float)) and tk:
                tokens.append(tk)

        first, last = min(mtimes), max(mtimes)
        # 用最后写入时间判定版本（同一 run 目录内以最晚的一次为准）
        version = _version_of(last)
        done = sum(v for k, v in status.items() if k in DONE_STATUSES)
        rows.append(
            {
                "run": run_dir.name,
                "date": date,
                "config": config,
                "seed": seed,
                "model": model,
                "tasks": len(files),
                "completed": done,
                "failed": status.get("failed", 0),
                "skipped": status.get("skipped", 0),
                "first_state": first.strftime("%Y-%m-%d %H:%M"),
                "last_state": last.strftime("%Y-%m-%d %H:%M"),
                "code_version": version,
                "routing": "yes" if has_routing else ("-" if config not in ROUTING_CONFIGS else "no"),
                "avg_tokens": round(sum(tokens) / len(tokens), 0) if tokens else 0,
                "resolutions": " ".join(f"{k}:{v}" for k, v in resolutions.most_common(6)),
            }
        )
    return rows


def _verdict(row: dict) -> str:
    """论文口径可用性。"""
    config = row["config"]
    done_rate = row["completed"] / row["tasks"] if row["tasks"] else 0.0
    if config == "B3":
        if done_rate < 0.5:
            return "⚠ pynguin 环境限制（待服务器 py3.10/3.11）"
        return "✅ 可用（不受路由修复影响）"
    if config in {"B1", "B2"}:
        return "✅ 可用（单轮生成，不受路由修复影响）"
    if config == "B4":
        if row["skipped"] > row["tasks"] * 0.5:
            return "⚠ 人工测试覆盖不全，用 B4(sub) 口径"
        return "✅ 可用（不受路由修复影响）"
    if row["code_version"] == "final" and row["routing"] == "yes":
        return "✅ 主表可用"
    if row["code_version"] == "final":
        return "⚠ 终版代码但无路由决策，检查配置"
    return f"❌ 旧代码（{row['code_version']}），仅作历史对照"


def write_markdown(rows: list[dict], out: Path) -> None:
    by_batch = {}
    for row in rows:
        key = (row["date"], row["seed"], row["model"])
        by_batch.setdefault(key, []).append(row)

    lines = [
        "# 实验数据台账（DATA MANIFEST）",
        "",
        "> 由 `python -m scripts.data_manifest` 自动生成，勿手改。",
        "> 新增批次后重跑本命令即可刷新。",
        "",
        "## 推荐口径（论文主表）",
        "",
    ]
    final_batches: dict[tuple, list[dict]] = {}
    for row in rows:
        if row["code_version"] == "final" and row["routing"] == "yes":
            final_batches.setdefault((row["date"], row["seed"], row["model"]), []).append(row)
    if final_batches:
        best = max(
            final_batches.items(),
            key=lambda kv: (len({r["config"] for r in kv[1]}), sum(r["tasks"] for r in kv[1])),
        )
        (date, seed, model), group = best
        configs = ", ".join(sorted({r["config"] for r in group}, key=lambda c: (len(c), c)))
        tasks = sum(r["tasks"] for r in group)
        lines += [
            f"- **当前最新可用批次**：`{date}` · seed `{seed}` · `{model}` — {tasks} 任务，配置 {configs}",
            "- B1/B2/B4 可取任意批次（不受路由修复影响），B5–B10 必须取 `final` 批次。",
            "",
        ]
    else:
        lines += ["- 暂无 `final` 版本且带路由决策的批次。", ""]

    lines += [
        "## 代码版本图例",
        "",
        "| 版本 | 时间分界 | 含义 |",
        "| --- | --- | --- |",
        "| `final` | ≥ 11-18 17:29 | #21–#25 + patience 满分终止 + B4(sub) 口径，**B5–B10 只认这批** |",
        "| `patience-fixed` | 11-18 16:42–17:29 | 有 #23/#24，patience 首版（含 UnboundLocalError 事故批） |",
        "| `router-fixed` | 11-18 15:49–16:42 | 有 #23/#24，无 patience 闸门（token 偏高） |",
        "| `pre-router-fix` | < 11-18 15:49 | 缺 #23/#24，B8/B9/B10 的 SC 被 R4 过早终止压低 |",
        "",
        "## 批次清单",
        "",
        "### 按日期 / 种子 / 模型分组",
        "",
    ]
    for (date, seed, model), group in sorted(by_batch.items()):
        total_tasks = sum(r["tasks"] for r in group)
        versions = sorted({r["code_version"] for r in group})
        lines.append(f"#### {date} · seed {seed} · `{model}` — {total_tasks} 任务，版本 {', '.join(versions)}")
        lines.append("")
        lines.append("| 配置 | 任务 | 完成 | 失败 | 跳过 | 时间窗 | 代码版本 | 路由 | 均 token | 判定 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in sorted(group, key=lambda x: (len(x["config"]), x["config"])):
            lines.append(
                f"| {r['config']} | {r['tasks']} | {r['completed']} | {r['failed']} | {r['skipped']} "
                f"| {r['first_state'][5:]} → {r['last_state'][5:]} | {r['code_version']} "
                f"| {r['routing']} | {int(r['avg_tokens'])} | {_verdict(r)} |"
            )
        lines.append("")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"[写出] {out}")


def main() -> int:
    parser = argparse.ArgumentParser(description="生成实验数据台账")
    parser.add_argument("--runs", default=DEFAULT_RUNS)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--csv", default=DEFAULT_CSV)
    args = parser.parse_args()

    rows = scan(Path(args.runs))
    if not rows:
        print("[空] 没有扫描到 run 目录")
        return 1

    for row in rows:
        row["verdict"] = _verdict(row)

    write_markdown(rows, Path(args.out))

    csv_path = Path(args.csv)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"[写出] {csv_path}")

    counts = Counter(r["verdict"][:1] for r in rows)
    print(f"[汇总] run 目录 {len(rows)} 个：可用 {counts.get('✅', 0)} / 警告 {counts.get('⚠', 0)} / 历史 {counts.get('❌', 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
