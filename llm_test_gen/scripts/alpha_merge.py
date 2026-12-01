"""合并 α 扫描的 6 个分片 CSV，输出全量汇总与复现验证。"""
from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

REPORT_DIR = PROJECT_ROOT / "outputs" / "reports"


def main() -> int:
    shards = sorted(set(REPORT_DIR.glob("alpha_shard_*.csv")) | set(REPORT_DIR.glob("alpha_s[0-9].csv")))
    if not shards:
        print("未找到分片 CSV")
        return 1
    rows: list[dict] = []
    for sh in shards:
        with sh.open(encoding="utf-8-sig") as f:
            rows.extend(list(csv.DictReader(f)))
    print(f"合并 {len(shards)} 个分片，共 {len(rows)} 行")

    # 复现验证（alpha=0.4）
    v04 = [r for r in rows if abs(float(r["alpha"]) - 0.4) < 1e-9]
    if v04:
        dms = [float(r["MS"]) - float(r["official_ms"]) for r in v04]
        dsc = [float(r["SC"]) - float(r["official_sc"]) for r in v04]
        exact_ms = sum(1 for d in dms if abs(d) < 0.01)
        exact_sc = sum(1 for d in dsc if abs(d) < 0.01)
        print("\n=== 复现验证 alpha=0.4 ===")
        print(f"  样本={len(v04)}  MS一致(±0.01)={exact_ms}/{len(v04)} ({exact_ms/len(v04)*100:.0f}%)  "
              f"SC一致(±0.01)={exact_sc}/{len(v04)} ({exact_sc/len(v04)*100:.0f}%)")
        print(f"  MS平均差={sum(dms)/len(dms):+.4f}  SC平均差={sum(dsc)/len(dsc):+.4f}")

    # 各 alpha 均值
    by_alpha: dict[float, list[dict]] = defaultdict(list)
    for r in rows:
        by_alpha[float(r["alpha"])].append(r)
    print("\n=== 各 alpha 均值 ===")
    print(f"{'alpha':>6} {'N':>4} {'SC':>7} {'MS':>7} {'用例数':>7} {'候选数':>7}")
    summary = []
    for alpha in sorted(by_alpha):
        g = by_alpha[alpha]
        n = len(g)
        sc = sum(float(r["SC"]) for r in g) / n
        ms = sum(float(r["MS"]) for r in g) / n
        st = sum(int(r["selected_tests"]) for r in g) / n
        ct = sum(int(r["candidate_tests"]) for r in g) / n
        print(f"{alpha:>6.1f} {n:>4} {sc:>7.4f} {ms:>7.4f} {st:>7.2f} {ct:>7.2f}")
        summary.append({"alpha": alpha, "N": n, "SC": round(sc, 4), "MS": round(ms, 4),
                        "selected_tests": round(st, 2), "candidate_tests": round(ct, 2)})

    # 写全量明细与汇总
    out = REPORT_DIR / "alpha_sensitivity_full.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    summ = REPORT_DIR / "alpha_summary.csv"
    with summ.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0].keys()))
        w.writeheader()
        w.writerows(summary)
    print(f"\n已写: {out.name} ({len(rows)}行), {summ.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
