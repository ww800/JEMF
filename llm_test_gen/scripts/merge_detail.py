#!/usr/bin/env python3
"""
多种子 detail 合并（供 equivalence_analysis.py 使用）
=====================================================
问题背景：equivalence_analysis.py 的 load_detail() 以 (config, sample) 为键，
多个种子的同一样本会互相覆盖。做多种子等效性分析前，必须先把各种子
aggregate_runs 产出的 detail 按 (config, sample) 取均值，合成一份。

本脚本固化 2026-11-20 中期检验时的手工步骤，避免全量时再手搓一遍。

口径：
- 数值列按可用值取算术平均；
- 只纳入 status=completed 的行（failed 样本的残缺指标不参与均值）；
- 非数值列（fail_reason / last_stage）取首个非空值，仅供追溯；
- 输出 coverage 列记录每个 (config, sample) 由几个种子合成，便于核对均衡性。

用法：
    # 先按种子聚合
    for S in 42 2024 2025; do
      python -m scripts.aggregate_runs --date 2026-11-20 --seed $S --prefix run_s$S
    done
    # 再合并
    python -m scripts.merge_detail --inputs outputs/reports/run_s42_detail.csv \
        outputs/reports/run_s2024_detail.csv outputs/reports/run_s2025_detail.csv \
        --out outputs/reports/merged_detail.csv
"""
from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from pathlib import Path

NUM_COLS = (
    "rounds", "SC", "BC", "ER", "MS", "HR",
    "tests_total", "tests_passed", "mutants", "mutants_killed", "TC",
)
TEXT_COLS = ("fail_reason", "last_stage")
OUT_COLS = (
    "config", "sample", "status", *NUM_COLS, *TEXT_COLS, "n_seeds",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多种子 detail 按 (config, sample) 取均值合并")
    parser.add_argument("--inputs", nargs="+", required=True, help="各种子的 detail CSV 路径")
    parser.add_argument("--out", required=True, help="输出合并后的 detail CSV 路径")
    parser.add_argument(
        "--include-failed", action="store_true",
        help="把 failed 行也纳入均值（默认只取 completed，避免残缺指标污染）",
    )
    args = parser.parse_args(argv)

    rows_by_key: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for path in args.inputs:
        with Path(path).open(encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                if not args.include_failed and str(row.get("status", "")).lower() != "completed":
                    continue
                rows_by_key[(row["config"], row["sample"])].append(row)

    out_rows: list[dict] = []
    coverage: Counter[int] = Counter()
    for (config, sample), rows in sorted(rows_by_key.items()):
        merged: dict[str, object] = {"config": config, "sample": sample, "status": "completed"}
        for col in NUM_COLS:
            vals = []
            for r in rows:
                try:
                    vals.append(float(r[col]))
                except (TypeError, ValueError, KeyError):
                    pass
            merged[col] = sum(vals) / len(vals) if vals else ""
        for col in TEXT_COLS:
            merged[col] = next((r[col] for r in rows if r.get(col)), "")
        merged["n_seeds"] = len(rows)
        coverage[len(rows)] += 1
        out_rows.append(merged)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUT_COLS)
        writer.writeheader()
        writer.writerows(out_rows)

    print(f"[merge] 输入 {len(args.inputs)} 份 detail，输出 {len(out_rows)} 行 → {out_path}")
    print(f"[merge] 每 (config, sample) 的种子覆盖数分布: {dict(sorted(coverage.items()))}")
    print(f"[merge] 配置分布: {dict(sorted(Counter(r['config'] for r in out_rows).items()))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
