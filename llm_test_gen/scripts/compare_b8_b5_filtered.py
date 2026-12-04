"""
B8 全流程 vs B5+过滤器：同口径严格配对（2026-12-04）
=====================================================

目的：回应"B5 加个过滤器是不是就够了、是不是更便宜"。
做法：取 B8 与 B5+过滤共同覆盖的样本，按 (seed, sample_id) 配对做 Wilcoxon 检验，
      避免直接比较两批样本量不同的绝对值（360 vs 324）造成误判。

输入：
  --replay  ea_eb_offline_replay.py --mode replay 产出的逐样本 CSV（含 B2/B5+过滤）
  --ee      E-E_per-sample_主对比.csv（其中 comparison='B8 vs B5' 的 target 列为 B8 绝对值）

口径说明：
  - B5+过滤的 token_cost 直接取自 final_metrics（过滤是静态后处理，不额外消耗 token），
    故与 B5 原始一致，这不是 bug。
  - ER（可执行率）高好；TC（token 成本）低好。

用法（在项目根 llm_test_gen/ 下）：
  python -m scripts.compare_b8_b5_filtered \
      --replay <ea_eb_replay_per_sample.csv> --ee <E-E_per-sample_主对比.csv>

依赖：标准库 + scipy。零 LLM 调用，不花积分。
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
from pathlib import Path

try:
    from scipy.stats import wilcoxon
    _HAS_SCIPY = True
except ImportError:
    _HAS_SCIPY = False

# E-E 指标名 -> replay CSV 列名
METRIC_MAP = {
    "HR": "hr_after",
    "MS": "mutation_score",
    "SC": "statement_coverage",
    "BC": "branch_coverage",
    "ER": "executable_rate",
    "TC": "token_cost",
}
# 方向：high=越大越好，low=越小越好
BETTER = {"HR": "low", "TC": "low", "MS": "high", "SC": "high", "BC": "high", "ER": "high"}


def load_replay(path: Path) -> dict:
    b5 = {}
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["config"] == "B5":
                b5[(r["seed"], r["sample_id"])] = r
    return b5


def load_b8(path: Path) -> dict:
    b8 = {}
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["comparison"] == "B8 vs B5" and r["metric"] in METRIC_MAP and r["target"].strip() != "":
                b8.setdefault((r["seed"], r["sample"]), {})[r["metric"]] = float(r["target"])
    return b8


def main():
    ap = argparse.ArgumentParser(description="B8  vs B5+过滤 同口径配对检验")
    ap.add_argument("--replay", required=True, type=Path, help="ea_eb_replay_per_sample.csv")
    ap.add_argument("--ee", required=True, type=Path, help="E-E_per-sample_主对比.csv")
    args = ap.parse_args()

    if not args.replay.exists() or not args.ee.exists():
        print("找不到输入文件", file=sys.stderr)
        sys.exit(1)
    if not _HAS_SCIPY:
        print("[提示] 未安装 scipy，p 值将显示为 n/a")

    b5 = load_replay(args.replay)
    b8 = load_b8(args.ee)
    common = set(b5) & set(b8)
    print(f"B5+过滤样本 {len(b5)} / B8 样本 {len(b8)} / 共同样本 {len(common)}")
    print("\n=== B8 vs B5+过滤 同样本配对（Wilcoxon）===")
    print(f"{'指标':<4} {'B8':>10} {'B5+过滤':>10} {'B8差值':>10}  {'p':>10}  结论")
    for m, col in METRIC_MAP.items():
        x, y = [], []
        for k in common:
            if m not in b8[k]:
                continue
            v = b5[k].get(col, "")
            if str(v).strip() == "":
                continue
            x.append(b8[k][m])
            y.append(float(v))
        if not x or len(x) < 2:
            continue
        p = wilcoxon(x, y).pvalue if _HAS_SCIPY else None
        mx, my = statistics.mean(x), statistics.mean(y)
        diff = mx - my
        better_this = diff > 0 if BETTER[m] == "high" else diff < 0
        if p is None:
            verdict = "n/a"
        elif p >= 0.05:
            verdict = "打平"
        else:
            verdict = "B8 显著更好" if better_this else "B5+过滤 显著更好"
        pstr = "n/a" if p is None else f"{p:.3g}"
        print(f"{m:<4} {mx:>10.4f} {my:>10.4f} {diff:>+10.4f}  {pstr:>10}  {verdict}")

    print("\n口径提示：B5+过滤 的 token 来自 final_metrics（过滤为静态后处理，不额外消耗），")
    print("         故与 B5 原始一致；B5 执行反馈多轮重生成导致 token 高于 B8。")


if __name__ == "__main__":
    main()
