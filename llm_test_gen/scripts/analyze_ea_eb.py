"""
E-A / E-B 结果分析：离线过滤回放的可复现统计（2026-12-04）
==========================================================

输入：ea_eb_offline_replay.py 产出的逐样本 CSV（B2/B5 + B8 同款过滤器）。
回答两个审稿问题：
  E-A：给轻量配置(B2/B5)加装 B8 同款过滤器后，HR 是否显著下降？
       B2/B5 过滤后的 MS/SC/BC/ER 是否打平（三维度不劣于彼此、不劣于 B8）？
  E-B：过滤是否"免费"（不额外消耗 token、不掉质量指标）？

注意口径：
  - 空值指标 = kept_count=0 且评测器对空代码返回失败，不是数据丢失。
  - HR 对空集记 0.0（复刻 pipeline._measure_hallucination("")）。
  - 过滤过度率 = kept_count==0 的样本占比，必须与 HR 降幅一起报告，
    否则"HR 降得多"可能是"把测试滤没了"换来的。

用法（在项目根 llm_test_gen/ 下）：
  python -m scripts.analyze_ea_eb \
      --csv  <ea_eb_replay_per_sample.csv 路径> \
      [--seed-dir <三份 seed*.csv 所在目录，做一致性核对>] \
      [--ee <E2预览_方法级_主对比.csv 路径，做 B8 对比>]

依赖：标准库 + scipy（仅 Wilcoxon 检验用；缺失时跳过 p 值并提示）。
零 LLM 调用，不花积分。
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
from collections import defaultdict
from pathlib import Path

try:
    from scipy.stats import wilcoxon
    _HAS_SCIPY = True
except ImportError:
    _HAS_SCIPY = False

METRICS = ["hr_before", "hr_after", "mutation_score", "statement_coverage",
           "branch_coverage", "executable_rate"]
NUMERIC_COLS = METRICS + ["token_cost", "removed_count", "kept_count",
                          "total_tests", "passed_count", "failed_count"]


def load(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for c in NUMERIC_COLS:
            v = r.get(c, "")
            r[c] = float(v) if str(v).strip() != "" else None
    return rows


def fmt(v, nd=4):
    return "NA" if v is None else f"{v:.{nd}f}"


def key(r):
    return (r["config"], r["seed"], r["sample_id"])


def consistency(single: list[dict], seed_dir: Path) -> None:
    """单进程版 vs 三并行版逐格核对，证明可复现。"""
    merged = []
    for s in (42, 2024, 2025):
        p = seed_dir / f"ea_eb_replay_seed{s}.csv"
        if p.exists():
            merged += load(p)
    if not merged:
        print(f"[一致性核对] 跳过：{seed_dir} 下未找到 seed*.csv")
        return
    a = {key(r): r for r in single}
    b = {key(r): r for r in merged}
    print(f"[一致性核对] 单进程 {len(single)} 行 / 并行合并 {len(merged)} 行")
    print(f"[一致性核对] 键集合相同: {set(a) == set(b)}")
    diffs = []
    for k in a:
        if k not in b:
            continue
        for c in NUMERIC_COLS:
            if a[k][c] != b[k][c]:
                diffs.append((k, c, a[k][c], b[k][c]))
    print(f"[一致性核对] 数值差异 {len(diffs)} 格")
    for k, c, x, y in diffs[:5]:
        print(f"    差异 {k} {c}: 单={x} 并={y}")


def mean_of(rows, col):
    vals = [r[col] for r in rows if r[col] is not None]
    return statistics.mean(vals) if vals else None


def wilcoxon_pair(x, y):
    if not _HAS_SCIPY or len(x) < 2:
        return None
    try:
        return wilcoxon(x, y).pvalue
    except Exception:
        return None


def p_str(p):
    if p is None:
        return "n/a"
    return "显著" if p < 0.05 else "不显著"


def analyze(rows: list[dict]) -> None:
    cfgs = sorted({r["config"] for r in rows})
    print("\n=== 1. 数据规模 ===")
    for cfg in cfgs:
        rs = [r for r in rows if r["config"] == cfg]
        print(f"  {cfg}: n={len(rs)}  种子={sorted({r['seed'] for r in rs})}")

    print("\n=== 2. HR 降幅（过滤有效性）===")
    for cfg in cfgs:
        rs = [r for r in rows if r["config"] == cfg]
        hb = [r["hr_before"] for r in rs if r["hr_before"] is not None]
        ha = [r["hr_after"] for r in rs if r["hr_after"] is not None]
        p = wilcoxon_pair(hb, ha)
        drop = 100 * (statistics.mean(hb) - statistics.mean(ha)) / statistics.mean(hb) if statistics.mean(hb) else 0
        print(f"  {cfg}: HR {fmt(statistics.mean(hb))} -> {fmt(statistics.mean(ha))} "
              f"(降 {drop:.1f}%)  p={p} {p_str(p)}")

    print("\n=== 3. 过滤后 B2 vs B5 配对检验（同 seed 同样本）===")
    if len(cfgs) >= 2:
        c2, c5 = "B2", "B5"
        for col in METRICS:
            d = defaultdict(dict)
            for r in rows:
                if r[col] is None:
                    continue
                d[(r["seed"], r["sample_id"])][r["config"]] = r[col]
            pairs = [(v[c2], v[c5]) for v in d.values() if c2 in v and c5 in v]
            if not pairs:
                continue
            x = [a for a, _ in pairs]
            y = [b for _, b in pairs]
            p = wilcoxon_pair(x, y)
            print(f"  {col:20s} n={len(pairs):4d} {c2}={fmt(statistics.mean(x))} "
                  f"{c5}={fmt(statistics.mean(y))} p={p} {p_str(p)}")

    print("\n=== 4. 过滤过度率（kept_count=0，测试被全剔光）===")
    for cfg in cfgs:
        rs = [r for r in rows if r["config"] == cfg]
        z = [r for r in rs if r["kept_count"] == 0]
        print(f"  {cfg}: {len(z)}/{len(rs)} = {100 * len(z) / len(rs):.1f}%")

    print("\n=== 5. 剔除测试占比 & token（过滤是否免费）===")
    for cfg in cfgs:
        rs = [r for r in rows if r["config"] == cfg]
        rem = sum(r["removed_count"] or 0 for r in rs)
        tot = sum(r["total_tests"] or 0 for r in rs)
        tok = mean_of(rs, "token_cost")
        print(f"  {cfg}: 剔除 {rem:.0f}/{tot:.0f} ({100 * rem / tot:.1f}%)  "
              f"token 均值 {fmt(tok, 1)}（过滤为静态后处理，不额外消耗）")


def ee_compare(ee_path: Path) -> None:
    """从 E-E 方法级表读取 B8 vs B2/B5 的检验结论（ Holmes 校正后）。"""
    if not ee_path.exists():
        print(f"[B8 对比] 跳过：找不到 {ee_path}")
        return
    with open(ee_path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    print("\n=== 6. 与 B8 对比（E-E 方法级 Holm 检验，供交叉印证）===")
    for cmp in ("B8 vs B2", "B8 vs B5"):
        sub = [r for r in rows if r["comparison"] == cmp]
        if not sub:
            continue
        print(f"  {cmp}:")
        for m in ("HR", "MS", "SC", "BC", "ER", "TC"):
            hit = [r for r in sub if r["metric"] == m]
            if not hit:
                continue
            r = hit[0]
            print(f"    {m}: n_methods={r.get('n_methods', 'NA')} "
                  f"mean_diff={fmt(float(r['mean_diff']), 2)} "
                  f"p_holm={r.get('p_holm', 'NA')} 显著={r.get('significant', 'NA')}")


def main():
    ap = argparse.ArgumentParser(description="E-A/E-B 逐样本结果分析")
    ap.add_argument("--csv", required=True, type=Path, help="ea_eb_replay_per_sample.csv 路径")
    ap.add_argument("--seed-dir", type=Path, default=None, help="三份 ea_eb_replay_seed*.csv 所在目录")
    ap.add_argument("--ee", type=Path, default=None, help="E2预览_方法级_主对比.csv 路径（B8 对比）")
    args = ap.parse_args()

    if not args.csv.exists():
        print(f"找不到 {args.csv}", file=sys.stderr)
        sys.exit(1)
    if not _HAS_SCIPY:
        print("[提示] 未安装 scipy，Wilcoxon p 值将显示为 n/a（其余统计正常）")

    rows = load(args.csv)
    print(f"读取 {args.csv}: {len(rows)} 行")
    if args.seed_dir:
        consistency(rows, args.seed_dir)
    analyze(rows)
    if args.ee:
        ee_compare(args.ee)


if __name__ == "__main__":
    main()
