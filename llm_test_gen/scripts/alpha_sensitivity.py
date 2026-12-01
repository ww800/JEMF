"""α 敏感性分析：离线重放联合筛选，扫描覆盖率权重 α。

背景
----
论文 2.5 节目标函数：alpha*coverage + (1-alpha)*mutation - beta*cost，默认 alpha=0.4。
4.5 节目前写"未做敏感性分析"。本脚本对 B8 已完成样本重放联合筛选：

  1. 取筛选前测试集（selection 轮之前那轮的 test_code）；
  2. 用与目标方法相同的变异体集，逐个候选测试算 (覆盖行集, 杀死变异体集)；
  3. 对每个 alpha ∈ {0.1,...,0.9} 重跑贪心筛选，得到选中的测试子集；
  4. 用 selector 的 coverage_rate/kill_rate 作为 SC/MS（已验证与正式实验一致）；
  5. alpha=0.4 的结果与正式实验 final_metrics 对比，验证回放正确性。

全程使用本地评测器 + 本地变异体，不调用 LLM，不花积分，不改实验数据。
样本级并行（ProcessPoolExecutor），每个样本内部串行变异执行，避免嵌套 spawn。

用法
----
  python -m scripts.alpha_sensitivity --verify                 # 单样本验证 alpha=0.4 可复现
  python -m scripts.alpha_sensitivity --limit 12               # 小样本验证
  python -m scripts.alpha_sensitivity --limit 120              # 全量
  python -m scripts.alpha_sensitivity --alphas 0.1,0.5,0.9      # 自定义扫描点
  python -m scripts.alpha_sensitivity --workers 6               # 并行进程数
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 变异执行 worker 数由 --mut-workers 在 main() 中设置：
#   Linux 默认不设（mutation_tester 自动用 cpu-1，服务器 8 核即 7 worker）
#   Windows 默认强制 1（spawn 开销 + 避免与样本级并行嵌套）


def split_test_units(code: str) -> tuple[str, list[tuple[str, str]]]:
    """把测试代码拆成 (前缀, [(测试名, 测试函数源码)])，与 pipeline._split_test_units 一致。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code, []
    lines = code.splitlines(keepends=True)
    units: list[tuple[str, str]] = []
    excluded: set[int] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        end = getattr(node, "end_lineno", start) or start
        body = "".join(lines[start - 1:end]).strip()
        units.append((node.name, body))
        excluded.update(range(start - 1, end))
    prefix = "".join(line for idx, line in enumerate(lines) if idx not in excluded).strip()
    return prefix, units


def compose_code(prefix: str, unit_codes: list[str]) -> str:
    """重新拼装测试代码，与 pipeline._compose_code 一致。"""
    parts = [prefix.strip()] if prefix.strip() else []
    parts.extend(unit.strip() for unit in unit_codes if unit.strip())
    return "\n\n\n".join(parts) + "\n"


def load_sample_records(runs_dir: Path) -> list[dict[str, Any]]:
    """加载 B8 已完成且经过联合筛选的样本。"""
    records: list[dict[str, Any]] = []
    for sf in sorted(runs_dir.glob("samples/*.json")):
        data = json.loads(sf.read_text(encoding="utf-8"))
        if data.get("config_name") != "B8":
            continue
        rounds = data.get("rounds") or []
        sel_idx = next((i for i, r in enumerate(rounds) if r.get("channel") == "selection"), None)
        if sel_idx is None or sel_idx == 0:
            continue
        selection_round = rounds[sel_idx]
        if selection_round.get("status") != "success":
            continue
        pre_round = rounds[sel_idx - 1]
        pre_code = pre_round.get("test_code") or ""
        if not pre_code.strip():
            continue
        records.append({
            "sample_id": data["sample"]["sample_id"],
            "project": data["sample"]["project"],
            "file": data["sample"]["file"],
            "qualified": (
                (data["sample"]["class_name"] + "." if data["sample"].get("class_name") else "")
                + data["sample"]["method_name"]
            ),
            "seed": data["final_metrics"].get("seed", 42),
            "pre_code": pre_code,
            "official_ms": float(data["final_metrics"].get("mutation_score", 0.0)),
            "official_sc": float(data["final_metrics"].get("statement_coverage", 0.0)),
        })
    return records


