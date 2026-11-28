#!/usr/bin/env python
"""
冒烟验收自检（qwen-plus 主表放量前）
=====================================
零依赖，只读冒烟跑出来的 CSV，自动判断三件事：
  1. 输出解析正常：completed 行数 > 0，且没有全 failed
  2. token 记账合理：TC 非 0、量级正常
  3. HR 方向对：B8 的 HR 不劣于 minimax 同层基线太多

用法：
  python scripts/smoke_check_qwenplus.py outputs/reports/smoke_qwenplus_b8.csv
"""
import csv
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python scripts/smoke_check_qwenplus.py <冒烟CSV路径>")
        return 2

    path = Path(sys.argv[1])
    if not path.exists():
        print(f"[FAIL] 文件不存在: {path}")
        return 2

    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        print(f"[FAIL] CSV 为空: {path}")
        return 1

    print(f"冒烟文件: {path}")
    print(f"总行数: {len(rows)}")

    # ---- 1. 状态检查 ----
    status = {}
    for r in rows:
        s = (r.get("status") or "").strip()
        status[s] = status.get(s, 0) + 1
    print(f"\n[1] 状态分布: {status}")
    completed = status.get("completed", 0)
    failed = status.get("failed", 0)

    ok = True
    if completed == 0:
        print("    [FAIL] 没有任何 completed 行 —— 输出解析或调用有问题")
        ok = False
    elif failed > completed:
        print(f"    [FAIL] failed({failed}) 多于 completed({completed}) —— 先查失败原因")
        ok = False
    else:
        print(f"    [PASS] {completed} 行 completed")

    # ---- 2. token 记账 ----
    tcs = []
    for r in rows:
        if (r.get("status") or "").strip() != "completed":
            continue
        try:
            tcs.append(int(float(r.get("TC") or 0)))
        except ValueError:
            tcs.append(0)
    if tcs:
        avg = sum(tcs) / len(tcs)
        print(f"\n[2] TC: 均值={avg:.0f}  范围={min(tcs)}~{max(tcs)}  n={len(tcs)}")
        if avg == 0:
            print("    [FAIL] TC 全为 0 —— token 记账没生效")
            ok = False
        elif avg > 100000:
            print("    [WARN] TC 均值超过 10 万，检查是否 thinking 没关干净")
        else:
            print("    [PASS] token 记账正常")
    else:
        print("\n[2] [FAIL] 没有 completed 行可算 TC")
        ok = False

    # ---- 3. HR 方向 ----
    hrs = []
    for r in rows:
        if (r.get("status") or "").strip() != "completed":
            continue
        try:
            hrs.append(float(r.get("HR") or 0))
        except ValueError:
            pass
    if hrs:
        avg_hr = sum(hrs) / len(hrs)
        print(f"\n[3] HR: 均值={avg_hr:.3f}  范围={min(hrs):.3f}~{max(hrs):.3f}  n={len(hrs)}")
        # minimax 参考：B8 简单层 0.129 / 复杂层 0.114
        if avg_hr > 0.30:
            print(f"    [FAIL] HR {avg_hr:.3f} > 0.30 —— 非思考模式下幻觉过滤可能异常，停下来查")
            ok = False
        else:
            print("    [PASS] HR 方向正常（未出现幻觉率飙升）")
    else:
        print("\n[3] [WARN] 无 HR 数据（B8 应有），请确认配置")

    # ---- 4. 模型名核对 ----
    models = set((r.get("model") or "").strip() for r in rows)
    print(f"\n[4] CSV 中的 model 列: {models}")
    if models == {"qwen-plus"}:
        print("    [PASS] 模型名正确")
    else:
        print(f"    [WARN] 期望 qwen-plus，实际 {models} —— 检查 .env 是否生效")

    print("\n" + "=" * 50)
    if ok:
        print("结论: 冒烟通过，可以放量跑全量")
    else:
        print("结论: 冒烟未通过，先修问题再放量")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
