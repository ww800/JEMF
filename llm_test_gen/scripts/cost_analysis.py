"""
成本分析（步骤 54，阶段五）
=====================================
报告各配置的 Token 成本与成本效率：

- TC 均值：每 config 全部样本的 token_cost 均值；
- 每提升 1 个百分点 MS 所需 token = TC_mean / (MS_mean × 100)（MS 为 0 时记空）；
- 相对 B1 的 TC 倍数 = TC_mean / TC_B1_mean（B1 缺失或 TC=0 时记空）；
- 幻觉过滤节约率 ρ = 1 − Cost_after / Cost_before：
  若运行记录的 final_metrics 中含过滤统计（savings_rate）则汇总均值，
  否则如实标记 unavailable（当前 Pipeline 未把过滤统计写入 RunRecord，
  ρ 数据缺口在报告中说明，不伪造数字）。

输出 outputs/reports/cost_analysis.csv。

命令行:
    python -m scripts.cost_analysis
    python -m scripts.cost_analysis --configs B1,B5,B8 --seeds 42
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.experiment import load_experiment_config
from config.profiles import list_profiles
from scripts.aggregate_results import filter_rows, load_run_rows
from utils.logger import get_logger

logger = get_logger(__name__)

BASELINE_CONFIG = "B1"


# ============================================================
# 1. 成本汇总
# ============================================================
def summarize_costs(rows: Sequence[dict], configs: Sequence[str]) -> List[dict]:
    """每 config 一行：TC 均值、MS 均值、token/MS 百分点、相对 B1 倍数、ρ"""
    tc_by_config = {
        config: [row["TC"] for row in rows if row["config"] == config]
        for config in configs
    }
    tc_b1 = statistics.fmean(tc_by_config.get(BASELINE_CONFIG, []) or []) \
        if tc_by_config.get(BASELINE_CONFIG) else None

    table: List[dict] = []
    for config in configs:
        subset = [row for row in rows if row["config"] == config]
        if not subset:
            continue
        tc_mean = statistics.fmean(row["TC"] for row in subset)
        ms_mean = statistics.fmean(row["MS"] for row in subset)
        token_per_ms_point = (
            round(tc_mean / (ms_mean * 100), 2) if ms_mean > 0 else ""
        )
        multiple = (
            round(tc_mean / tc_b1, 3) if (tc_b1 is not None and tc_b1 > 0) else ""
        )
        table.append(
            {
                "config": config,
                "n_runs": len(subset),
                "TC_mean": round(tc_mean, 2),
                "MS_mean": round(ms_mean, 4),
                "token_per_ms_point": token_per_ms_point,
                "TC_multiple_vs_B1": multiple,
                "rho_savings_rate": "unavailable",  # 默认；下文尝试用过滤统计覆盖
            }
        )
    return table


def attach_filter_savings(rows: Sequence[dict], table: List[dict], runs_dir: Path) -> str:
    """
    尝试从运行记录中汇总幻觉过滤节约率 ρ。

    数据源：records.jsonl / samples/*.json 中的 savings_rate 字段（当前 Pipeline
    未写入 → 返回 "unavailable" 说明）。若未来记录携带该字段，自动生效。
    """
    # final_metrics 中直接带 savings_rate 的情况（前向兼容）
    found: dict[str, List[float]] = {}
    for row in rows:
        value = row.get("savings_rate")
        if isinstance(value, (int, float)):
            found.setdefault(row["config"], []).append(float(value))
    if not found:
        # 尝试扫描 records.jsonl 里的扩展字段
        for run_dir in sorted(runs_dir.iterdir()) if runs_dir.exists() else []:
            records_file = run_dir / "records.jsonl"
            if not records_file.is_file():
                continue
            import json

            for line in records_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                value = payload.get("savings_rate")
                if isinstance(value, (int, float)):
                    found.setdefault(str(payload.get("config_name", "")), []).append(
                        float(value)
                    )
    if not found:
        return "unavailable: 运行记录未携带过滤统计（savings_rate），ρ 数据缺口已在报告中说明"

    for entry in table:
        values = found.get(entry["config"])
        if values:
            entry["rho_savings_rate"] = round(statistics.fmean(values), 4)
    return f"ok: 已按记录汇总 ρ（覆盖 {len(found)} 个配置）"


# ============================================================
# 2. 主流程
# ============================================================
def run_cost_analysis(
    runs_dir: Path,
    output_csv: Path,
    configs: Optional[Sequence[str]] = None,
    seeds: Optional[Sequence[int]] = None,
) -> dict:
    rows = filter_rows(load_run_rows(runs_dir), configs, seeds)
    order = [name for name in list_profiles() if not configs or name in
             {c.upper() for c in configs}]
    if not order:
        order = sorted({row["config"] for row in rows})
    table = summarize_costs(rows, order)
    rho_status = attach_filter_savings(rows, table, runs_dir)

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "config", "n_runs", "TC_mean", "MS_mean",
                "token_per_ms_point", "TC_multiple_vs_B1", "rho_savings_rate",
            ],
        )
        writer.writeheader()
        writer.writerows(table)
    return {
        "output": str(output_csv),
        "rows": len(table),
        "rho_status": rho_status,
    }


def build_parser() -> argparse.ArgumentParser:
    exp = load_experiment_config()
    parser = argparse.ArgumentParser(description="成本分析（步骤 54）")
    parser.add_argument("--runs-dir", default=None, help="运行记录根目录")
    parser.add_argument("--output", default=str(exp.reports_dir / "cost_analysis.csv"),
                        help="输出 CSV（默认 outputs/reports/cost_analysis.csv）")
    parser.add_argument("--configs", default=None, help="逗号分隔配置过滤")
    parser.add_argument("--seeds", default=None, help="逗号分隔种子过滤")
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.runs_dir:
        runs_dir = Path(args.runs_dir)
    else:
        from config.config import get_settings

        runs_dir = get_settings().path.runs_dir
    if not runs_dir.is_absolute():
        runs_dir = PROJECT_ROOT / runs_dir
    output = Path(args.output)
    if not output.is_absolute():
        output = PROJECT_ROOT / output
    configs = (
        [item.strip() for item in args.configs.split(",") if item.strip()]
        if args.configs
        else None
    )
    seeds = (
        [int(item.strip()) for item in args.seeds.split(",") if item.strip()]
        if args.seeds
        else None
    )
    summary = run_cost_analysis(runs_dir, output, configs, seeds)
    print(
        f"成本分析完成：{summary['rows']} 个配置 → {summary['output']}\n"
        f"  ρ 节约率状态: {summary['rho_status']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
