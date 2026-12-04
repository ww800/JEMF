"""
E-A / E-B 离线过滤回放 + 指标重算（2026-12-04）
================================================

目的（回应审稿 R4 A1 / R1 A2 / E3）：
  E-A：对 B2/B5 的最终输出加装与 B8 完全相同的幻觉过滤器（不改规则参数），
       对过滤后的测试重跑 pytest + 自研变异引擎，重算 MS/SC/BC/ER，HR 由过滤器给出；
       与 B8 做配置×种子配对检验，裁决"轻量配置是否三维度打平 B8"。
  E-B：B11（= B5 输出 + 同一过滤器）补报 MS/SC/TC，把"过滤是否免费"从推测变成实测。

设计要点（避坑，务必遵守）：
  1. target_code 必须复用 scripts/run_baseline.extract_method_source（单方法抽取），
     严禁喂整类源码——否则重蹈 H4「第一个 FunctionDef 落到内部辅助方法」的覆辙。
  2. 指标评测复用 core.metrics.MetricEvaluator.evaluate()，这是主实验算 SC/BC/ER/MS
     的同一入口；变异体用 generate_mutants(target_code) 预生成、种子沿用 run 的 seed，
     line_range=None（B2/B5 是单方法输入，非 B3 整模块）。
  3. validate 模式：对 B2/B5 的 best_code 不过滤重算，与官方 final_metrics 的
     MS/SC/BC/ER 逐项比对。对得上才证明这把离线尺子与主实验同源，replay 才有意义。
  4. 过滤前 HR 用权威 final_metrics.hallucination_rate，不重测（避免与"计入 best 的
     那一轮"串位）；过滤后 HR 用同一过滤器测 kept_code，空集记 0.0（复刻 pipeline）。

零 LLM 调用、不花积分。

用法（在项目根 llm_test_gen/ 下）：
  # 小样本校准（先验口径，B2/B5 各取 3 个）
  python -m scripts.ea_eb_offline_replay --mode validate --limit 3
  # 小样本回放
  python -m scripts.ea_eb_offline_replay --mode replay --limit 3
  # 全量（校准 + 回放，B2/B5 全种子）
  python -m scripts.ea_eb_offline_replay --mode full
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from modules.code_parser import CodeParser
from modules.hallucination_filter import HallucinationFilter
from modules.branch_extractor import BranchExtractor
from modules.complexity_calculator import ComplexityCalculator
from core.metrics import MetricEvaluator, generate_mutants
from scripts.run_baseline import extract_method_source


# ---------------- 与 b11_offline_replay.py 同款的辅助函数（独立内联，避免依赖） ----------------

def build_target_code(target_file: Path, method_name: str, class_name: Optional[str]) -> Optional[str]:
    """复用运行时 extract_method_source，保证 target_code 与主实验 100% 同源。"""
    qualified = f"{class_name}.{method_name}" if class_name else method_name
    try:
        target_code, _ = extract_method_source(target_file, qualified)
        return target_code
    except Exception:
        return None


def build_context(target_code: str):
    context = CodeParser(target_code).parse()
    extraction = BranchExtractor(target_code).extract()
    context.branches = extraction.branches
    context.raises = extraction.raises
    ComplexityCalculator(target_code).fill_context(context)
    return context


def strip_markdown(code: str) -> str:
    code = (code or "").strip()
    if code.startswith("```"):
        nl = code.find("\n")
        if nl >= 0:
            code = code[nl + 1:]
    if code.endswith("```"):
        code = code[:-3]
    return code.strip()


def measure_hr(filt: HallucinationFilter, context, code: str, target_code: str) -> Optional[float]:
    """用同一过滤器测一段代码的 HR（复刻 pipeline._measure_hallucination）。"""
    code = strip_markdown(code)
    if not code.strip() or context is None:
        return None
    try:
        result = filt.apply(context, code, target_code)
        return float(result.hallucination_rate)
    except Exception:
        return None


def find_project_dir(projects: Path, project: str) -> Optional[Path]:
    dirs = [d for d in projects.iterdir() if d.is_dir() and d.name.startswith(project + "-")]
    return dirs[0] if dirs else None


def locate_run(runs_root: Path, config: str, seed: int, model: str) -> Optional[Path]:
    candidates = sorted(runs_root.glob(f"*_{config}_{seed}_{model}"))
    return candidates[-1] if candidates else None


# ---------------- 指标重算 ----------------

METRIC_KEYS = ("mutation_score", "statement_coverage", "branch_coverage", "executable_rate")
# 允许的小数容差（覆盖率/变异率是浮点，主实验内部已 round 到 6 位附近）
TOL = 1e-6


def recompute_metrics(evaluator: MetricEvaluator, target_code: str, code: str,
                      mutants: list, seed: int) -> Optional[dict]:
    """复用主实验评测入口重算 SC/BC/ER/MS（compute_mutation=True）。"""
    code = strip_markdown(code)
    if not code.strip():
        return None
    try:
        outcome = evaluator.evaluate(
            target_code, code, mutants=mutants, seed=seed,
            compute_mutation=True, line_range=None,
        )
        return {
            "mutation_score": round(float(outcome.metrics.get("mutation_score", 0.0)), 6),
            "statement_coverage": round(float(outcome.metrics.get("statement_coverage", 0.0)), 6),
            "branch_coverage": round(float(outcome.metrics.get("branch_coverage", 0.0)), 6),
            "executable_rate": round(float(outcome.metrics.get("executable_rate", 0.0)), 6),
            "passed_count": int(outcome.metrics.get("passed_count", 0)),
            "failed_count": int(outcome.metrics.get("failed_count", 0)),
            "errors_count": int(outcome.metrics.get("errors_count", 0)),
            "total": int(outcome.metrics.get("total", 0)),
            "killed_count": int(outcome.metrics.get("killed_count", 0)),
            "total_mutants": int(outcome.metrics.get("total_mutants", 0)),
            "valid_oracle": bool(outcome.metrics.get("valid_oracle", False)),
        }
    except Exception as exc:  # noqa: BLE001
        print(f"    [警告] 评测失败: {type(exc).__name__}: {exc}")
        return None


def load_case_meta(samples_dir: Path) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    for sf in samples_dir.glob("*.json"):
        try:
            payload = json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            continue
        s = payload.get("sample") or {}
        if s.get("sample_id"):
            meta[s["sample_id"]] = payload
    return meta


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="E-A/E-B 离线过滤回放 + 指标重算")
    p.add_argument("--mode", choices=["validate", "replay", "full"], default="validate",
                   help="validate=只校准口径；replay=只过滤重算；full=两者都做")
    p.add_argument("--runs", default="outputs/runs")
    p.add_argument("--projects", default="data/projects")
    p.add_argument("--configs", nargs="+", default=["B2", "B5"])
    p.add_argument("--seeds", nargs="+", type=int, default=[42, 2024, 2025])
    p.add_argument("--model", default="qwen-plus")
    p.add_argument("--limit", type=int, default=0, help="每个 run 最多处理样本数（0=全量）")
    p.add_argument("--validate-out", default="outputs/reports/ea_eb_validate.csv")
    p.add_argument("--replay-out", default="outputs/reports/ea_eb_replay_per_sample.csv")
    return p


def write_csv(rows: list[dict], path: Path) -> None:
    if not rows:
        print(f"[跳过] 无数据写出: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
    print(f"[写出] {path} ({len(rows)} 行)")


def resolve_paths(args) -> tuple[Path, Path, Path, Path]:
    runs_root = Path(args.runs)
    if not runs_root.is_absolute():
        runs_root = PROJECT_ROOT / runs_root
    projects = Path(args.projects)
    if not projects.is_absolute():
        projects = PROJECT_ROOT / projects
    vo = Path(args.validate_out)
    if not vo.is_absolute():
        vo = PROJECT_ROOT / vo
    ro = Path(args.replay_out)
    if not ro.is_absolute():
        ro = PROJECT_ROOT / ro
    return runs_root, projects, vo, ro


def iter_states(runs_root, projects, args):
    """产出 (config, seed, run_dir, state, meta, target_code, context, target_file, sample_id)。"""
    filt = HallucinationFilter()
    for config in args.configs:
        for seed in args.seeds:
            run_dir = locate_run(runs_root, config, seed, args.model)
            if run_dir is None:
                print(f"[跳过] 找不到 run: {config} seed={seed} model={args.model}")
                continue
            states_dir = run_dir / "states"
            samples_dir = run_dir / "samples"
            if not states_dir.exists() or not samples_dir.exists():
                print(f"[跳过] run 缺 states/samples: {run_dir}")
                continue
            meta = load_case_meta(samples_dir)
            state_files = sorted(states_dir.glob("*.json"))
            if args.limit:
                state_files = state_files[: args.limit]
            processed = 0
            for stf in state_files:
                try:
                    state = json.loads(stf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                sample_id = state.get("sample_id", "")
                payload = meta.get(sample_id, {})
                if not payload:
                    continue
                s = payload.get("sample") or {}
                project = str(s.get("project", ""))
                rel_file = str(s.get("file", ""))
                method = str(s.get("method_name", ""))
                cls = s.get("class_name")
                proj_dir = find_project_dir(projects, project) if project else None
                if proj_dir is None:
                    continue
                source_path = proj_dir / rel_file
                if not source_path.exists():
                    continue
                target_code = build_target_code(source_path, method, cls)
                if not target_code:
                    continue
                try:
                    context = build_context(target_code)
                except Exception:
                    continue
                best_code = strip_markdown(state.get("best_code") or "")
                if not best_code:
                    continue
                yield (config, seed, state, payload, s, target_code, context, filt, best_code, sample_id)
                processed += 1
            print(f"[读取] {config} seed={seed}: {processed}/{len(state_files)} 样本可用")


def run_validate(args, runs_root, projects, out_path: Path) -> None:
    evaluator = MetricEvaluator()
    rows: list[dict] = []
    for (config, seed, state, payload, s, target_code, context, filt, best_code, sample_id) in iter_states(
            runs_root, projects, args):
        final_metrics = payload.get("final_metrics") or {}
        mutants = generate_mutants(target_code)
        rec = recompute_metrics(evaluator, target_code, best_code, mutants, seed)
        if rec is None:
            continue
        row: dict = {
            "config": config, "seed": seed, "sample_id": sample_id,
            "project": str(s.get("project", "")),
            "complexity": str(s.get("complexity_level", "")),
        }
        match = True
        for k in METRIC_KEYS:
            official = final_metrics.get(k)
            row[f"official_{k}"] = official
            row[f"recomputed_{k}"] = rec[k]
            if official is not None:
                try:
                    diff = abs(float(official) - rec[k])
                    row[f"diff_{k}"] = round(diff, 6)
                    if diff > max(TOL, 0.01):  # 覆盖率rounding，放 1pp 容差
                        match = False
                except (TypeError, ValueError):
                    match = False
        row["all_match"] = match
        row["official_hr"] = final_metrics.get("hallucination_rate")
        row["total_mutants_recomputed"] = rec["total_mutants"]
        rows.append(row)

    if not rows:
        print("[validate] 无产出数据")
        return
    matched = sum(1 for r in rows if r.get("all_match"))
    print("\n" + "=" * 68)
    print(f"口径校准（不过滤，离线重算 vs 官方 final_metrics）：{matched}/{len(rows)} 样本全部对齐")
    print("=" * 68)
    # 打印绝对值，证明"差为0"是两边真的相等，而不是两边都是0
    for k in METRIC_KEYS:
        off = [float(r[f"official_{k}"]) for r in rows if r.get(f"official_{k}") is not None]
        rec = [r[f"recomputed_{k}"] for r in rows if f"recomputed_{k}" is not None]
        diffs = [r[f"diff_{k}"] for r in rows if f"diff_{k}" in r]
        if off and rec:
            print(f"  {k}: 官方均值={statistics.mean(off):.4f}  重算均值={statistics.mean(rec):.4f}  "
                  f"最大差={max(diffs) if diffs else 0:.4f}")
    if matched < len(rows):
        print("  [注意] 存在未对齐样本，见 CSV 逐行 diff_* 列；未对齐前不要跑全量 replay。")
    # 落盘逐行明细：官方值/重算值/差值三列并列，可人工抽查任一行
    write_csv(rows, out_path)


def run_replay(args, runs_root, projects, out_path: Path) -> None:
    evaluator = MetricEvaluator()
    rows: list[dict] = []
    for (config, seed, state, payload, s, target_code, context, filt, best_code, sample_id) in iter_states(
            runs_root, projects, args):
        final_metrics = payload.get("final_metrics") or {}
        hr_before = final_metrics.get("hallucination_rate")
        mutants = generate_mutants(target_code)

        # 加装与 B8 相同的干预过滤器（规则参数一律不改）
        try:
            fr = filt.apply(context, best_code, target_code)
            kept_code = fr.kept_code or ""
            removed_count = len(fr.removed)
            kept_count = len(fr.kept_tests)
            total_tests = fr.stats.total_tests
        except Exception:
            continue

        # 过滤后 HR：空集记 0.0（复刻 pipeline._measure_hallucination("") -> 0.0）
        if kept_count == 0:
            hr_after = 0.0
        else:
            hr_after = measure_hr(filt, context, kept_code, target_code)

        # 过滤后指标重算
        rec = recompute_metrics(evaluator, target_code, kept_code, mutants, seed)
        row: dict = {
            "config": config, "seed": seed, "sample_id": sample_id,
            "project": str(s.get("project", "")),
            "complexity": str(s.get("complexity_level", "")),
            "status": state.get("status", ""),
            "total_tests": total_tests, "removed_count": removed_count, "kept_count": kept_count,
            "hr_before": hr_before, "hr_after": hr_after,
            # TC 不随过滤变化（过滤是静态后处理，不额外消耗 token）
            "token_cost": final_metrics.get("token_cost", 0),
        }
        if rec:
            for k in METRIC_KEYS:
                row[k] = rec[k]
            row["passed_count"] = rec["passed_count"]
            row["failed_count"] = rec["failed_count"]
            row["errors_count"] = rec["errors_count"]
            row["total"] = rec["total"]
            row["killed_count"] = rec["killed_count"]
            row["total_mutants"] = rec["total_mutants"]
            row["valid_oracle"] = rec["valid_oracle"]
        rows.append(row)

    write_csv(rows, out_path)
    if not rows:
        return
    print("\n" + "=" * 68)
    print("E-A/E-B 过滤回放聚合（逐样本均值）")
    print("=" * 68)
    for config in args.configs:
        cr = [r for r in rows if r["config"] == config]
        if not cr:
            continue
        print(f"\n[{config}+Filter] n={len(cr)}")
        def mean_of(key):
            vals = [r[key] for r in cr if r.get(key) is not None]
            return statistics.mean(vals) if vals else None
        for k in ("hr_before", "hr_after") + METRIC_KEYS:
            v = mean_of(k)
            if v is not None:
                print(f"  {k}: {v:.4f}")
        tc = mean_of("token_cost")
        if tc is not None:
            print(f"  token_cost: {tc:.1f}")
        rm = sum(r["removed_count"] for r in cr)
        tt = sum(r["total_tests"] for r in cr)
        if tt:
            print(f"  剔除测试: {rm}/{tt} ({rm/tt:.1%})")


def main() -> int:
    args = build_parser().parse_args()
    runs_root, projects, vo, ro = resolve_paths(args)
    if not runs_root.exists() or not projects.exists():
        print(f"[错误] runs 或 projects 路径不存在: runs={runs_root} projects={projects}")
        return 1
    if args.mode in ("validate", "full"):
        run_validate(args, runs_root, projects, vo)
    if args.mode in ("replay", "full"):
        run_replay(args, runs_root, projects, ro)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
