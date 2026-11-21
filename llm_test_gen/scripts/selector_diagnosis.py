#!/usr/bin/env python3
"""
联合筛选器离线诊断（不重跑 LLM、不改生产代码）
==============================================
问题：B8（启用联合筛选）的 MS 在 6 个样本上低于 B10（关闭筛选），
需要判断是"参数/终止条件把能杀变异体的测试砍掉"，还是"随机生成差异"。

两种证据：
1) synthetic：构造一个小候选池，证明当前 gain<=0 终止条件会放弃
   "只新增杀伤、不新增覆盖、但成本高"的用例，即使它是唯一杀掉某变异体的用例。
2) replay：从 mid432 的 B8 records.jsonl 取出筛选前最优代码，离线重建候选池，
   用当前/候选参数重跑选择，比较 union kill / union coverage。

用法：
    python -m scripts.selector_diagnosis --mode synthetic
    python -m scripts.selector_diagnosis --mode replay \
        --sample 'click::src/click/core.py::MultiCommand.to_info_dict' --seed 42
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Iterable, Optional

from config.config import SelectionConfig
from core.metrics import MetricEvaluator, generate_mutants, valid_line_numbers
from core.pipeline import Pipeline
from modules.selector import CandidateTest, JointSelector
from scripts.run_baseline import extract_method_source
from scripts.run_experiment import _resolve_sample_file

REPORT = "outputs/reports/selector_diagnosis.md"


def _score(rec: dict) -> float:
    return sum(
        float(rec.get(k, 0.0)) * w
        for k, w in {
            "statement_coverage": 0.25,
            "branch_coverage": 0.25,
            "executable_rate": 0.25,
            "mutation_score": 0.25,
        }.items()
    )


def synthetic_report() -> str:
    """构造候选池：t3 唯一杀 m8，但只新增 0 行覆盖且成本占 95%。"""
    # 8 个变异体、10 行可覆盖行
    lines = set(range(1, 11))
    mutants = {f"m{i}" for i in range(1, 9)}
    pool = [
        CandidateTest(test_id="t1_cheap", covered_lines={1, 2, 3, 4},
                      killed_mutants={"m1", "m2", "m3"}, token_cost=80),
        CandidateTest(test_id="t2_cheap", covered_lines={5, 6, 7},
                      killed_mutants={"m4", "m5", "m6"}, token_cost=80),
        CandidateTest(test_id="t3_rare_killer", covered_lines=set(),
                      killed_mutants={"m7"}, token_cost=3040),
    ]
    total_c = sum(c.token_cost for c in pool)
    lines_out = [
        "# 联合筛选器机制复现（合成样例）",
        "",
        f"- 候选池：{len(pool)} 个用例，总 token={total_c}",
        "- t1/t2 便宜，覆盖大部分行并杀 m1–m6；t3 是唯一能杀 m7 的用例，",
        "  但它不新增覆盖行，且成本占 95%（归一化成本≈0.95）。",
        "- 当前参数：α=0.4、β=0.1、预算 8000、上限 30。",
        "",
        "## 当前实现的逐轮收益",
        "",
        "| 候选 | 归一化成本 | 新覆盖 | 新杀伤 | gain | efficiency | 会被选吗 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    current_cov: set[int] = set()
    current_kill: set[str] = set()
    for c in pool:
        nc = c.token_cost / total_c
        new_cov = len((current_cov | c.covered_lines) - current_cov)
        new_kill = len((current_kill | c.killed_mutants) - current_kill)
        gain = 0.4 * new_cov / len(lines) + 0.6 * new_kill / len(mutants) - 0.1 * nc
        eff = gain / nc if nc else 0.0
        lines_out.append(
            f"| {c.test_id} | {nc:.3f} | {new_cov} | {new_kill} | {gain:+.4f} | {eff:+.3f} | "
            f"{'是' if gain > 0 else '否（gain<=0 提前停止）'} |"
        )
        if gain > 0:
            current_cov |= c.covered_lines
            current_kill |= c.killed_mutants

    variants = [
        ("当前 α=.4 β=.1", SelectionConfig(alpha=0.4, beta=0.1, budget_tokens=8000, max_tests=30)),
        ("β=0（收益不算成本罚）", SelectionConfig(alpha=0.4, beta=0.0, budget_tokens=8000, max_tests=30)),
        ("α=.2（更重变异）", SelectionConfig(alpha=0.2, beta=0.1, budget_tokens=8000, max_tests=30)),
        ("β=.05", SelectionConfig(alpha=0.4, beta=0.05, budget_tokens=8000, max_tests=30)),
    ]
    lines_out += [
        "",
        "## 不同参数下的选择结果",
        "",
        "| 参数 | 选中 | union 覆盖 | union 杀伤 | MS 估计 |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for name, cfg in variants:
        r = JointSelector(cfg).select(pool, total_coverable_lines=len(lines), total_mutants=len(mutants))
        kill_union: set[str] = set()
        cov_union: set[int] = set()
        for c in r.selected_tests:
            kill_union |= c.killed_mutants
            cov_union |= c.covered_lines
        lines_out.append(
            f"| {name} | {','.join(r.selected_ids) or '无'} | {len(cov_union)}/{len(lines)} "
            f"| {len(kill_union)}/{len(mutants)} | {len(kill_union)/len(mutants):.3f} |"
        )
    lines_out += [
        "",
        "**结论**：当前参数下 t3 因 `gain<=0` 被放弃，MS 上限只能到 6/8；",
        "降低 β 或提高变异权重后，t3 会被选入，MS 到 7/8。",
        "说明「无正收益提前终止」与「不牺牲变异得分」的论文承诺存在冲突，",
        "属于方法实现/参数问题，不是统计噪声。",
        "",
    ]
    return "\n".join(lines_out)


def _load_dataset_row(sample_id: str) -> dict:
    path = Path("outputs/dataset/eval_set_120.csv")
    with path.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            if row.get("sample_id") == sample_id:
                return row
    raise KeyError(f"样本不在数据集中: {sample_id}")


def _best_preselect_code(run_dir: Path, sample_id: str) -> tuple[Optional[str], Optional[dict]]:
    records = run_dir / "records.jsonl"
    best_rec: Optional[dict] = None
    best_score = -1.0
    with records.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("sample_id") != sample_id:
                continue
            if rec.get("channel") == "selection":
                continue
            code = rec.get("test_code") or ""
            if not code.strip():
                continue
            sc = _score(rec)
            if sc > best_score:
                best_score, best_rec = sc, rec
    if best_rec is None:
        return None, None
    return best_rec["test_code"], best_rec


def _union_metrics(selected: Iterable[CandidateTest], L: int, M: int) -> tuple[int, int, float, float]:
    cov: set[int] = set()
    kill: set[str] = set()
    for c in selected:
        cov |= c.covered_lines
        kill |= c.killed_mutants
    return len(cov), len(kill), len(cov) / L if L else 0.0, len(kill) / M if M else 0.0


def replay_report(sample_id: str, seed: int) -> str:
    row = _load_dataset_row(sample_id)
    csv_path = Path("outputs/dataset/eval_set_120.csv")
    target_file = _resolve_sample_file(
        row["file"], csv_path.parent, row.get("project", ""), row.get("source_version", "")
    )
    qualified = row["method_name"]
    if row.get("class_name"):
        qualified = f"{row['class_name']}.{qualified}"
    target_code, _ = extract_method_source(target_file, qualified)
    valid_lines = valid_line_numbers(target_code)
    mutants = generate_mutants(target_code)

    run_dir = Path(f"outputs/runs/2026-11-20_B8_{seed}_minimax-m3.1-flash")
    before_code, best_rec = _best_preselect_code(run_dir, sample_id)
    if before_code is None:
        return f"# 筛选器回放失败\n\n样本 {sample_id} seed={seed} 未找到筛选前记录。\n"

    prefix, units = Pipeline._split_test_units(before_code)
    evaluator = MetricEvaluator()
    full_outcome = evaluator.evaluate(
        target_code, before_code, mutants=mutants, seed=seed, compute_mutation=True
    )
    full_killed = len(full_outcome.killed_mutants)
    full_valid = bool(full_outcome.valid_oracle)
    full_passed = int(full_outcome.metrics.get("passed_count", 0))
    full_errors = int(full_outcome.metrics.get("errors_count", 0))
    pool: list[CandidateTest] = []
    cand_diag: list[dict] = []
    for name, unit in units:
        single = Pipeline._compose_code(prefix, [unit])
        outcome = evaluator.evaluate(
            target_code, single, mutants=mutants, seed=seed, compute_mutation=True
        )
        covered, killed = set(outcome.metrics["covered_lines"]), set(outcome.killed_mutants)
        cand_diag.append({
            "test_id": name,
            "passed": int(outcome.metrics.get("passed_count", 0)),
            "errors": int(outcome.metrics.get("errors_count", 0)),
            "valid_oracle": bool(outcome.valid_oracle),
            "killed": len(killed),
        })
        pool.append(
            CandidateTest(
                test_id=name,
                test_code=unit,
                covered_lines=covered,
                killed_mutants=killed,
                token_cost=max(1, len(unit) // 4),
            )
        )

    cfg = SelectionConfig()
    variants = [
        ("当前 α=.4 β=.1", SelectionConfig(alpha=0.4, beta=0.1,
                                        budget_tokens=cfg.budget_tokens, max_tests=cfg.max_tests)),
        ("β=0", SelectionConfig(alpha=0.4, beta=0.0,
                                budget_tokens=cfg.budget_tokens, max_tests=cfg.max_tests)),
        ("α=.2 β=.1", SelectionConfig(alpha=0.2, beta=0.1,
                                      budget_tokens=cfg.budget_tokens, max_tests=cfg.max_tests)),
        ("β=.05", SelectionConfig(alpha=0.4, beta=0.05,
                                  budget_tokens=cfg.budget_tokens, max_tests=cfg.max_tests)),
        ("关闭筛选", SelectionConfig(enable_joint_selection=False,
                                  budget_tokens=cfg.budget_tokens, max_tests=cfg.max_tests)),
    ]

    full_cov, full_kill, full_sc, full_ms = _union_metrics(pool, len(valid_lines), len(mutants))
    lines_out = [
        "# 联合筛选器真实样本回放",
        "",
        f"- 样本：`{sample_id}`，seed={seed}",
        f"- 筛选前最优轮：score={_score(best_rec):.4f}，SC={best_rec.get('statement_coverage')}, "
        f"MS={best_rec.get('mutation_score')}",
        f"- 候选池：{len(pool)} 个测试；可覆盖行 L={len(valid_lines)}；变异体 M={len(mutants)}",
        f"- 筛选前整段代码复评：passed={full_passed}, errors={full_errors}, "
        f"valid_oracle={full_valid}, killed={full_killed}/{len(mutants)}",
        f"- 全量候选 union：覆盖 {full_cov}/{len(valid_lines)}，杀伤 {full_kill}/{len(mutants)}，"
        f"MS={full_ms:.3f}",
        "",
        "## 单用例候选评估诊断（为什么杀伤信息可能丢失）",
        "",
        "| 用例 | passed | errors | valid_oracle | killed |",
        "| --- | ---: | ---: | --- | ---: |",
    ]
    for d in cand_diag:
        lines_out.append(
            f"| {d['test_id']} | {d['passed']} | {d['errors']} | {d['valid_oracle']} | {d['killed']} |"
        )
    lines_out += [
        "",
        "## 不同参数下的选择结果",
        "",
        "| 参数 | 选中/候选 | 新覆盖 | 新杀伤 | SC 估计 | MS 估计 | 终止原因 |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    results: dict[str, set[str]] = {}
    for name, scfg in variants:
        result = JointSelector(scfg).select(
            pool, total_coverable_lines=len(valid_lines), total_mutants=len(mutants)
        )
        cov, kill, est_sc, est_ms = _union_metrics(result.selected_tests, len(valid_lines), len(mutants))
        results[name] = set(result.selected_ids)
        lines_out.append(
            f"| {name} | {len(result.selected_ids)}/{len(pool)} | {cov}/{len(valid_lines)} "
            f"| {kill}/{len(mutants)} | {est_sc:.3f} | {est_ms:.3f} | {result.termination} |"
        )

    current = results["当前 α=.4 β=.1"]
    dropped = [c for c in pool if c.test_id not in current]
    if dropped:
        lines_out += [
            "",
            "## 当前参数下被砍掉的用例",
            "",
            "| 用例 | 新覆盖行数 | 新杀伤数 | 成本 | 是否唯一杀某变异体 |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
        cov_so_far: set[int] = set()
        kill_so_far: set[str] = set()
        for c in pool:
            if c.test_id in current:
                cov_so_far |= c.covered_lines
                kill_so_far |= c.killed_mutants
        for c in dropped:
            unique_kills = sorted(c.killed_mutants - kill_so_far)
            lines_out.append(
                f"| {c.test_id} | {len(c.covered_lines - cov_so_far)} | {len(c.killed_mutants - kill_so_far)} "
                f"| {c.token_cost} | {','.join(unique_kills) or '否'} |"
            )
    lines_out.append("")
    return "\n".join(lines_out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="联合筛选器离线诊断")
    parser.add_argument("--mode", choices=("synthetic", "replay"), default="synthetic")
    parser.add_argument("--sample", default="click::src/click/core.py::MultiCommand.to_info_dict")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default=REPORT)
    args = parser.parse_args(argv)

    if args.mode == "synthetic":
        report = synthetic_report()
    else:
        report = replay_report(args.sample, args.seed)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(report)
    print(f"\n[写出] {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
