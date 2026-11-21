"""
跨种子汇总（论文表口径）
=========================
把 `aggregate_runs` 的按种子汇总再跨种子平均，输出 mean ± std，
用于论文主表：同一配置在 4 个种子上的稳定性。

指标口径与 aggregate_runs 保持一致：
- SC/BC/MS/HR/TC 只统计成功完成任务（completed / success）；
- ER 统计全部任务，失败任务记 0（否则恒为 1.000，无区分度）。

用法：
    python -m scripts.aggregate_seeds --seeds 42 123 2024 7
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.aggregate_runs import _load_states, _summarize  # noqa: E402

METRIC_KEYS = ("SC", "BC", "ER", "MS", "HR", "TC")


def main() -> int:
    parser = argparse.ArgumentParser(description="跨种子汇总（mean±std）")
    parser.add_argument("--runs", default="outputs/runs")
    parser.add_argument("--out-dir", default="outputs/reports")
    parser.add_argument("--date", default=None)
    parser.add_argument("--model", default="minimax-m3.1-flash")
    parser.add_argument("--seeds", nargs="+", default=["42", "123", "2024", "7"])
    parser.add_argument("--prefix", default="paper_mean_seeds")
    args = parser.parse_args()

    runs_root = Path(args.runs)
    date = args.date
    if not date:
        dates = sorted({p.parent.name.split("_")[0] for p in runs_root.glob("*_*/states")})
        date = dates[-1]

    per_seed: dict[str, dict[str, dict]] = {}
    for seed in args.seeds:
        rows = _load_states(runs_root, date, args.model or None, seed)
        if not rows:
            print(f"[跳过] seed={seed} 无数据")
            continue
        per_seed[seed] = {line["config"]: line for line in _summarize(rows)}
        print(f"seed={seed}: {len(rows)} 个任务, {len(per_seed[seed])} 个配置")

    if not per_seed:
        raise SystemExit("没有任何种子数据")

    configs = sorted(per_seed[next(iter(per_seed))], key=lambda c: (len(c), c))
    out_rows = []
    print("\n配置    种子数  成功/总(均值)  " + "  ".join(f"{k}(mean±std)".ljust(18) for k in METRIC_KEYS))
    print("-" * 130)
    for config in configs:
        lines = [per_seed[s][config] for s in per_seed if config in per_seed[s]]
        if not lines:
            continue

        def mean_std(key: str) -> tuple[float, float]:
            vals = [ln[key] for ln in lines if isinstance(ln[key], (int, float))]
            if not vals:
                return 0.0, 0.0
            m = statistics.mean(vals)
            sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
            return round(m, 4), round(sd, 4)

        succ_vals = [tuple(int(x) for x in ln["success"].split("/")) for ln in lines]
        succ_str = f"{statistics.mean(s for s, _ in succ_vals):.1f}/{succ_vals[0][1]}"

        out = {"config": config, "n_seeds": len(lines), "success_mean": succ_str}
        cells = []
        for key in METRIC_KEYS:
            m, sd = mean_std(key)
            out[key] = m
            out[f"{key}_std"] = sd
            cells.append(f"{m:.4f}±{sd:.4f}".ljust(18))
        out_rows.append(out)
        print(f"{config:<7}{len(lines):<8}{succ_str:<15}" + "".join(cells))

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{args.prefix}_summary.csv"
    fieldnames = ["config", "n_seeds", "success_mean"]
    for key in METRIC_KEYS:
        fieldnames += [key, f"{key}_std"]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(out_rows)
    print(f"\n已写入: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
