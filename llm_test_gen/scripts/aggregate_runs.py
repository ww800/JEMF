"""
实验结果聚合（按 states/*.json 权威状态）
==========================================
把 `outputs/runs/<date>_<config>_<seed>_<model>/states/*.json` 汇总成
配置级（config × 五指标均值）与任务级明细两张 CSV。

为什么不直接读实验汇总 CSV：
- 汇总 CSV 是单次 run_experiment 的产物，断点续跑多轮时会被后来的轮次覆盖；
- `states/*.json` 是每个任务唯一落盘的权威状态，天然去重、天然支持多轮补齐。

用法：

```bash
cd llm_test_gen
python -m scripts.aggregate_runs                       # 默认积分通道模型
python -m scripts.aggregate_runs --model doubao-seed-evolving
python -m scripts.aggregate_runs --date 2026-11-17 --prefix wb_credits
```
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Optional

DEFAULT_RUNS = "outputs/runs"
DEFAULT_REPORT_DIR = "outputs/reports"
METRIC_KEYS = ("SC", "BC", "ER", "MS", "HR")
# 不同配置的成功态命名不同：B4 记 success，其余记 completed
DONE_STATUSES = {"completed", "success"}


def _load_states(
    runs_root: Path, date: str, model: Optional[str], seed: Optional[str] = None
) -> list[dict]:
    """读取指定日期（及渠道/种子）的全部任务状态"""
    rows: list[dict] = []
    for state_file in sorted(runs_root.glob(f"{date}_*/states/*.json")):
        run_name = state_file.parent.parent.name
        # 目录名形如 2026-11-17_B8_42_minimax-xxx，基线是 2026-11-17_B4_42（种子在末尾）
        if seed and not re.search(rf"_{re.escape(seed)}(_|$)", run_name):
            continue
        if model and model not in run_name:
            # B3/B4 与模型无关，任意种子下都要算进来（目录名形如 <date>_B3_<seed>）
            if not re.search(r"_(B3|B4)_\d+$", run_name):
                continue
        state = json.loads(state_file.read_text(encoding="utf-8"))
        metrics = state.get("best_metrics") or {}
        rows.append(
            {
                "config": state.get("config_name"),
                "sample": state.get("sample_id"),
                "status": state.get("status"),
                "rounds": state.get("rounds"),
                "SC": metrics.get("statement_coverage"),
                "BC": metrics.get("branch_coverage"),
                "ER": metrics.get("executable_rate"),
                "MS": metrics.get("mutation_score"),
                "HR": metrics.get("hallucination_rate"),
                "tests_total": metrics.get("total"),
                "tests_passed": metrics.get("passed_count"),
                "mutants": metrics.get("total_mutants"),
                "mutants_killed": metrics.get("killed_count"),
                "TC": state.get("token_used"),
                # 失败归因：pipeline 自 2026-11-18 起把 fail_reason 写进 state
                "fail_reason": state.get("fail_reason") or "",
                "last_stage": state.get("last_stage") or "",
            }
        )
    return rows


def _summarize(rows: list[dict], metric_scope: str = "completed") -> list[dict]:
    """
    按配置汇总五指标均值。

    metric_scope:
        completed（默认，论文口径）：SC/BC/MS/HR/TC 只用**成功完成任务**算均值，
            失败任务的 0 值/残留值不进入均值，失败情况由 success 列（如 2/3）单列体现；
        all：把所有有指标值的任务（含 failed）都算进去，仅用于对照/敏感性分析。

    例外：ER（可执行率）**始终按全部任务**计算，失败任务记 0。
    原因：ER 衡量"生成的测试能不能跑起来"，若只在成功任务上平均会恒为 1.000，
    完全失去区分度（实测 B1–B10 全部变 1.000）。
    """
    by_config: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_config[row["config"]].append(row)

    summary: list[dict] = []
    for config in sorted(by_config, key=lambda c: (len(c), c)):
        group = by_config[config]
        summary.append(_summarize_group(group, config, metric_scope))

        # B4 有效子集口径（2026-11-18）：人工测试只覆盖部分样本（自动抽取 +
        # 上游确实无用例），被 manual_test_not_found 跳过的样本会把 success 和
        # ER 大幅摊薄。单列一行 B4(sub)：只统计有人工测试的样本，与全集行并列。
        if config == "B4":
            valid = [
                r for r in group
                if not (r["status"] == "skipped" and "manual_test" in (r["fail_reason"] or ""))
            ]
            if 0 < len(valid) < len(group):
                summary.append(_summarize_group(valid, "B4(sub)", metric_scope))
    return summary


def _summarize_group(group: list[dict], config: str, metric_scope: str) -> dict:
    completed = [r for r in group if r["status"] in DONE_STATUSES]
    if metric_scope == "completed":
        measured = [r for r in completed if isinstance(r["SC"], (int, float))]
    else:
        measured = [r for r in group if isinstance(r["SC"], (int, float))]

    def avg(key: str) -> float:
        values = [r[key] for r in measured if isinstance(r[key], (int, float))]
        return round(sum(values) / len(values), 4) if values else 0.0

    # ER 特殊口径：全部任务参与，失败任务视为 0
    er_all = round(
        sum(r["ER"] for r in group if isinstance(r["ER"], (int, float))) / len(group), 4
    ) if group else 0.0

    row = {
        "config": config,
        "success": f"{len(completed)}/{len(group)}",
        **{key: avg(key) for key in METRIC_KEYS},
        "TC": avg("TC"),
    }
    row["ER"] = er_all
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description="聚合 states/*.json 生成配置级与任务级 CSV")
    parser.add_argument("--runs", default=DEFAULT_RUNS, help="run 目录根（默认 outputs/runs）")
    parser.add_argument("--out-dir", default=DEFAULT_REPORT_DIR, help="报告输出目录")
    parser.add_argument("--date", default=None, help="run 日期前缀，默认取 runs 下最新日期")
    parser.add_argument("--model", default="minimax-m3.1-flash", help="按模型名过滤，空串不过滤")
    parser.add_argument("--prefix", default="wb_credits", help="输出文件名前缀")
    parser.add_argument("--seed", default=None, help="只统计指定种子，如 42（默认全部）")
    parser.add_argument(
        "--metric-scope",
        choices=("completed", "all"),
        default="completed",
        help="指标均值范围：completed=只用成功任务（论文口径，默认）；all=含失败任务",
    )
    args = parser.parse_args()

    runs_root = Path(args.runs)
    if not runs_root.is_dir():
        raise SystemExit(f"run 目录不存在: {runs_root}")

    date = args.date
    if not date:
        # glob 命中的是 states 目录，run 名在父目录上
        dates = sorted({p.parent.name.split("_")[0] for p in runs_root.glob("*_*/states")})
        if not dates:
            raise SystemExit("没有任何 states 目录")
        date = dates[-1]

    rows = _load_states(runs_root, date, args.model or None, args.seed)
    if not rows:
        raise SystemExit(f"{date} 下没有匹配的任务状态")

    summary = _summarize(rows, args.metric_scope)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary_path = out_dir / f"{args.prefix}_summary.csv"
    detail_path = out_dir / f"{args.prefix}_detail.csv"

    with summary_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["config", "success", *METRIC_KEYS, "TC"]
        )
        writer.writeheader()
        writer.writerows(summary)

    with detail_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print(f"{'配置':<6}{'成功/总':<10}" + "".join(f"{k:<8}" for k in METRIC_KEYS) + f"{'TC':<10}")
    print("-" * 70)
    for line in summary:
        print(
            f"{line['config']:<6}{line['success']:<10}"
            + "".join(f"{line[k]:<8.3f}" for k in METRIC_KEYS)
            + f"{line['TC']:<10.0f}"
        )

    unfinished = [r for r in rows if r["status"] not in DONE_STATUSES]
    if unfinished:
        print("\n未完成任务：")
        for row in unfinished:
            print(f"  {row['config']:<4}{row['sample']}  → {row['status']}")
    print(f"\n已写出 {summary_path} 与 {detail_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
