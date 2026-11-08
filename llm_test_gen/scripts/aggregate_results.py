"""
指标汇总 / 失败归因 / 分组统计（步骤 50～52，阶段五）
=====================================
扫描 outputs/runs/ 下所有运行的样本级 RunRecord（samples/*.json），汇总输出：

1. summary_all.csv（步骤 50 全样本口径）：
   每 config 的 SC/BC/ER/MS/HR/TC 均值±标准差、成功率、平均轮次；
2. summary_success.csv（步骤 50 成功样本口径）：仅 status=completed 的同口径表；
3. failure_attribution.csv（步骤 51）：
   按 fail_reason 分类（超时 / Token 预算耗尽 / 无法生成 / 执行持续失败 / 其他）
   计数与占比；
4. group_by_loc.csv / group_by_cc.csv（步骤 52）：
   loc 小/中/大 与 cc ≤5/5~10/>10 分组内各 config 指标 + 相对 B7 的增益
   （分组边界由 config/experiment.py 提供，支持 EXP_ 环境变量覆盖）。

命令行:
    python -m scripts.aggregate_results
    python -m scripts.aggregate_results --configs B1,B8 --seeds 42,2024 --runs-dir outputs/runs
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.experiment import ExperimentConfig, load_experiment_config
from config.profiles import list_profiles
from utils.logger import get_logger

logger = get_logger(__name__)

METRIC_KEYS = ["SC", "BC", "ER", "MS", "HR", "TC"]
_FINAL_METRIC_MAP = {
    "SC": "statement_coverage",
    "BC": "branch_coverage",
    "ER": "executable_rate",
    "MS": "mutation_score",
    "HR": "hallucination_rate",
    "TC": "token_cost",
}


# ============================================================
# 1. 失败归因分类（步骤 51 口径，run_experiment 落盘时复用）
# ============================================================
def classify_fail_reason(reason: object) -> str:
    """
    把 fail_reason 归为五类：timeout / budget_exhausted / generation_failed /
    persistent_failure / other。

    口径（对应论文失败归因表）：
    - timeout：pytest/生成超时；
    - budget_exhausted：Token 预算耗尽；
    - generation_failed：无法生成（LLM 不可用 / 空响应 / 无可用代码）；
    - persistent_failure：执行持续失败（反馈闭环跑完仍未通过）；
    - other：其余（含样本加载异常等）。
    """
    text = str(reason or "").strip()
    if not text:
        return "other"
    lowered = text.lower()
    if "timeout" in lowered or "超时" in lowered:
        return "timeout"
    if "budget" in lowered or "预算" in lowered:
        return "budget_exhausted"
    if any(
        key in lowered
        for key in (
            "empty_llm_response",
            "llm_error",
            "llm_client_not_available",
            "empty_feedback",
            "无法生成",
            "modulenotfound",
            "no module named",
        )
    ):
        return "generation_failed"
    if any(
        key in lowered
        for key in ("persistent", "持续失败", "assertionerror", "execution_still_failing")
    ):
        return "persistent_failure"
    return "other"


FAIL_CATEGORIES = [
    "timeout",
    "budget_exhausted",
    "generation_failed",
    "persistent_failure",
    "other",
]


# ============================================================
# 2. 记录加载
# ============================================================
def load_run_rows(runs_dir: Path) -> List[dict]:
    """
    扫描 runs_dir 下全部运行的样本级 RunRecord（samples/*.json）为扁平行。

    返回字段:
        run_id / config / seed / sample_id / status / fail_reason /
        SC / BC / ER / MS / HR / TC / rounds / loc / cc / complexity_level / project
    """
    rows: List[dict] = []
    if not runs_dir.exists():
        logger.warning("runs 目录不存在: %s", runs_dir)
        return rows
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
            metrics = payload.get("final_metrics") or {}
            sample = payload.get("sample") or {}
            seed = metrics.get("seed")
            if seed is None:
                # 兜底：run_id = 日期_配置_种子[_模型]
                parts = str(payload.get("run_id", run_dir.name)).split("_")
                seed = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else ""
            row = {
                "run_id": payload.get("run_id", run_dir.name),
                "config": payload.get("config_name", ""),
                "seed": seed,
                "sample_id": sample.get("sample_id", sample_file.stem),
                "status": payload.get("status", ""),
                "fail_reason": metrics.get("fail_reason") or "",
                "rounds": int(metrics.get("rounds", len(payload.get("rounds") or []))),
                "loc": int(sample.get("loc", 0) or 0),
                "cc": int(sample.get("cyclomatic_complexity", 0) or 0),
                "complexity_level": sample.get("complexity_level", ""),
                "project": sample.get("project", ""),
                "model_name": payload.get("model_name", ""),
            }
            for key, metric_name in _FINAL_METRIC_MAP.items():
                value = metrics.get(metric_name, 0.0)
                row[key] = float(value or 0.0)
            rows.append(row)
    return rows


def filter_rows(
    rows: Sequence[dict],
    configs: Optional[Sequence[str]] = None,
    seeds: Optional[Sequence[int]] = None,
) -> List[dict]:
    """按 config / seed 过滤记录行"""
    result = list(rows)
    if configs:
        wanted = {name.strip().upper() for name in configs}
        result = [row for row in result if str(row["config"]).upper() in wanted]
    if seeds:
        wanted_seeds = {int(item) for item in seeds}
        result = [row for row in result if row["seed"] in wanted_seeds]
    return result


# ============================================================
# 3. 汇总统计（步骤 50）
# ============================================================
def _mean_std(values: Sequence[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = statistics.fmean(values)
    std = statistics.stdev(values) if len(values) > 1 else 0.0
    return mean, std


def summarize(rows: Sequence[dict], configs: Sequence[str]) -> List[dict]:
    """
    每 config 一行：n、成功率、平均轮次、六项指标的 mean±std。
    成功率口径：status=completed 占比（rows 为成功子集时恒为 1）。
    """
    table: List[dict] = []
    for config in configs:
        subset = [row for row in rows if row["config"] == config]
        if not subset:
            continue
        total = len(subset)
        success = sum(1 for row in subset if row["status"] == "completed")
        entry: Dict[str, object] = {
            "config": config,
            "n_runs": total,
            "n_success": success,
            "success_rate": round(success / total, 4) if total else 0.0,
            "rounds_mean": round(
                statistics.fmean(row["rounds"] for row in subset), 3
            ),
        }
        for key in METRIC_KEYS:
            mean, std = _mean_std([row[key] for row in subset])
            entry[f"{key}_mean"] = round(mean, 4)
            entry[f"{key}_std"] = round(std, 4)
        table.append(entry)
    return table


SUMMARY_FIELDS = (
    ["config", "n_runs", "n_success", "success_rate", "rounds_mean"]
    + [f"{key}_{suffix}" for key in METRIC_KEYS for suffix in ("mean", "std")]
)


def write_summary_csv(rows: Sequence[dict], configs: Sequence[str], path: Path) -> int:
    table = summarize(rows, configs)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        writer.writerows(table)
    return len(table)


# ============================================================
# 4. 失败归因（步骤 51）
# ============================================================
def write_failure_attribution(
    rows: Sequence[dict], configs: Sequence[str], path: Path
) -> int:
    """
    按 fail_reason 分类计数与占比：每 config 各类别一行 + ALL 汇总行。
    占比口径：占该 config 失败样本总数的比例；附该 config 成功率。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    table: List[dict] = []
    scopes = list(configs) + ["ALL"]
    for config in scopes:
        subset = (
            [row for row in rows if row["config"] == config]
            if config != "ALL"
            else list(rows)
        )
        if not subset:
            continue
        failed = [row for row in subset if row["status"] != "completed"]
        counts = {category: 0 for category in FAIL_CATEGORIES}
        for row in failed:
            counts[classify_fail_reason(row["fail_reason"])] += 1
        success_rate = (
            round(1 - len(failed) / len(subset), 4) if subset else 0.0
        )
        for category in FAIL_CATEGORIES:
            count = counts[category]
            if config != "ALL" and count == 0 and not failed:
                continue
            table.append(
                {
                    "config": config,
                    "fail_category": category,
                    "count": count,
                    "ratio_of_failures": (
                        round(count / len(failed), 4) if failed else 0.0
                    ),
                    "n_runs": len(subset),
                    "n_failed": len(failed),
                    "success_rate": success_rate,
                }
            )
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "config", "fail_category", "count", "ratio_of_failures",
                "n_runs", "n_failed", "success_rate",
            ],
        )
        writer.writeheader()
        writer.writerows(table)
    return len(table)


# ============================================================
# 5. 分组统计（步骤 52）
# ============================================================
def write_group_csv(
    rows: Sequence[dict],
    configs: Sequence[str],
    group_of,
    group_order: Sequence[str],
    path: Path,
    baseline: str = "B7",
) -> int:
    """
    按分组（loc 或 cc）× config 输出指标均值与相对 B7 的增益。

    增益口径：同分组内 (config 均值 − B7 均值)，SC/BC/ER/MS 四项均给出。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    table: List[dict] = []
    grouped: Dict[str, Dict[str, List[dict]]] = {}
    for row in rows:
        grouped.setdefault(group_of(row), {}).setdefault(row["config"], []).append(row)

    for group in group_order:
        per_config = grouped.get(group, {})
        baseline_means: Dict[str, float] = {}
        if baseline in per_config:
            for key in ("SC", "BC", "ER", "MS"):
                baseline_means[key] = statistics.fmean(
                    row[key] for row in per_config[baseline]
                )
        for config in configs:
            subset = per_config.get(config)
            if not subset:
                continue
            entry: Dict[str, object] = {
                "group": group,
                "config": config,
                "n_runs": len(subset),
                "n_success": sum(1 for row in subset if row["status"] == "completed"),
            }
            for key in ("SC", "BC", "ER", "MS", "TC"):
                mean, _ = _mean_std([row[key] for row in subset])
                entry[f"{key}_mean"] = round(mean, 4)
            for key in ("SC", "BC", "ER", "MS"):
                if baseline_means and config != baseline:
                    entry[f"{key}_gain_vs_{baseline}"] = round(
                        entry[f"{key}_mean"] - baseline_means[key], 4
                    )
                else:
                    entry[f"{key}_gain_vs_{baseline}"] = ""
            table.append(entry)
    gain_fields = [f"{key}_gain_vs_{baseline}" for key in ("SC", "BC", "ER", "MS")]
    fieldnames = (
        ["group", "config", "n_runs", "n_success"]
        + [f"{key}_mean" for key in ("SC", "BC", "ER", "MS", "TC")]
        + gain_fields
    )
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(table)
    return len(table)


# ============================================================
# 6. 主流程
# ============================================================
def run_aggregation(
    runs_dir: Path,
    output_dir: Path,
    configs: Optional[Sequence[str]] = None,
    seeds: Optional[Sequence[int]] = None,
    exp_config: Optional[ExperimentConfig] = None,
) -> dict:
    """执行全部汇总并落盘，返回各产物行数（供 CLI 与离线验收复用）"""
    exp = exp_config or load_experiment_config()
    rows = load_run_rows(runs_dir)
    rows = filter_rows(rows, configs, seeds)
    config_order = [
        name for name in (configs or list_profiles())
    ]
    # 保持 B1~B8 展示顺序
    ordered = [name for name in list_profiles() if name in {c.upper() for c in config_order}]
    if not ordered:
        ordered = sorted({row["config"] for row in rows})

    output_dir.mkdir(parents=True, exist_ok=True)
    written = {
        "summary_all": write_summary_csv(
            rows, ordered, output_dir / "summary_all.csv"
        ),
        "summary_success": write_summary_csv(
            [row for row in rows if row["status"] == "completed"],
            ordered,
            output_dir / "summary_success.csv",
        ),
        "failure_attribution": write_failure_attribution(
            rows, ordered, output_dir / "failure_attribution.csv"
        ),
        "group_by_loc": write_group_csv(
            rows,
            ordered,
            lambda row: exp.loc_group(row["loc"]),
            ["小", "中", "大"],
            output_dir / "group_by_loc.csv",
        ),
        "group_by_cc": write_group_csv(
            rows,
            ordered,
            lambda row: exp.cc_group(row["cc"]),
            ["<=5", "5-10", ">10"],
            output_dir / "group_by_cc.csv",
        ),
    }
    return {"rows": len(rows), "output_dir": str(output_dir), "written": written}


def build_parser() -> argparse.ArgumentParser:
    exp = load_experiment_config()
    parser = argparse.ArgumentParser(description="指标汇总 / 失败归因 / 分组统计（步骤 50～52）")
    parser.add_argument("--runs-dir", default=None,
                        help="运行记录根目录（默认 settings.path.runs_dir）")
    parser.add_argument("--output-dir", default=str(exp.reports_dir),
                        help="报告输出目录（默认 outputs/reports）")
    parser.add_argument("--configs", default=None,
                        help="逗号分隔的配置过滤（默认全部 B1~B8）")
    parser.add_argument("--seeds", default=None,
                        help="逗号分隔的种子过滤（默认全部）")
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
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = PROJECT_ROOT / output_dir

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
    summary = run_aggregation(runs_dir, output_dir, configs, seeds)
    print(f"读取记录 {summary['rows']} 条，产物目录: {summary['output_dir']}")
    for name, count in summary["written"].items():
        print(f"  {name}.csv: {count} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
