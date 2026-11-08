"""
参数敏感性扫描（步骤 59，阶段六）
=====================================

1. α 扫描（联合筛选覆盖率权重）：
   对指定样本用 α ∈ {0.2, 0.3, 0.4, 0.5, 0.6} 分别运行同一配置（默认 B8），
   记录每 α 下的 MS / TC / 用例数。

   实现方式（子进程，优先方案）：
   每次运行前通过环境变量 SELECT_ALPHA=<alpha> 启动 run_experiment 子进程，
   并用独立 RUNS_DIR（outputs/runs_sensitivity/alpha_<alpha>/）隔离各 α 的记录，
   避免 run_id 冲突与断点续跑误判。与真实跑实验行为一致且可复现。

   输出：
     - outputs/reports/sensitivity_alpha.csv：sample_id, alpha, ms, tc, num_tests
     - outputs/reports/alpha_summary.csv：各 α 下跨样本均值 MS/TC/num_tests

2. 调度规则敏感性（R1 硬错误集合 / 存活变异体阈值）：
   本脚本不实现完整扫描。演示方式：
     - 脚本内提供 demonstrate_hard_error_monkeypatch(hard_error_codes) 函数，
       通过 monkeypatch core.router.HARD_ERROR_CODES 验证路由确实变化
       （默认集合下 SyntaxError → R1 execution；清空集合后 → R4 none）。
     - 命令行 `--hard-error-set "SyntaxError,ImportError"` 可指定自定义硬错误集合，
       仅用于 dry-run 演示，不实际跑数据。
     - 完整扫描方法：在调用 Pipeline 前临时替换 core.router.HARD_ERROR_CODES，
       例如：
           import core.router as r
           r.HARD_ERROR_CODES = frozenset({"SyntaxError"})
       或调整 settings.iteration.kill_rate_threshold（存活变异体判定阈值）。
       不改 router.py 现有逻辑。

命令行:
    python -m scripts.run_sensitivity --limit 5 --dry-run
    python -m scripts.run_sensitivity --sample-ids s1,s2 --config B8
    python -m scripts.run_sensitivity --alphas 0.2,0.3,0.4,0.5,0.6
    python -m scripts.run_sensitivity --hard-error-set "SyntaxError" --dry-run
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.experiment import load_experiment_config
from utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_ALPHAS = (0.2, 0.3, 0.4, 0.5, 0.6)


# ============================================================
# 1. 参数解析
# ============================================================
def parse_alphas(raw: Optional[str]) -> List[float]:
    """解析逗号分隔的 α 列表；默认 0.2,0.3,0.4,0.5,0.6"""
    if not raw:
        return list(DEFAULT_ALPHAS)
    values: List[float] = []
    for item in str(raw).split(","):
        item = item.strip()
        if not item:
            continue
        val = float(item)
        if not 0.0 <= val <= 1.0:
            raise ValueError(f"α 必须在 [0, 1] 之间， got {val}")
        values.append(val)
    if not values:
        raise ValueError("α 列表不能为空")
    return values


def build_parser() -> argparse.ArgumentParser:
    exp = load_experiment_config()
    parser = argparse.ArgumentParser(description="α 参数敏感性扫描（步骤 59）")
    parser.add_argument("--config", default="B8", help="扫描用的配置名（默认 B8）")
    parser.add_argument("--alphas", default=None,
                        help="逗号分隔的 α 列表（默认 0.2,0.3,0.4,0.5,0.6）")
    parser.add_argument("--sample-ids", default=None, help="逗号分隔的 sample_id 清单")
    parser.add_argument("--limit", type=int, default=None, help="只取前 N 个样本")
    parser.add_argument("--samples", default=None, help="样本 CSV（默认阶段五评测集）")
    parser.add_argument("--seeds", default="42,2024,2025", help="逗号分隔的种子列表")
    parser.add_argument("--runs-dir", default=None,
                        help="敏感性扫描的 runs 根目录（默认 outputs/runs_sensitivity）")
    parser.add_argument("--output-dir", default=str(exp.reports_dir),
                        help="报告输出目录（默认 outputs/reports）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要跑的 α 列表与样本数")
    parser.add_argument("--hard-error-set", default=None,
                        help="自定义硬错误集合（逗号分隔错误码），仅 dry-run 演示路由变化")
    return parser


# ============================================================
# 2. 样本加载（复用 run_experiment 的 load_tasks）
# ============================================================
def _load_sample_count(args: argparse.Namespace) -> int:
    """加载样本任务并返回数量（dry-run 用）"""
    from scripts.run_experiment import load_tasks

    tasks = load_tasks(args)
    return len(tasks)


# ============================================================
# 3. α 扫描（子进程方式）
# ============================================================
def _run_single_alpha(
    alpha: float,
    args: argparse.Namespace,
    alpha_runs_dir: Path,
) -> None:
    """用子进程运行单个 α，通过环境变量 SELECT_ALPHA 覆盖"""
    cmd = [
        sys.executable, "-m", "scripts.run_experiment",
        "--config", args.config,
        "--seeds", args.seeds,
    ]
    if args.sample_ids:
        cmd.extend(["--sample-ids", args.sample_ids])
    if args.limit is not None:
        cmd.extend(["--limit", str(args.limit)])
    if args.samples:
        cmd.extend(["--samples", args.samples])

    env = os.environ.copy()
    env["SELECT_ALPHA"] = str(alpha)
    env["RUNS_DIR"] = str(alpha_runs_dir)

    logger.info("运行 α=%.2f: %s", alpha, " ".join(cmd))
    result = subprocess.run(cmd, env=env, cwd=str(PROJECT_ROOT))
    if result.returncode != 0:
        logger.warning("α=%.2f 子进程退出码 %d", alpha, result.returncode)


def _read_alpha_results(alpha_runs_dir: Path, alpha: float) -> List[dict]:
    """读取某 α 下所有 completed 样本的 MS/TC/num_tests"""
    rows: List[dict] = []
    if not alpha_runs_dir.exists():
        return rows
    for run_dir in sorted(alpha_runs_dir.iterdir()):
        if not run_dir.is_dir():
            continue
        samples_dir = run_dir / "samples"
        if not samples_dir.is_dir():
            continue
        for sample_file in sorted(samples_dir.glob("*.json")):
            try:
                payload = json.loads(sample_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if str(payload.get("status", "")) != "completed":
                continue
            metrics = payload.get("final_metrics") or {}
            sample = payload.get("sample") or {}
            passed = int(metrics.get("passed_count", 0) or 0)
            failed = int(metrics.get("failed_count", 0) or 0)
            xfailed = int(metrics.get("xfailed_count", 0) or 0)
            rows.append({
                "sample_id": str(sample.get("sample_id", sample_file.stem)),
                "alpha": alpha,
                "ms": float(metrics.get("mutation_score", 0.0) or 0.0),
                "tc": float(metrics.get("token_cost", 0) or 0),
                "num_tests": float(passed + failed + xfailed),
            })
    return rows


def _write_sensitivity_outputs(rows: List[dict], output_dir: Path) -> Dict[str, Path]:
    """写 sensitivity_alpha.csv 与 alpha_summary.csv"""
    output_dir.mkdir(parents=True, exist_ok=True)

    detail_path = output_dir / "sensitivity_alpha.csv"
    with detail_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["sample_id", "alpha", "ms", "tc", "num_tests"])
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    # 汇总：各 α 跨样本均值
    by_alpha: Dict[float, Dict[str, List[float]]] = {}
    for row in rows:
        bucket = by_alpha.setdefault(row["alpha"], {"ms": [], "tc": [], "num_tests": []})
        bucket["ms"].append(row["ms"])
        bucket["tc"].append(row["tc"])
        bucket["num_tests"].append(row["num_tests"])

    summary_path = output_dir / "alpha_summary.csv"
    with summary_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["alpha", "n_samples", "ms_mean", "tc_mean", "num_tests_mean"])
        writer.writeheader()
        for alpha in sorted(by_alpha):
            bucket = by_alpha[alpha]
            writer.writerow({
                "alpha": alpha,
                "n_samples": len(bucket["ms"]),
                "ms_mean": round(statistics.fmean(bucket["ms"]), 4) if bucket["ms"] else 0.0,
                "tc_mean": round(statistics.fmean(bucket["tc"]), 2) if bucket["tc"] else 0.0,
                "num_tests_mean": round(statistics.fmean(bucket["num_tests"]), 2) if bucket["num_tests"] else 0.0,
            })

    return {"detail": detail_path, "summary": summary_path}


# ============================================================
# 4. 调度规则敏感性演示（monkeypatch HARD_ERROR_CODES）
# ============================================================
def demonstrate_hard_error_monkeypatch(
    hard_error_codes: Optional[Sequence[str]] = None,
) -> Dict[str, str]:
    """
    演示 monkeypatch HARD_ERROR_CODES 后路由变化（纯函数，不跑真实数据）。

    返回 {"default_route": ..., "patched_route": ..., "changed": bool}
    """
    import core.router as router_mod
    from core.router import Router

    # 构造一个含 SyntaxError 的测试结果
    test_result = {
        "passed": False,
        "errors_count": 0,
        "failures": [
            {"error_type": "SyntaxError", "error_message": "invalid syntax"},
        ],
    }

    default_decision = Router.route(test_result, alive_mutants=[], covered_lines=set())
    default_route = default_decision.route

    original = router_mod.HARD_ERROR_CODES
    try:
        if hard_error_codes is not None:
            router_mod.HARD_ERROR_CODES = frozenset(hard_error_codes)
        else:
            router_mod.HARD_ERROR_CODES = frozenset()  # 清空硬错误集合
        patched_decision = Router.route(test_result, alive_mutants=[], covered_lines=set())
        patched_route = patched_decision.route
    finally:
        router_mod.HARD_ERROR_CODES = original

    return {
        "default_route": default_route,
        "patched_route": patched_route,
        "changed": default_route != patched_route,
        "default_rule": default_decision.rule,
        "patched_rule": patched_decision.rule,
    }


# ============================================================
# 5. 主流程
# ============================================================
def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)

    try:
        alphas = parse_alphas(args.alphas)
    except ValueError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2

    # ---- 调度规则敏感性演示（dry-run 或显式指定 --hard-error-set 时） ----
    if args.hard_error_set is not None:
        codes = [c.strip() for c in args.hard_error_set.split(",") if c.strip()]
        print(f"硬错误集合敏感性演示：自定义集合 = {codes}")
        result = demonstrate_hard_error_monkeypatch(codes)
        print(f"  默认路由: {result['default_route']}（规则 {result['default_rule']}）")
        print(f"  替换后路由: {result['patched_route']}（规则 {result['patched_rule']}）")
        print(f"  路由变化: {'是' if result['changed'] else '否'}")
        if not args.dry_run:
            print("提示：--hard-error-set 仅用于演示路由变化，不实际跑实验数据。")
        return 0

    if args.dry_run:
        try:
            n_samples = _load_sample_count(args)
        except Exception as exc:  # noqa: BLE001
            print(f"[警告] 样本加载失败: {exc}", file=sys.stderr)
            n_samples = -1
        print(f"α 扫描计划：")
        print(f"  配置: {args.config}")
        print(f"  α 列表: {alphas}")
        print(f"  种子: {args.seeds}")
        print(f"  样本数: {n_samples if n_samples >= 0 else '未知'}")
        if args.sample_ids:
            print(f"  sample-ids: {args.sample_ids}")
        if args.limit:
            print(f"  limit: {args.limit}")
        return 0

    # ---- 正式 α 扫描 ----
    exp = load_experiment_config()
    if args.runs_dir:
        base_runs = Path(args.runs_dir)
    else:
        base_runs = exp.runs_dir.parent / "runs_sensitivity"
    if not base_runs.is_absolute():
        base_runs = PROJECT_ROOT / base_runs

    all_rows: List[dict] = []
    for alpha in alphas:
        alpha_runs_dir = base_runs / f"alpha_{alpha}"
        _run_single_alpha(alpha, args, alpha_runs_dir)
        all_rows.extend(_read_alpha_results(alpha_runs_dir, alpha))

    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = PROJECT_ROOT / output_dir
    paths = _write_sensitivity_outputs(all_rows, output_dir)
    print(f"α 扫描完成：{len(all_rows)} 条记录")
    print(f"  明细: {paths['detail']}")
    print(f"  汇总: {paths['summary']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
