"""
统计检验（步骤 53，阶段五）
=====================================
对 B8（本文方法）与其余各 primary 配置做成对比较（B4 人工上界按 profiles 标记排除）：

- 配对单位：同一 sample_id 在 3 个种子上的指标均值；
- 检验方法：scipy.stats.wilcoxon（双侧，不使用配对 t 检验）；
- 效应量：Cliff's δ = (P(x>y) − P(x<y))，x 为 B8、y 为对照配置；
- 多重比较：Holm-Bonferroni 校正（纯 Python 实现，不新增依赖），α=0.05；
- 配对样本不足（<5）或差值全 0（方差为 0）时如实记录 skipped 原因，不伪造。

输出 outputs/reports/significance.csv：
    comparison, metric, n_pairs, W, p_value, p_adjusted, cliffs_delta, significant, note

命令行:
    python -m scripts.statistical_tests
    python -m scripts.statistical_tests --configs B1,B8 --seeds 42,2024,2025
"""

from __future__ import annotations

import argparse
import csv
import itertools
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scipy import stats as scipy_stats

from config.experiment import ExperimentConfig, load_experiment_config
from config.profiles import PROFILES
from scripts.aggregate_results import filter_rows, load_run_rows
from utils.logger import get_logger

logger = get_logger(__name__)

TARGET_CONFIG = "B8"
METRICS = ["SC", "BC", "ER", "MS"]
MIN_PAIRS = 5  # wilcoxon 的最小可解释样本量


# ============================================================
# 1. 配对数据构建
# ============================================================
def build_paired_means(
    rows: Sequence[dict],
) -> Dict[Tuple[str, str], Dict[str, float]]:
    """
    构建 (config, sample_id) → 各指标跨种子均值（仅 status=completed）。

    返回:
        键 (config, sample_id)，值为 {metric: 均值}
    """
    buckets: Dict[Tuple[str, str], Dict[str, List[float]]] = {}
    for row in rows:
        if row["status"] != "completed":
            continue
        key = (row["config"], row["sample_id"])
        bucket = buckets.setdefault(key, {metric: [] for metric in METRICS})
        for metric in METRICS:
            bucket[metric].append(float(row[metric]))
    return {
        key: {metric: sum(values) / len(values) for metric, values in metrics.items()}
        for key, metrics in buckets.items()
    }


def primary_baselines(target: str = TARGET_CONFIG) -> List[str]:
    """参与显著性检验的对照配置：primary_comparison=True 且非目标（B4 自动排除）"""
    return [
        name
        for name, profile in PROFILES.items()
        if name != target and profile.primary_comparison
    ]


# ============================================================
# 2. 单对检验
# ============================================================
def cliffs_delta(x: Sequence[float], y: Sequence[float]) -> float:
    """Cliff's δ 效应量：(P(x>y) − P(x<y))，逐对计数"""
    wins = losses = 0
    for a, b in itertools.product(x, y):
        if a > b:
            wins += 1
        elif a < b:
            losses += 1
    total = len(x) * len(y)
    return (wins - losses) / total if total else 0.0


def wilcoxon_pair(x: Sequence[float], y: Sequence[float]) -> Tuple[Optional[float], Optional[float], str]:
    """
    Wilcoxon 符号秩检验（双侧）。

    返回:
        (W 统计量, p 值, skipped 原因)；正常时原因为空串
    """
    if len(x) < MIN_PAIRS:
        return None, None, f"n_pairs={len(x)} < {MIN_PAIRS}，样本不足"
    diffs = [a - b for a, b in zip(x, y)]
    if all(diff == 0 for diff in diffs):
        return None, None, "all zero differences（方差为 0，两组逐样本无差异）"
    try:
        result = scipy_stats.wilcoxon(list(x), list(y))
    except ValueError as exc:
        return None, None, f"wilcoxon 拒绝: {exc}"
    return float(result.statistic), float(result.pvalue), ""