def find_source(projects_dir: Path, project: str, rel_file: str) -> Optional[Path]:
    proj_dirs = [d for d in projects_dir.iterdir() if d.is_dir() and d.name.startswith(project + "-")]
    if not proj_dirs:
        return None
    path = proj_dirs[0] / rel_file
    return path if path.exists() else None


def process_sample(rec: dict[str, Any], projects_dir: str, alphas: list[float]) -> dict[str, Any]:
    """处理单个样本，返回各 alpha 下的指标行。运行在子进程。"""
    from core.metrics import MetricEvaluator, generate_mutants, valid_line_numbers
    from modules.selector import CandidateTest, JointSelector
    from config.config import get_settings
    from scripts.run_baseline import extract_method_source

    projects = Path(projects_dir)
    src = find_source(projects, rec["project"], rec["file"])
    if src is None:
        return {"rows": [], "skip": "no_source"}
    try:
        target_code, _ = extract_method_source(src, rec["qualified"])
    except Exception:
        return {"rows": [], "skip": "extract_fail"}
    if not target_code or not target_code.strip():
        return {"rows": [], "skip": "empty_target"}
    mutants = generate_mutants(target_code)
    if not mutants:
        return {"rows": [], "skip": "no_mutants"}
    prefix, units = split_test_units(rec["pre_code"])
    if not units:
        return {"rows": [], "skip": "no_units"}

    evaluator = MetricEvaluator()
    candidates: list[CandidateTest] = []
    for name, unit_code in units:
        single = compose_code(prefix, [unit_code])
        covered, killed = evaluator.evaluate_candidate(
            target_code, single, mutants=mutants, seed=rec["seed"]
        )
        candidates.append(CandidateTest(
            test_id=name,
            test_code=unit_code,
            covered_lines=covered,
            killed_mutants=killed,
            token_cost=max(1, len(unit_code) // 4),
        ))

    n_lines = len(valid_line_numbers(target_code))
    n_mutants = len(mutants)
    sel_cfg = get_settings().selection
    rows: list[dict[str, Any]] = []
    for alpha in alphas:
        selector = JointSelector(
            sel_cfg, alpha=alpha, beta=sel_cfg.beta,
            budget_tokens=sel_cfg.budget_tokens, max_tests=sel_cfg.max_tests,
            kill_preserving=sel_cfg.kill_preserving,
        )
        result = selector.select(candidates, total_coverable_lines=n_lines, total_mutants=n_mutants)
        rows.append({
            "sample_id": rec["sample_id"],
            "alpha": alpha,
            "selected_tests": len(result.selected_ids),
            "candidate_tests": len(units),
            "SC": round(float(result.coverage_rate), 4),
            "MS": round(float(result.kill_rate), 4),
            "objective": round(float(result.objective_value), 4),
            "termination": result.termination,
            "official_ms": rec["official_ms"],
            "official_sc": rec["official_sc"],
        })
    return {"rows": rows, "skip": ""}


def main() -> int:
    p = argparse.ArgumentParser(description="α 敏感性分析（离线重放联合筛选，零积分）")
    p.add_argument("--runs", default="outputs/runs/2026-11-27_B8_42_qwen-plus")
    p.add_argument("--projects", default="data/projects")
    p.add_argument("--output", default="outputs/reports/alpha_sensitivity.csv")
    p.add_argument("--alphas", default="0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9")
    p.add_argument("--limit", type=int, default=0, help="只跑前 N 个样本（0=全量）")
    p.add_argument("--verify", action="store_true", help="验证模式（自动找一个有变异体的样本）")
    p.add_argument("--workers", type=int, default=6, help="并行进程数（进程内并行，Windows 下建议 1）")
    p.add_argument("--shard", type=int, default=1, help="分片数（多进程独立运行，共 shard 片）")
    p.add_argument("--shard-id", type=int, default=0, help="当前分片编号（0..shard-1）")
    p.add_argument("--mut-workers", type=int, default=0,
                   help="单个样本内变异执行的并行 worker 数；0=自动（Linux 用 cpu-1，Windows 用 1）")
    args = p.parse_args()

    # 变异执行并行度：显式指定优先；否则 Linux 自动（cpu-1），Windows 强制 1
    if args.mut_workers > 0:
        os.environ["MUTATION_PARALLEL_WORKERS"] = str(args.mut_workers)
    elif sys.platform.startswith("win"):
        os.environ["MUTATION_PARALLEL_WORKERS"] = "1"
    # Linux 且不指定：不设该变量，让 mutation_tester 自动用 cpu-1

    runs = Path(args.runs)
    projects = Path(args.projects)
    output = Path(args.output)
    alphas = [float(x) for x in args.alphas.split(",")]

    records = load_sample_records(runs)
    if args.verify:
        records = records[:30]  # 验证模式取前30，找到有变异体的即可
    elif args.limit:
        records = records[:args.limit]
    # 分片：把样本按 hash 分到 shard 片，每片独立进程串行处理
    if args.shard > 1:
        records = [r for i, r in enumerate(records) if i % args.shard == args.shard_id]
    print(f"[alpha_scan] 待处理样本={len(records)}  alpha点={alphas}  "
          f"分片={args.shard_id}/{args.shard}  进程内并行={args.workers}", flush=True)
    if not records:
        return 1

    rows: list[dict[str, Any]] = []
    skips: dict[str, int] = defaultdict(int)
    done = 0
    if args.workers <= 1:
        # 串行（Windows 最稳，pytest 环境干净）
        for rec in records:
            res = process_sample(rec, str(projects), alphas)
            if res["skip"]:
                skips[res["skip"]] += 1
            else:
                rows.extend(res["rows"])
            done += 1
            print(f"[alpha_scan] 完成 {done}/{len(records)}（有效行 {len(rows)}）", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as exe:
            futures = {exe.submit(process_sample, rec, str(projects), alphas): rec for rec in records}
            for fut in as_completed(futures):
                try:
                    res = fut.result()
                except Exception:
                    skips["exception"] += 1
                    continue
                if res["skip"]:
                    skips[res["skip"]] += 1
                else:
                    rows.extend(res["rows"])
                done += 1
                if done % 10 == 0:
                    print(f"[alpha_scan] 完成 {done}/{len(records)}（有效行 {len(rows)}）", flush=True)

    if not rows:
        print("[alpha_scan] 无有效结果")
        return 1

    # 验证：alpha=0.4 回放 vs 正式实验
    v04 = [r for r in rows if abs(r["alpha"] - 0.4) < 1e-9]
    if v04:
        dms = [r["MS"] - r["official_ms"] for r in v04]
        dsc = [r["SC"] - r["official_sc"] for r in v04]
        exact_ms = sum(1 for d in dms if abs(d) < 0.01)
        exact_sc = sum(1 for d in dsc if abs(d) < 0.01)
        print("\n=== 验证 alpha=0.4 回放 vs 正式实验 ===", flush=True)
        print(f"  有效样本={len(v04)}  MS一致(±0.01)={exact_ms}/{len(v04)}  "
              f"SC一致(±0.01)={exact_sc}/{len(v04)}  MS平均差={sum(dms)/len(dms):+.4f} "
              f"SC平均差={sum(dsc)/len(dsc):+.4f}", flush=True)
        if args.verify:
            for r in v04[:5]:
                print(f"    {r['sample_id'][:44]:44} 回放MS={r['MS']:.3f}/SC={r['SC']:.3f} "
                      f"正式MS={r['official_ms']:.3f}/SC={r['official_sc']:.3f}", flush=True)

    # 各 alpha 均值
    print("\n=== 各 alpha 均值（选中测试集）===", flush=True)
    by_alpha: dict[float, list[dict]] = defaultdict(list)
    for r in rows:
        by_alpha[r["alpha"]].append(r)
    print(f"{'alpha':>6} {'N':>4} {'SC':>7} {'MS':>7} {'用例数':>7} {'候选数':>7}", flush=True)
    for alpha in sorted(by_alpha):
        g = by_alpha[alpha]
        n = len(g)
        sc = sum(r["SC"] for r in g) / n
        ms = sum(r["MS"] for r in g) / n
        st = sum(r["selected_tests"] for r in g) / n
        ct = sum(r["candidate_tests"] for r in g) / n
        print(f"{alpha:>6.1f} {n:>4} {sc:>7.4f} {ms:>7.4f} {st:>7.2f} {ct:>7.2f}", flush=True)

    print(f"\n跳过统计: {dict(skips)}", flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    import csv
    with output.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"[alpha_scan] 明细已写入 {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
