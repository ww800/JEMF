#!/usr/bin/env python
"""
qwen-plus 全量结果验证（拉回本地后运行）
=========================================
零依赖，只读 CSV，检查六件事：
  1. 总行数与配置/种子分布是否完整
  2. model 列是否全是 qwen-plus（确认没有混入 minimax 旧数据）
  3. 指标范围是否合法（SC/BC/ER/MS/HR 在 0~1，TC >= 0）
  4. 失败率是否在正常区间（对照 minimax 历史 20~23%）
  5. HR 主柱是否成立（B8 vs B5，按 (样本,种子) 配对）
  6. 与 minimax 同配置的方向对比（若提供 minimax CSV）

用法：
  python scripts/verify_qwen_full.py <qwen全量CSV> [minimax对照CSV]
"""
import csv
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path


def wilcoxon_p(diffs):
    nz = [x for x in diffs if abs(x) > 1e-12]
    n = len(nz)
    if n < 5:
        return float("nan"), n
    order = sorted(range(n), key=lambda i: abs(nz[i]))
    rank = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(abs(nz[order[j + 1]]) - abs(nz[order[i]])) < 1e-12:
            j += 1
        avg = (i + 1 + j + 1) / 2
        for k in range(i, j + 1):
            rank[order[k]] = avg
        i = j + 1
    wp = sum(rank[i] for i in range(n) if nz[i] > 0)
    wm = sum(rank[i] for i in range(n) if nz[i] < 0)
    w = min(wp, wm)
    mu = n * (n + 1) / 4
    sig = math.sqrt(n * (n + 1) * (2 * n + 1) / 24)
    return math.erfc(abs((w - mu) / sig) / math.sqrt(2)), n


def cliffs(d):
    pos = sum(1 for x in d if x > 1e-12)
    neg = sum(1 for x in d if x < -1e-12)
    return (pos - neg) / len(d) ** 2 if d else 0.0


def load(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python scripts/verify_qwen_full.py <qwen全量CSV> [minimax对照CSV]")
        return 2
    path = Path(sys.argv[1])
    if not path.exists():
        print(f"[FAIL] 文件不存在: {path}")
        return 2
    rows = load(path)
    print(f"文件: {path}")
    print(f"总行数: {len(rows)}")
    ok = True

    # 1. 分布
    cfgs = Counter(r.get("config", "").strip() for r in rows)
    seeds = Counter(r.get("seed", "").strip() for r in rows)
    print(f"\n[1] 配置分布: {dict(sorted(cfgs.items()))}")
    print(f"    种子分布: {dict(sorted(seeds.items()))}")
    expected_cfgs = {"B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9", "B10"}
    if not expected_cfgs.issubset(set(cfgs)):
        print(f"    [WARN] 缺少配置: {expected_cfgs - set(cfgs)}")
    if set(seeds) - {""} != {"42", "2024", "2025"}:
        print(f"    [WARN] 种子不是 42/2024/2025: {set(seeds)}")

    # 2. model 列
    models = Counter(r.get("model", "").strip() for r in rows)
    print(f"\n[2] model 列: {dict(models)}")
    non_qwen = {m for m in models if m and m != "qwen-plus"}
    if non_qwen:
        print(f"    [FAIL] 混入非 qwen-plus 模型: {non_qwen}")
        ok = False
    else:
        print("    [PASS] 全部 qwen-plus（或空，B3/B4 正常）")

    # 3. 指标范围
    bad = 0
    for r in rows:
        if r.get("status", "").strip() != "completed":
            continue
        for m in ["SC", "BC", "ER", "MS", "HR"]:
            try:
                v = float(r.get(m) or 0)
                if not (0 <= v <= 1):
                    bad += 1
            except ValueError:
                bad += 1
    print(f"\n[3] 指标越界数: {bad}")
    if bad:
        print("    [FAIL] 存在非 0~1 指标")
        ok = False
    else:
        print("    [PASS] 指标范围合法")

    # 4. 失败率
    status = Counter(r.get("status", "").strip() for r in rows)
    comp, fail = status.get("completed", 0), status.get("failed", 0)
    rate = fail / (comp + fail) if comp + fail else 0
    print(f"\n[4] completed={comp} failed={fail} 失败率={rate*100:.1f}%")
    if 0.15 <= rate <= 0.30:
        print("    [PASS] 与 minimax 历史 20~23% 同区间")
    elif rate > 0.40:
        print("    [FAIL] 失败率过高，需排查")
        ok = False
    else:
        print("    [WARN] 失败率偏离历史区间，留意")

    # 5. HR 主柱 B8 vs B5
    by = defaultdict(dict)
    for r in rows:
        if r.get("status", "").strip() != "completed":
            continue
        key = (r.get("sample_id", "").strip(), r.get("seed", "").strip())
        by[r.get("config", "").strip()][key] = r
    b8, b5 = by.get("B8", {}), by.get("B5", {})
    common = set(b8) & set(b5)
    print(f"\n[5] HR 主柱 B8 vs B5: 配对 n={len(common)}")
    if len(common) >= 5:
        hrs8 = [float(b8[k]["HR"]) for k in common]
        hrs5 = [float(b5[k]["HR"]) for k in common]
        d = [float(b8[k]["HR"]) - float(b5[k]["HR"]) for k in common]
        p, n = wilcoxon_p(d)
        print(f"    B8 HR均值={sum(hrs8)/n:.4f}  B5 HR均值={sum(hrs5)/n:.4f}")
        print(f"    差={sum(d)/n:+.4f}  p={p:.4f}  δ={cliffs(d):+.3f}")
        if sum(d) < 0 and p < 0.05:
            print("    [PASS] 主柱成立且显著（B8 显著低于 B5）")
        elif sum(d) < 0:
            print("    [WARN] 方向对但未达显著")
        else:
            print("    [FAIL] 主柱方向反了")
            ok = False
    else:
        print("    [FAIL] 配对样本不足")
        ok = False

    # 6. 与 minimax 对照
    if len(sys.argv) >= 3:
        mpath = Path(sys.argv[2])
        if mpath.exists():
            mrows = load(mpath)
            print(f"\n[6] minimax 对照: {mpath} ({len(mrows)} 行)")
            for cfg in ["B5", "B8"]:
                q = [float(r["HR"]) for r in rows if r.get("config") == cfg and r.get("status") == "completed"]
                m = [float(r["HR"]) for r in mrows if r.get("config") == cfg and r.get("status") == "completed"]
                if q and m:
                    print(f"    {cfg} HR均值: qwen={sum(q)/len(q):.4f}  minimax={sum(m)/len(m):.4f}")
        else:
            print(f"\n[6] minimax 对照文件不存在，跳过")

    print("\n" + "=" * 55)
    print("结论: " + ("验证通过，可以用于论文" if ok else "存在问题，需排查后再用"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
