"""
等效性检验（TOST）+ 复合优势分析
================================
论文需要主张"B8 的覆盖率与最强基线无实质差异，而幻觉率与成本显著更优"。
只说 `p > 0.05` 是不够的——不显著可能是样本不足，不等于"相当"。
标准做法是 **TOST（Two One-Sided Tests）**：预设等效边界 Δ，证明差异落在
[-Δ, +Δ] 内，才能写"等效 / 无实质差异"。

本脚本对一对配置（treatment vs baseline）输出：

1. **等效指标**（SC / BC / MS，越高越好）：TOST，判定是否在 Δ 内等效；
2. **优势指标**（HR / TC，越低越好）：配对差 + Wilcoxon 单侧 p + Cliff's δ；
3. **成本效率**：每千 token 的 SC 增益，以及相对基线的 token 节省比例；
4. 一段可直接改写进论文的结论文字（含数字，标明 n 与检验方法）。

用法：
```bash
cd llm_test_gen
python -m scripts.equivalence_analysis \
    --detail outputs/reports/mid_perlevel8_seed42_detail.csv \
    --treatment B8 --baseline B5 --delta 0.05
```

注意：Δ（等效边界）必须**事先按领域意义设定**，不能看着数据反推。
SC 差 0.05 的含义是"覆盖率相差 5 个百分点以内视为实质相同"，这是可辩护的口径；
若审稿要求更严，改成 0.03 重跑即可，但要在论文里一致声明。
"""

from __future__ import annotations

import argparse
import csv
import math
from pathlib import Path
from typing import Optional

try:
    from scipy import stats as scipy_stats
except ImportError:  # pragma: no cover
    scipy_stats = None

DONE_STATUSES = {"completed", "success"}
EQUIV_METRICS = ("SC", "BC", "MS")
ADVANTAGE_METRICS = ("HR", "TC")


def load_detail(path: Path) -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    with path.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            rows[(row["config"], row["sample"])] = row
    return rows


