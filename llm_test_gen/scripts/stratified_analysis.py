#!/usr/bin/env python3
"""
复杂度分层探索性分析
====================
目的：在正确口径（completed-only、3 种子均值）的 mid432 数据上，检验
"B8 是否在复杂方法上更有优势"这一线索是否足够稳，值得在全量 120 样本中
作为预注册假设验证。

本脚本只做离线分析，不重跑实验、不改方法参数、不改 Δ=0.05、不动 B1–B4。

输出：
- outputs/reports/complexity_stratified.md  （人读报告）
- outputs/reports/complexity_stratified.csv （机读明细）

统计口径：
- 配对单位是同一样本跨配置比较；B8 为处理组，基线默认 B5/B9/B10。
- 越高越好指标：SC/BC/MS，报告均值差、中位差、符号一致率、TOST(Δ=0.05) p。
- 越低越好指标：HR/TC，报告均值差、中位差、符号一致率、单侧 Wilcoxon p。
- 另报双侧 Wilcoxon p 与配对方向 δ=(正差数−负差数)/n，仅作效应量参考。
- 复杂层 vs 其他层的交互用 Mann–Whitney U 检验；n 很小，只作探索性证据。

用法：
    python -m scripts.stratified_analysis \
        --detail outputs/reports/mid432_detail_check.csv \
        --dataset outputs/dataset/eval_set_120.csv \
        --treatment B8 --baselines B5,B9,B10
"""
from __future__ import annotations

import argparse
import csv
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Optional

try:
    from scipy import stats as scipy_stats
except ImportError:  # pragma: no cover
    scipy_stats = None

METRICS = ("SC", "BC", "MS", "HR", "TC")
HIGHER_BETTER = ("SC", "BC", "MS")
LOWER_BETTER = ("HR", "TC")
LEVELS = ("简单", "中等", "复杂")


