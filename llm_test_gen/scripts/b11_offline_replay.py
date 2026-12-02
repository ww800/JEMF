"""
B11 控制组：离线回放（2026-12-02）
====================================
目的：分离「过滤器贡献」与「调度贡献」，回应 HR 循环论证质疑。

背景（关键事实，来自 core/pipeline.py:183-184, 1018-1026）：
  - hr_filter（测量过滤器）：所有配置共用，无条件创建，统一口径测 HR。
    因此 B5 的 HR（论文 32.09%）本来就是"同一套过滤器在 B5 输出上测出的幻觉率"，
    即已是"等效 B11（测量口径）"。
  - intervention_filter（干预过滤器）：仅 enable_filter=True 的配置（B8）才有，
    会真的把命中测试从输出里剔除；B5 只测量不剔除。

本脚本做的「加固」：
  把 B8 的 intervention_filter（同一套 HallucinationFilter 规则）加装到 B5 的
  最终输出（states/best_code）上，得到清洗后的 kept_code，再用同一过滤器测其 HR，
  得到 HR(B11)：即"B5 输出若被真正过滤后，残留的幻觉率"。

  判据（论文 4.6 节）：
    - 若 HR(B11) 接近 HR(B8)  → B8 的收益主要来自过滤器（调度提供机制完整性）
    - 若 HR(B11) 显著高于 HR(B8) → 调度确实减少了需过滤的幻觉测试，二者互补

不调用 LLM、不花积分，纯本地静态分析。

用法：
    python -m scripts.b11_offline_replay --limit 3            # 小样本试跑
    python -m scripts.b11_offline_replay                      # 全量 3 种子
    python -m scripts.b11_offline_replay --configs B5 B8      # 指定配置
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import statistics
import sys
import textwrap
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from modules.code_parser import CodeParser
from modules.hallucination_filter import HallucinationFilter
from modules.branch_extractor import BranchExtractor
from modules.complexity_calculator import ComplexityCalculator
from scripts.run_baseline import extract_method_source


def build_target_code(target_file: Path, method_name: str, class_name: Optional[str]) -> Optional[str]:
    """直接调用运行时的 extract_method_source，保证 target_code 与主实验 100% 同源。

    关键教训（2026-12-02）：曾自行用 ast 抽取方法级源码重建 target_code，
    导致与运行时实际使用的 target_code（含 bootstrap import 的完整构造）不一致，
    重测 HR 与权威 HR 30 个样本里 9 个对不上（0→1.0），数据作废。
    必须复用同一个抽取函数，才能复刻 H4「被测方法不可达」等规则的判定口径。
    """
    qualified = (f"{class_name}.{method_name}") if class_name else method_name
    try:
        target_code, _ = extract_method_source(target_file, qualified)
        return target_code
    except Exception:
        return None


def build_context(target_code: str):
    """构造 FunctionContext（与 hr_filter_replay.py 同款）"""
    context = CodeParser(target_code).parse()
    extraction = BranchExtractor(target_code).extract()
    context.branches = extraction.branches
    context.raises = extraction.raises
    ComplexityCalculator(target_code).fill_context(context)
    return context


def strip_markdown(code: str) -> str:
    """剥掉 markdown 代码块标记（真实 pipeline 在过滤前会做同样处理）"""
    code = (code or "").strip()
    if code.startswith("```"):
        nl = code.find("\n")
        if nl >= 0:
            code = code[nl + 1:]
    if code.endswith("```"):
        code = code[:-3]
    return code.strip()


def measure_hr(filt: HallucinationFilter, context, code: str, target_code: str) -> Optional[float]:
    """用同一过滤器测一段代码的 HR（复刻 pipeline._measure_hallucination）"""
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
    """按命名规范找 run 目录：2026-11-27_{config}_{seed}_{model}"""
    candidates = sorted(runs_root.glob(f"*_{config}_{seed}_{model}"))
    return candidates[-1] if candidates else None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="B11 控制组离线回放")
    p.add_argument("--runs", default="outputs/runs")
    p.add_argument("--projects", default="data/projects")
    p.add_argument("--configs", nargs="+", default=["B5"], help="要回放的基线配置（默认 B5）")
    p.add_argument("--seeds", nargs="+", type=int, default=[42, 2024, 2025])
    p.add_argument("--model", default="qwen-plus")
    p.add_argument("--limit", type=int, default=0, help="每个 run 最多处理样本数（0=全量）")
    p.add_argument("--output", default="outputs/reports/b11_offline_replay.csv")
    return p


def main() -> int:
    args = build_parser().parse_args()
    runs_root = Path(args.runs)
    if not runs_root.is_absolute():
        runs_root = PROJECT_ROOT / runs_root
    projects = Path(args.projects)
    if not projects.is_absolute():
        projects = PROJECT_ROOT / projects
    output = Path(args.output)
    if not output.is_absolute():
        output = PROJECT_ROOT / output

    filt = HallucinationFilter()

    rows: list[dict] = []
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

            # 样本元信息
            meta: dict[str, dict] = {}
            for sf in samples_dir.glob("*.json"):
                try:
                    payload = json.loads(sf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                s = payload.get("sample") or {}
                if s.get("sample_id"):
                    # 保留整个 payload：final_metrics.hallucination_rate 是权威 HR(过滤前)，
                    # 直接复用，绝不重测（重测会与"计入 best 的那一轮"口径串位）。
                    meta[s["sample_id"]] = payload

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
                complexity = str(s.get("complexity_level", ""))
                # 权威过滤前 HR：直接用运行记录，不重测
                final_metrics = payload.get("final_metrics") or {}
                hr_before = final_metrics.get("hallucination_rate")

                proj_dir = find_project_dir(projects, project)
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

                best_code = state.get("best_code") or ""
                if not strip_markdown(best_code):
                    continue

                # 过滤后 HR（B11）：先加装干预过滤，再测残留 HR
                try:
                    filter_result = filt.apply(context, strip_markdown(best_code), target_code)
                    kept_code = filter_result.kept_code or ""
                    removed_count = len(filter_result.removed)
                    kept_count = len(filter_result.kept_tests)
                    total_tests = filter_result.stats.total_tests
                except Exception:
                    continue
                # 与 B8 运行时口径一致：若过滤后无保留用例，代码视为空，
                # _measure_hallucination("") → 0.0（pipeline.py:1020）
                if kept_count == 0:
                    hr_after = 0.0
                else:
                    hr_after = measure_hr(filt, context, kept_code, target_code)

                rows.append({
                    "config": config,
                    "seed": seed,
                    "sample_id": sample_id,
                    "project": project,
                    "complexity": complexity,
                    "status": state.get("status", ""),
                    "total_tests": total_tests,
                    "removed_count": removed_count,
                    "kept_count": kept_count,
                    "hr_before": hr_before,
                    "hr_after_B11": hr_after,
                    "hr_drop": (None if hr_before is None or hr_after is None else round(hr_before - hr_after, 6)),
                })
                processed += 1
            print(f"[完成] {config} seed={seed}: 处理 {processed}/{len(state_files)} 样本")

    if not rows:
        print("没有产出任何数据（检查 run 路径 / states / projects 是否匹配）")
        return 1

    # 写逐样本 CSV
    output.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys())
    with output.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    # 聚合统计
    print("\n" + "=" * 60)
    print("B11 离线回放聚合结果")
    print("=" * 60)
    for config in args.configs:
        cr = [r for r in rows if r["config"] == config]
        if not cr:
            continue
        before = [r["hr_before"] for r in cr if r["hr_before"] is not None]
        after = [r["hr_after_B11"] for r in cr if r["hr_after_B11"] is not None]
        drops = [r["hr_drop"] for r in cr if r["hr_drop"] is not None]
        removed = sum(r["removed_count"] for r in cr)
        total_tests = sum(r["total_tests"] for r in cr)
        print(f"\n[{config}] 样本数={len(cr)}  过滤前HR均值={statistics.mean(before):.4f}" if before else "")
        if after:
            print(f"[{config}] 过滤后HR(B11)均值={statistics.mean(after):.4f}  降幅均值={statistics.mean(drops):.4f}")
        if total_tests:
            print(f"[{config}] 共剔除测试 {removed}/{total_tests} ({removed/total_tests:.1%})")
        by_seed: dict[int, list[float]] = {}
        for r in cr:
            if r["hr_after_B11"] is not None:
                by_seed.setdefault(r["seed"], []).append(r["hr_after_B11"])
        for seed, vals in sorted(by_seed.items()):
            print(f"  seed={seed}: HR(B11)={statistics.mean(vals):.4f} (n={len(vals)})")

    print(f"\n逐样本输出: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