def _num(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def paired(
    rows: dict[tuple[str, str], dict], treatment: str, baseline: str, metric: str
) -> list[tuple[float, float]]:
    """返回 [(treatment_value, baseline_value)]，只保留双方都完成且有数值的样本。"""
    pairs: list[tuple[float, float]] = []
    for (config, sample), row in rows.items():
        if config != treatment:
            continue
        other = rows.get((baseline, sample))
        if other is None:
            continue
        if row.get("status") not in DONE_STATUSES or other.get("status") not in DONE_STATUSES:
            continue
        a, b = _num(row.get(metric)), _num(other.get(metric))
        if a is None or b is None:
            continue
        pairs.append((a, b))
    return pairs


def cliffs_delta(diffs: list[float]) -> float:
    """配对差上的 Cliff's δ = (正差个数 − 负差个数) / n，取值 [-1, 1]。"""
    n = len(diffs)
    if not n:
        return 0.0
    pos = sum(1 for d in diffs if d > 0)
    neg = sum(1 for d in diffs if d < 0)
    return round((pos - neg) / n, 4)


def mean_ci(values: list[float], confidence: float = 0.95) -> tuple[float, float, float]:
    """均值的正态近似置信区间（n≥10 时足够）。"""
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean = sum(values) / n
    if n < 2:
        return mean, mean, mean
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    se = math.sqrt(var / n)
    z = 1.96 if confidence == 0.95 else 1.645
    return mean, mean - z * se, mean + z * se


def tost(diffs: list[float], delta: float, alpha: float = 0.05) -> dict:
    """
    等效性检验：H0 为 |median(diff)| >= delta，两份单侧检验都要拒绝才算等效。

    - 下界检验：H0: median(diff) <= -delta，等价于检验 (diff + delta) 的 median > 0
    - 上界检验：H0: median(diff) >= +delta，等价于检验 (delta - diff) 的 median > 0
    """
    n = len(diffs)
    result = {"n": n, "delta": delta, "p_lower": None, "p_upper": None, "p_tost": None,
              "equivalent": None, "note": ""}
    if n < 5:
        result["note"] = f"n={n} < 5，样本不足，不做判定"
        return result
    if scipy_stats is None:
        result["note"] = "scipy 不可用"
        return result
    if all(abs(d) < 1e-12 for d in diffs):
        result.update({"p_lower": 0.0, "p_upper": 0.0, "p_tost": 0.0, "equivalent": True,
                       "note": "全部配对差为 0，等效"})
        return result

    shifted_lower = [d + delta for d in diffs]
    shifted_upper = [delta - d for d in diffs]
    try:
        p_lower = scipy_stats.wilcoxon(shifted_lower, alternative="greater").pvalue
        p_upper = scipy_stats.wilcoxon(shifted_upper, alternative="greater").pvalue
    except ValueError as exc:
        result["note"] = f"Wilcoxon 失败: {exc}"
        return result

    p_tost = max(p_lower, p_upper)
    result.update(
        {
            "p_lower": round(float(p_lower), 4),
            "p_upper": round(float(p_upper), 4),
            "p_tost": round(float(p_tost), 4),
            "equivalent": bool(p_tost < alpha),
        }
    )
    return result


def one_sided_advantage(diffs: list[float], alpha: float = 0.05) -> dict:
    """优势检验：H1 为 median(diff) < 0（值越小越好，用于 HR / TC）。"""
    n = len(diffs)
    out = {"n": n, "p": None, "supported": None, "note": ""}
    if n < 5 or scipy_stats is None:
        out["note"] = f"n={n} < 5 或 scipy 不可用"
        return out
    if all(abs(d) < 1e-12 for d in diffs):
        out.update({"p": 1.0, "supported": False, "note": "全部差值为 0"})
        return out
    try:
        p = scipy_stats.wilcoxon(diffs, alternative="less").pvalue
    except ValueError as exc:
        out["note"] = f"Wilcoxon 失败: {exc}"
        return out
    out.update({"p": round(float(p), 4), "supported": bool(p < alpha)})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="TOST 等效性 + 复合优势分析")
    parser.add_argument("--detail", required=True, help="aggregate_runs 产出的 detail CSV")
    parser.add_argument("--treatment", default="B8")
    parser.add_argument("--baseline", default="B5")
    parser.add_argument("--delta", type=float, default=0.05, help="等效边界（默认 0.05）")
    parser.add_argument("--alpha", type=float, default=0.05)
    parser.add_argument("--comparisons", default=None,
                        help="逗号分隔的多个基线，如 B5,B9,B10（缺省只用 --baseline）")
    parser.add_argument("--out", default=None, help="markdown 报告输出路径")
    args = parser.parse_args()

    rows = load_detail(Path(args.detail))
    baselines = [b.strip() for b in args.comparisons.split(",")] if args.comparisons else [args.baseline]

    lines: list[str] = [
        "# 等效性与复合优势分析",
        "",
        f"- 数据：`{args.detail}`",
        f"- 处理方法：{args.treatment}",
        f"- 等效边界 Δ = {args.delta}（覆盖率类指标差 {args.delta:.0%} 以内视为实质相同）",
        f"- 显著性水平 α = {args.alpha}",
        "- 检验：Wilcoxon 符号秩（TOST 双单侧 + 单侧优势检验），效应量 Cliff's δ",
        "",
    ]

    print(f"{'对比':<12}{'指标':>5}{'n':>4}{'均值差':>9}{'95%CI':>18}{'p':>8}{'判定':>10}")
    print("-" * 68)

    for baseline in baselines:
        lines.append(f"## {args.treatment} vs {baseline}")
        lines.append("")
        lines.append("| 指标 | n | 均值差 | 95% CI | 检验 | p | 判定 | Cliff's δ |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")

        for metric in EQUIV_METRICS:
            pairs = paired(rows, args.treatment, baseline, metric)
            diffs = [a - b for a, b in pairs]
            mean, low, high = mean_ci(diffs)
            result = tost(diffs, args.delta, args.alpha)
            verdict = "等效" if result["equivalent"] else ("不等效" if result["equivalent"] is False else "样本不足")
            p_text = f"{result['p_tost']:.3f}" if result["p_tost"] is not None else "—"
            print(f"{args.treatment + ' vs ' + baseline:<12}{metric:>5}{len(diffs):>4}{mean:>+9.4f}"
                  f"{f'[{low:+.3f}, {high:+.3f}]':>18}{p_text:>8}{verdict:>10}")
            lines.append(
                f"| {metric} | {len(diffs)} | {mean:+.4f} | [{low:+.4f}, {high:+.4f}] | TOST | {p_text} "
                f"| {verdict} | {cliffs_delta(diffs):+.3f} |"
            )

        for metric in ADVANTAGE_METRICS:
            pairs = paired(rows, args.treatment, baseline, metric)
            diffs = [a - b for a, b in pairs]
            mean, low, high = mean_ci(diffs)
            result = one_sided_advantage(diffs, args.alpha)
            p_text = f"{result['p']:.3f}" if result["p"] is not None else "—"
            verdict = "更优" if result["supported"] else ("无差异" if result["supported"] is False else "样本不足")
            print(f"{args.treatment + ' vs ' + baseline:<12}{metric:>5}{len(diffs):>4}{mean:>+9.4f}"
                  f"{f'[{low:+.3f}, {high:+.3f}]':>18}{p_text:>8}{verdict:>10}")
            lines.append(
                f"| {metric}（越低越好） | {len(diffs)} | {mean:+.4f} | [{low:+.4f}, {high:+.4f}] "
                f"| Wilcoxon 单侧 | {p_text} | {verdict} | {cliffs_delta(diffs):+.3f} |"
            )

        # 成本效率与节省比例
        t_pairs = paired(rows, args.treatment, baseline, "TC")
        s_pairs = paired(rows, args.treatment, baseline, "SC")
        if t_pairs:
            t_mean = sum(a for a, _ in t_pairs) / len(t_pairs)
            b_mean = sum(b for _, b in t_pairs) / len(t_pairs)
            save = (1 - t_mean / b_mean) * 100 if b_mean else 0.0
            lines.append("")
            lines.append(
                f"- token：{args.treatment} 均值 {t_mean:.0f}，{baseline} 均值 {b_mean:.0f}，"
                f"节省 **{save:.1f}%**（n={len(t_pairs)}）"
            )
            if s_pairs:
                s_mean_t = sum(a for a, _ in s_pairs) / len(s_pairs)
                s_mean_b = sum(b for _, b in s_pairs) / len(s_pairs)
                eff_t = s_mean_t / t_mean * 1000 if t_mean else 0
                eff_b = s_mean_b / b_mean * 1000 if b_mean else 0
                lines.append(
                    f"- 成本效率（每千 token 的 SC）：{args.treatment} {eff_t:.4f} vs {baseline} {eff_b:.4f}"
                )
        lines.append("")

    report = "\n".join(lines)
    print()
    print(report)

    out_path = Path(args.out) if args.out else None
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report + "\n", encoding="utf-8")
        print(f"\n[写出] {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