# ============================================================
# 3. Holm-Bonferroni 校正（自实现，不新增 statsmodels 依赖）
# ============================================================
def holm_bonferroni(p_values: Sequence[float]) -> List[float]:
    """
    Holm-Bonferroni 校正后的 p 值（与输入同序）。

    算法：按 p 升序，第 i 个（0-based）校正为 max_累积((m−i)·p_(i))，再截断到 1。
    """
    m = len(p_values)
    order = sorted(range(m), key=lambda idx: p_values[idx])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, idx in enumerate(order):
        value = (m - rank) * p_values[idx]
        running_max = max(running_max, value)
        adjusted[idx] = min(1.0, running_max)
    return adjusted


# ============================================================
# 4. 主流程
# ============================================================
def run_tests(
    runs_dir: Path,
    output_csv: Path,
    configs: Optional[Sequence[str]] = None,
    seeds: Optional[Sequence[int]] = None,
    exp_config: Optional[ExperimentConfig] = None,
    target: str = TARGET_CONFIG,
) -> dict:
    """执行全部成对检验并落盘 significance.csv，返回汇总（供 CLI 与离线验收复用）"""
    exp = exp_config or load_experiment_config()
    rows = filter_rows(load_run_rows(runs_dir), configs, seeds)
    paired = build_paired_means(rows)

    baselines = [
        name for name in primary_baselines(target)
        if configs is None or name in {c.upper() for c in configs}
    ]

    records: List[dict] = []
    for baseline in baselines:
        for metric in METRICS:
            # 取两组都 completed 的样本交集做配对
            target_samples = {
                sample_id
                for (config, sample_id) in paired
                if config == target
            }
            baseline_samples = {
                sample_id
                for (config, sample_id) in paired
                if config == baseline
            }
            common = sorted(target_samples & baseline_samples)
            x = [paired[(target, sid)][metric] for sid in common]
            y = [paired[(baseline, sid)][metric] for sid in common]
            delta = cliffs_delta(x, y) if common else 0.0
            w_stat, p_value, note = wilcoxon_pair(x, y)
            records.append(
                {
                    "comparison": f"{target} vs {baseline}",
                    "metric": metric,
                    "n_pairs": len(common),
                    "W": w_stat,
                    "p_value": p_value,
                    "p_adjusted": None,
                    "cliffs_delta": round(delta, 4),
                    "significant": "",
                    "note": note,
                }
            )

    # Holm-Bonferroni 只对成功检验的子集校正
    valid_indices = [i for i, rec in enumerate(records) if rec["p_value"] is not None]
    if valid_indices:
        adjusted = holm_bonferroni([records[i]["p_value"] for i in valid_indices])
        for idx, adj in zip(valid_indices, adjusted):
            records[idx]["p_adjusted"] = round(adj, 6)
            records[idx]["significant"] = adj < exp.significance_alpha
    for rec in records:
        if rec["p_value"] is None:
            rec["significant"] = "skipped"

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "comparison", "metric", "n_pairs", "W", "p_value",
                "p_adjusted", "cliffs_delta", "significant", "note",
            ],
        )
        writer.writeheader()
        for rec in records:
            writer.writerow(
                {
                    key: ("" if rec[key] is None else rec[key])
                    for key in writer.fieldnames
                }
            )
    return {
        "output": str(output_csv),
        "comparisons": len(baselines),
        "tests": len(records),
        "skipped": sum(1 for rec in records if rec["p_value"] is None),
    }


def build_parser() -> argparse.ArgumentParser:
    exp = load_experiment_config()
    parser = argparse.ArgumentParser(description="Wilcoxon + Cliff's δ + Holm-Bonferroni（步骤 53）")
    parser.add_argument("--runs-dir", default=None, help="运行记录根目录")
    parser.add_argument("--output", default=str(exp.reports_dir / "significance.csv"),
                        help="输出 CSV（默认 outputs/reports/significance.csv）")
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
    summary = run_tests(runs_dir, output, configs, seeds)
    print(
        f"检验完成：{summary['comparisons']} 组对照 × {len(METRICS)} 指标，"
        f"共 {summary['tests']} 项（skipped {summary['skipped']}）→ {summary['output']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
