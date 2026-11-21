"""
两批结果的配对对比（修复前后 / 不同种子）
=========================================
以 (config, sample) 为配对键，比较两个 detail CSV（`aggregate_runs.py` 的产物）的
SC / ER / MS / TC 差异，用于验证代码修复的实际影响：

- 每配置的配对样本数、上升/持平/下降计数、均值差；
- `--only-changed` 只打印有变化的样本，方便逐个看修复命中了谁。

用法：
```bash
cd llm_test_gen
# 旧批（12:42，bug #23/#24 修复前） vs 新批（终版代码）
python -m scripts.compare_batches \
    --old outputs/reports/mid_perlevel8_seed42_detail.csv \
    --new outputs/reports/pl8_s42_v3_detail.csv \
    --only-changed
```
"""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path

KEYS = ("config", "sample")
METRICS = ("SC", "ER", "MS", "TC")


def load(path: Path) -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    with path.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            key = (row["config"], row["sample"])
            rows[key] = row
    return rows


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="两批 detail CSV 的配对对比")
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--configs", default=None, help="逗号分隔配置过滤")
    parser.add_argument("--metrics", default="SC,ER,MS,TC")
    parser.add_argument("--only-changed", action="store_true", help="只打印有变化的样本")
    parser.add_argument("--threshold", type=float, default=1e-6, help="视为变化的最小差值")
    parser.add_argument("--out", default=None, help="样本级差异 CSV 输出路径")
    args = parser.parse_args()

    old = load(Path(args.old))
    new = load(Path(args.new))
    configs = {c.strip() for c in args.configs.split(",")} if args.configs else None
    metrics = [m.strip() for m in args.metrics.split(",")]

    common = sorted(set(old) & set(new), key=lambda k: (len(k[0]), k[0], k[1]))
    if not common:
        print("[空] 两批没有共同的 (config, sample)")
        return 1

    per_config: dict[str, list[tuple]] = defaultdict(list)
    diffs: list[dict] = []
    for key in common:
        config = key[0]
        if configs and config not in configs:
            continue
        o, n = old[key], new[key]
        record = {"config": config, "sample": key[1], "old_status": o.get("status"), "new_status": n.get("status")}
        changed = False
        for metric in metrics:
            ov, nv = _num(o.get(metric)), _num(n.get(metric))
            if ov is None or nv is None:
                record[f"{metric}_old"], record[f"{metric}_new"], record[f"{metric}_delta"] = ov, nv, ""
                continue
            delta = nv - ov
            record[f"{metric}_old"], record[f"{metric}_new"] = ov, nv
            record[f"{metric}_delta"] = round(delta, 4)
            if abs(delta) > args.threshold:
                changed = True
        record["changed"] = "yes" if changed else ""
        per_config[config].append(record)
        diffs.append(record)

    print(f"配对样本 {len(diffs)} 个，配置 {', '.join(sorted(per_config, key=lambda c: (len(c), c)))}")
    print()
    head = f"{'cfg':<5}{'n':>4}" + "".join(f"{m + '_old':>10}{m + '_new':>10}{m + '_d':>9}" for m in metrics) + f"{'up':>4}{'down':>5}"
    print(head)
    print("-" * len(head))
    for config in sorted(per_config, key=lambda c: (len(c), c)):
        group = per_config[config]
        cells = ""
        for metric in metrics:
            pairs = [(r[f"{metric}_old"], r[f"{metric}_new"]) for r in group
                     if isinstance(r.get(f"{metric}_delta"), float)]
            if pairs:
                old_avg = sum(p[0] for p in pairs) / len(pairs)
                new_avg = sum(p[1] for p in pairs) / len(pairs)
                cells += f"{old_avg:>10.4f}{new_avg:>10.4f}{new_avg - old_avg:>+9.4f}"
            else:
                cells += f"{'-':>10}{'-':>10}{'-':>9}"
        up = sum(1 for r in group if isinstance(r.get("SC_delta"), float) and r["SC_delta"] > args.threshold)
        down = sum(1 for r in group if isinstance(r.get("SC_delta"), float) and r["SC_delta"] < -args.threshold)
        print(f"{config:<5}{len(group):>4}{cells}{up:>4}{down:>5}")

    if args.only_changed:
        print("\n== 有变化的样本 ==")
        for record in diffs:
            if not record["changed"]:
                continue
            parts = []
            for metric in metrics:
                delta = record.get(f"{metric}_delta")
                if isinstance(delta, float) and abs(delta) > args.threshold:
                    parts.append(f"{metric} {record[f'{metric}_old']:.3f}→{record[f'{metric}_new']:.3f}")
            status = ""
            if record["old_status"] != record["new_status"]:
                status = f"[{record['old_status']}→{record['new_status']}] "
            print(f"{record['config']:<5}{status}{record['sample']}: {', '.join(parts)}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(diffs[0].keys()))
            writer.writeheader()
            writer.writerows(diffs)
        print(f"\n[写出] {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
