"""
贡献分解（步骤 58，阶段六）
=====================================
把 B8（JEMF 全流程）相对 B7（MuTAP 式近似）的总增益拆为三部分：

    ΔMS_total = MS_B8 − MS_B7
    ├── 幻觉过滤贡献   = MS_B8 − MS_B9（B9 = B8 w/o HF）
    ├── 联合筛选贡献   = MS_B8 − MS_B10（B10 = B8 w/o Selection）
    └── 双通道调度贡献 = ΔMS_total − (过滤贡献 + 筛选贡献)  [残差归因于调度/双反馈协同]

TC（token 成本）与用例数（num_tests）做同样的加减分解。

口径：
- 仅 status=completed 的样本；
- 每方法取 3 种子均值（与 statistical_tests.build_paired_means 一致）；
- 若 B9/B10 数据缺失，对应贡献记 NaN，note 列说明，不伪造。

输出 outputs/reports/contribution_decomposition.csv，列：
    metric, B7, B8, B9, B10, total_gain,
    hf_contrib, selection_contrib, routing_contrib,
    hf_pct, selection_pct, routing_pct, note

命令行:
    python -m scripts.contribution_decomp
    python -m scripts.contribution_decomp --runs-dir outputs/runs --output outputs/reports/contribution_decomposition.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.experiment import load_experiment_config
from utils.logger import get_logger

logger = get_logger(__name__)

# 分解的三个指标：MS / TC / num_tests
# num_tests 取 final_metrics 中的 passed_count + failed_count + xfailed_count（实际执行用例数）
METRICS = ["MS", "TC", "num_tests"]
_DEFAULT_SEEDS = (42, 2024, 2025)


# ============================================================
# 1. 记录加载（复用 aggregate_results 的扁平结构，额外抽取 num_tests）
# ============================================================
def _load_completed_rows(runs_dir: Path, seeds: Optional[Sequence[int]] = None) -> List[dict]:
    """
    扫描 runs_dir 下全部 samples/*.json，仅保留 status=completed 的样本。

    返回字段: config, sample_id, seed, MS, TC, num_tests
    """
    rows: List[dict] = []
    if not runs_dir.exists():
        logger.warning("runs 目录不存在: %s", runs_dir)
        return rows
    seed_set = {int(s) for s in seeds} if seeds else None
    for run_dir in sorted(runs_dir.iterdir()):
        if not run_dir.is_dir():
            continue
        samples_dir = run_dir / "samples"
        if not samples_dir.is_dir():
            continue
        for sample_file in sorted(samples_dir.glob("*.json")):
            try:
                payload = json.loads(sample_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("跳过损坏记录 %s: %s", sample_file, exc)
                continue
            if str(payload.get("status", "")) != "completed":
                continue
            metrics = payload.get("final_metrics") or {}
            sample = payload.get("sample") or {}
            seed = metrics.get("seed")
            if seed is None:
                parts = str(payload.get("run_id", run_dir.name)).split("_")
                seed = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
            if seed_set is not None and seed not in seed_set:
                continue
            passed = int(metrics.get("passed_count", 0) or 0)
            failed = int(metrics.get("failed_count", 0) or 0)
            xfailed = int(metrics.get("xfailed_count", 0) or 0)
            rows.append({
                "config": str(payload.get("config_name", "")),
                "sample_id": str(sample.get("sample_id", sample_file.stem)),
                "seed": seed,
                "MS": float(metrics.get("mutation_score", 0.0) or 0.0),
                "TC": float(metrics.get("token_cost", 0) or 0),
                "num_tests": float(passed + failed + xfailed),
            })
    return rows


def _per_config_sample_mean(rows: Sequence[dict]) -> Dict[Tuple[str, str], Dict[str, float]]:
    """
    按 (config, sample_id) 分组，对 MS/TC/num_tests 取跨种子均值。
    返回 {(config, sample_id): {metric: mean}}。
    """
    buckets: Dict[Tuple[str, str], Dict[str, List[float]]] = {}
    for row in rows:
        key = (row["config"], row["sample_id"])
        bucket = buckets.setdefault(key, {m: [] for m in METRICS})
        for metric in METRICS:
            bucket[metric].append(float(row[metric]))
    return {
        key: {m: statistics.fmean(vals) if vals else 0.0 for m, vals in metrics.items()}
        for key, metrics in buckets.items()
    }


# ============================================================
# 2. 贡献分解
# ============================================================
def _config_mean(paired: Dict[Tuple[str, str], Dict[str, float]], config: str) -> Optional[Dict[str, float]]:
    """某 config 跨样本均值；无样本返回 None"""
    values = [paired[(config, sid)] for sid in {k[1] for k in paired if k[0] == config}]
    if not values:
        return None
    return {m: statistics.fmean(v[m] for v in values) for m in METRICS}


def _safe_pct(part: float, total: float) -> float:
    """贡献百分比；total 为 0 时返回 NaN"""
    if total == 0 or math.isnan(total):
        return float("nan")
    return part / total * 100.0


def decompose(paired: Dict[Tuple[str, str], Dict[str, float]]) -> List[dict]:
    """
    对 MS / TC / num_tests 三指标做贡献分解。

    分解式:
        total_gain = B8 - B7
        hf_contrib = B8 - B9   （B9 = B8 关 HF）
        selection_contrib = B8 - B10  （B10 = B8 关筛选）
        routing_contrib = total_gain - hf_contrib - selection_contrib
    """
    b7 = _config_mean(paired, "B7")
    b8 = _config_mean(paired, "B8")
    b9 = _config_mean(paired, "B9")
    b10 = _config_mean(paired, "B10")

    records: List[dict] = []
    for metric in METRICS:
        v7 = b7[metric] if b7 else float("nan")
        v8 = b8[metric] if b8 else float("nan")
        v9 = b9[metric] if b9 else float("nan")
        v10 = b10[metric] if b10 else float("nan")

        notes: List[str] = []
        total_gain = v8 - v7 if not (math.isnan(v7) or math.isnan(v8)) else float("nan")

        if math.isnan(v9):
            hf = float("nan")
            notes.append("B9 缺失 → hf_contrib=NaN")
        else:
            hf = v8 - v9 if not math.isnan(v8) else float("nan")

        if math.isnan(v10):
            sel = float("nan")
            notes.append("B10 缺失 → selection_contrib=NaN")
        else:
            sel = v8 - v10 if not math.isnan(v8) else float("nan")

        if math.isnan(hf) or math.isnan(sel) or math.isnan(total_gain):
            routing = float("nan")
            notes.append("残差无法计算 → routing_contrib=NaN")
        else:
            routing = total_gain - hf - sel

        hf_pct = _safe_pct(hf, total_gain)
        sel_pct = _safe_pct(sel, total_gain)
        routing_pct = _safe_pct(routing, total_gain)

        records.append({
            "metric": metric,
            "B7": round(v7, 6) if not math.isnan(v7) else "",
            "B8": round(v8, 6) if not math.isnan(v8) else "",
            "B9": round(v9, 6) if not math.isnan(v9) else "",
            "B10": round(v10, 6) if not math.isnan(v10) else "",
            "total_gain": round(total_gain, 6) if not math.isnan(total_gain) else "",
            "hf_contrib": round(hf, 6) if not math.isnan(hf) else "",
            "selection_contrib": round(sel, 6) if not math.isnan(sel) else "",
            "routing_contrib": round(routing, 6) if not math.isnan(routing) else "",
            "hf_pct": round(hf_pct, 2) if not math.isnan(hf_pct) else "",
            "selection_pct": round(sel_pct, 2) if not math.isnan(sel_pct) else "",
            "routing_pct": round(routing_pct, 2) if not math.isnan(routing_pct) else "",
            "note": "; ".join(notes),
        })
    return records


# ============================================================
# 3. 主流程
# ============================================================
def run_decomposition(
    runs_dir: Path,
    output_csv: Path,
    seeds: Optional[Sequence[int]] = None,
) -> dict:
    """执行贡献分解并落盘，返回统计信息"""
    rows = _load_completed_rows(runs_dir, seeds=seeds)
    paired = _per_config_sample_mean(rows)
    records = decompose(paired)

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "metric", "B7", "B8", "B9", "B10", "total_gain",
        "hf_contrib", "selection_contrib", "routing_contrib",
        "hf_pct", "selection_pct", "routing_pct", "note",
    ]
    with output_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(records)

    configs_present = sorted({row["config"] for row in rows})
    return {
        "output": str(output_csv),
        "rows": len(rows),
        "configs": configs_present,
        "metrics": len(records),
    }


def build_parser() -> argparse.ArgumentParser:
    exp = load_experiment_config()
    parser = argparse.ArgumentParser(description="贡献分解：B8 相对 B7 的增益拆为 HF / 筛选 / 调度（步骤 58）")
    parser.add_argument("--runs-dir", default=None, help="运行记录根目录（默认 settings.path.runs_dir）")
    parser.add_argument("--output", default=str(exp.reports_dir / "contribution_decomposition.csv"),
                        help="输出 CSV（默认 outputs/reports/contribution_decomposition.csv）")
    parser.add_argument("--seeds", default=None, help="逗号分隔的种子过滤（默认全部）")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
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
    seeds = (
        [int(item.strip()) for item in args.seeds.split(",") if item.strip()]
        if args.seeds
        else None
    )
    summary = run_decomposition(runs_dir, output, seeds=seeds)
    print(
        f"贡献分解完成：{summary['rows']} 条成功记录，"
        f"配置 {summary['configs']} → {summary['output']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