def _num(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_detail(path: Path) -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    with path.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            if str(row.get("status", "")).lower() not in {"completed", "success"}:
                continue
            rows[(row["config"], row["sample"])] = row
    return rows


def load_levels(path: Path) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    with path.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            sid = row.get("sample_id", "")
            if not sid or sid in meta:
                continue
            meta[sid] = {
                "level": row.get("complexity_level", ""),
                "project": row.get("project", ""),
                "loc": row.get("loc", ""),
                "cc": row.get("cyclomatic_complexity", ""),
            }
    return meta


def mean_ci(values: list[float]) -> tuple[float, float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean = sum(values) / n
    if n < 2:
        return mean, mean, mean
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    se = math.sqrt(var / n)
    return mean, mean - 1.96 * se, mean + 1.96 * se


def cliffs_delta(diffs: list[float]) -> float:
    pos = sum(1 for d in diffs if d > 1e-12)
    neg = sum(1 for d in diffs if d < -1e-12)
    return (pos - neg) / len(diffs) if diffs else 0.0


def sign_stats(diffs: list[float]) -> tuple[int, int, int, float]:
    pos = sum(1 for d in diffs if d > 1e-12)
    neg = sum(1 for d in diffs if d < -1e-12)
    zero = len(diffs) - pos - neg
    consistency = max(pos, neg) / (pos + neg) if (pos + neg) else 0.0
    return pos, zero, neg, consistency


def wilcoxon_p(diffs: list[float], alternative: str = "two-sided") -> Optional[float]:
    if scipy_stats is None or len(diffs) < 5 or all(abs(d) < 1e-12 for d in diffs):
        return None
    try:
        return float(scipy_stats.wilcoxon(diffs, alternative=alternative).pvalue)
    except ValueError:
        return None


def tost_p(diffs: list[float], delta: float) -> Optional[float]:
    if scipy_stats is None or len(diffs) < 5:
        return None
    if all(abs(d) < 1e-12 for d in diffs):
        return 0.0
    try:
        p_lo = scipy_stats.wilcoxon([d + delta for d in diffs], alternative="greater").pvalue
        p_hi = scipy_stats.wilcoxon([delta - d for d in diffs], alternative="greater").pvalue
        return float(max(p_lo, p_hi))
    except ValueError:
        return None


def mannwhitney_p(a: list[float], b: list[float]) -> Optional[float]:
    if scipy_stats is None or len(a) < 3 or len(b) < 3:
        return None
    if all(abs(v) < 1e-12 for v in a + b):
        return 1.0
    try:
        return float(scipy_stats.mannwhitneyu(a, b, alternative="two-sided").pvalue)
    except ValueError:
        return None


def fmt_p(p: Optional[float]) -> str:
    return "—" if p is None else f"{p:.3f}"


def fmt_num(v: float) -> str:
    return f"{v:+.4f}" if abs(v) < 100 else f"{v:+,.0f}"


def collect_pairs(
    rows: dict[tuple[str, str], dict],
    meta: dict[str, dict],
    treatment: str,
    baseline: str,
    metric: str,
) -> dict[str, list[tuple[str, float, float, float]]]:
    """level -> [(sample, treat_val, base_val, diff)]"""
    out: dict[str, list[tuple[str, float, float, float]]] = defaultdict(list)
    for (config, sample), row in rows.items():
        if config != treatment:
            continue
        other = rows.get((baseline, sample))
        if other is None:
            continue
        info = meta.get(sample)
        if not info or info["level"] not in LEVELS:
            continue
        a, b = _num(row.get(metric)), _num(other.get(metric))
        if a is None or b is None:
            continue
        out[info["level"]].append((sample, a, b, a - b))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复杂度分层探索性分析")
    parser.add_argument("--detail", default="outputs/reports/mid432_detail_check.csv")
    parser.add_argument("--dataset", default="outputs/dataset/eval_set_120.csv")
    parser.add_argument("--treatment", default="B8")
    parser.add_argument("--baselines", default="B5,B9,B10")
    parser.add_argument("--delta", type=float, default=0.05)
    parser.add_argument("--out-md", default="outputs/reports/complexity_stratified.md")
    parser.add_argument("--out-csv", default="outputs/reports/complexity_stratified.csv")
    args = parser.parse_args(argv)

    rows = load_detail(Path(args.detail))
    meta = load_levels(Path(args.dataset))
    baselines = [b.strip() for b in args.baselines.split(",") if b.strip()]

    unknown = {s for (_, s) in rows if s not in meta}
    if unknown:
        print(f"[warn] {len(unknown)} 个 detail 样本不在数据集中，已跳过分层：{sorted(unknown)[:3]}")

    lines: list[str] = [
        "# 复杂度分层探索性分析",
        "",
        f"- 数据：`{args.detail}`（completed-only，3 种子均值）",
        f"- 分层依据：`{args.dataset}` 的 `complexity_level`",
        f"- 处理组：{args.treatment}；基线：{', '.join(baselines)}；Δ={args.delta}",
        "- 状态：**探索性**。该假设是在看到中期数据后形成的，不能直接当作确证性结论；",
        "  只有在全量 120 样本中按同一口径预先声明并复核后，才能写进论文主结论。",
        "",
        "## 1. 越高越好指标（SC / BC / MS）",
        "",
        "| 对比 | 层 | 指标 | n | 处理均值 | 基线均值 | 均值差 | 中位差 | +/0/− | 符号一致率 | TOST p | δ |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |",
    ]

    csv_rows: list[dict] = []
    interaction_rows: list[dict] = []

    for baseline in baselines:
        for level in LEVELS:
            for metric in HIGHER_BETTER:
                pairs = collect_pairs(rows, meta, args.treatment, baseline, metric).get(level, [])
                diffs = [d for _, _, _, d in pairs]
                if not diffs:
                    continue
                mean, low, high = mean_ci(diffs)
                pos, zero, neg, consistency = sign_stats(diffs)
                p_tost = tost_p(diffs, args.delta)
                tv = sum(a for _, a, _, _ in pairs) / len(pairs)
                bv = sum(b for _, _, b, _ in pairs) / len(pairs)
                d = {
                    "treatment": args.treatment, "baseline": baseline, "level": level,
                    "metric": metric, "n": len(diffs), "treat_mean": tv, "base_mean": bv,
                    "mean_diff": mean, "ci_low": low, "ci_high": high,
                    "median_diff": statistics.median(diffs),
                    "pos": pos, "zero": zero, "neg": neg, "sign_consistency": consistency,
                    "p_two_sided": fmt_p(wilcoxon_p(diffs, "two-sided")),
                    "p_directional": fmt_p(wilcoxon_p(diffs, "greater")),
                    "p_tost": fmt_p(p_tost), "cliffs_delta": cliffs_delta(diffs),
                    "test": "TOST" if metric in HIGHER_BETTER else "Wilcoxon",
                }
                csv_rows.append(d)
                lines.append(
                    f"| {args.treatment} vs {baseline} | {level} | {metric} | {len(diffs)} "
                    f"| {tv:.4f} | {bv:.4f} | {fmt_num(mean)} | {fmt_num(statistics.median(diffs))} "
                    f"| {pos}/{zero}/{neg} | {consistency:.0%} | {fmt_p(p_tost)} | {cliffs_delta(diffs):+.3f} |"
                )

    lines += [
        "",
        "## 2. 越低越好指标（HR / TC）",
        "",
        "| 对比 | 层 | 指标 | n | 处理均值 | 基线均值 | 均值差 | 中位差 | +/0/− | 符号一致率 | 单侧 p | δ |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |",
    ]
    for baseline in baselines:
        for level in LEVELS:
            for metric in LOWER_BETTER:
                pairs = collect_pairs(rows, meta, args.treatment, baseline, metric).get(level, [])
                diffs = [d for _, _, _, d in pairs]
                if not diffs:
                    continue
                mean, low, high = mean_ci(diffs)
                pos, zero, neg, consistency = sign_stats(diffs)
                p_one = wilcoxon_p(diffs, "less")
                tv = sum(a for _, a, _, _ in pairs) / len(pairs)
                bv = sum(b for _, _, b, _ in pairs) / len(pairs)
                d = {
                    "treatment": args.treatment, "baseline": baseline, "level": level,
                    "metric": metric, "n": len(diffs), "treat_mean": tv, "base_mean": bv,
                    "mean_diff": mean, "ci_low": low, "ci_high": high,
                    "median_diff": statistics.median(diffs),
                    "pos": pos, "zero": zero, "neg": neg, "sign_consistency": consistency,
                    "p_two_sided": fmt_p(wilcoxon_p(diffs, "two-sided")),
                    "p_directional": fmt_p(p_one), "p_tost": "",
                    "cliffs_delta": cliffs_delta(diffs), "test": "Wilcoxon",
                }
                csv_rows.append(d)
                lines.append(
                    f"| {args.treatment} vs {baseline} | {level} | {metric} | {len(diffs)} "
                    f"| {tv:.4f} | {bv:.4f} | {fmt_num(mean)} | {fmt_num(statistics.median(diffs))} "
                    f"| {pos}/{zero}/{neg} | {consistency:.0%} | {fmt_p(p_one)} | {cliffs_delta(diffs):+.3f} |"
                )

    lines += [
        "",
        "## 3. 复杂层 vs 其他层的交互（探索性）",
        "",
        "差值定义为 处理组 − 基线。交互差 = 复杂层均值差 − 非复杂层均值差。",
        "正值表示处理组在复杂层上的相对优势更大。",
        "",
        "| 对比 | 指标 | 复杂层均值差 | 非复杂层均值差 | 交互差 | Mann–Whitney p |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for baseline in baselines:
        for metric in METRICS:
            by_level = collect_pairs(rows, meta, args.treatment, baseline, metric)
            complex_diffs = [d for _, _, _, d in by_level.get("复杂", [])]
            other_diffs = [d for lv in ("简单", "中等") for _, _, _, d in by_level.get(lv, [])]
            if not complex_diffs or not other_diffs:
                continue
            cm = sum(complex_diffs) / len(complex_diffs)
            om = sum(other_diffs) / len(other_diffs)
            p = mannwhitney_p(complex_diffs, other_diffs)
            interaction_rows.append({
                "baseline": baseline, "metric": metric, "n_complex": len(complex_diffs),
                "n_other": len(other_diffs), "complex_mean_diff": cm,
                "other_mean_diff": om, "interaction": cm - om,
                "p_mannwhitney": fmt_p(p),
            })
            lines.append(
                f"| {args.treatment} vs {baseline} | {metric} | {fmt_num(cm)} | {fmt_num(om)} "
                f"| {fmt_num(cm - om)} | {fmt_p(p)} |"
            )

    lines += [
        "",
        "## 4. 复杂层留一法（检验是否被单个样本拉动）",
        "",
        "| 对比 | 指标 | 完整均值差 | 留一最小 | 留一最大 | 是否翻号 |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    for baseline in baselines:
        for metric in METRICS:
            pairs = collect_pairs(rows, meta, args.treatment, baseline, metric).get("复杂", [])
            diffs = [d for _, _, _, d in pairs]
            if len(diffs) < 3:
                continue
            full = sum(diffs) / len(diffs)
            loo = [(sum(diffs) - d) / (len(diffs) - 1) for d in diffs]
            flip = any((full > 0 and v < 0) or (full < 0 and v > 0) for v in loo)
            lines.append(
                f"| {args.treatment} vs {baseline} | {metric} | {fmt_num(full)} "
                f"| {fmt_num(min(loo))} | {fmt_num(max(loo))} | {'是' if flip else '否'} |"
            )

    lines += [
        "",
        "## 5. 判读规则（全量前先写死，避免 p-hacking）",
        "",
        "1. 复杂层 n 至少 20（全量复杂层约 24 个）才做确证性判定；当前 n≤8 只看方向。",
        "2. 若全量仍出现：复杂层均值差为正、符号一致率 ≥70%、双侧 Wilcoxon p<0.05、",
        "   且交互差方向一致，则可作为「方法在复杂方法上更有效」的预注册假设。",
        "3. 若交互不显著，即使复杂层单独显著，也只写「复杂层观察到正向趋势」，不写方法优势。",
        "4. HR 的降低不依赖分层，仍作为主结论候选；SC/MS/TC 的分层结论不能替代整体结论。",
        "",
    ]

    report = "\n".join(lines)
    md_path = Path(args.out_md)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(report + "\n", encoding="utf-8")

    csv_path = Path(args.out_csv)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "treatment", "baseline", "level", "metric", "n", "treat_mean", "base_mean",
        "mean_diff", "ci_low", "ci_high", "median_diff", "pos", "zero", "neg",
        "sign_consistency", "p_two_sided", "p_directional", "p_tost", "cliffs_delta", "test",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(csv_rows)

    print(report)
    print(f"\n[写出] {md_path}")
    print(f"[写出] {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
