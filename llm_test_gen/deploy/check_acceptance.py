#!/usr/bin/env python3
"""
验收检查：判断当前 run 是否达到"可上服务器跑批量"的标准。

用法：
    python deploy/check_acceptance.py                      # 检查所有 2026-* 的 run
    python deploy/check_acceptance.py --prefix 2026-11-17  # 只检查指定日期
    python deploy/check_acceptance.py --min-success 0.6    # 自定义每配置最低成功率

通过标准（全部满足才 PASS）：
  1. 每个 LLM 配置（B1/B2/B5-B10）成功率 ≥ min-success（默认 0.66，即 3 样本至少 2 个完成）
  2. 五项链路指标（SC/BC/ER/MS/HR）在完成样本上均非空
  3. 不存在"链路级"失败：fail_reason 含 internal/exception/traceback 等内部异常关键词
     （collection_error / assertion / pynguin_timeout 属于模型或工具能力边界，不算链路故障）

基线配置（B3 Pynguin / B4 人工测试）默认按"需前置条件"单列，不计入 PASS/FAIL：
  - B3 需要 Python 3.10 环境（pynguin==0.48.0），3.12+ 会因 pickle/fork 不兼容失败
  - B4 需要 data/manual_tests/ 下存在对应样本的人工测试文件（extract_manual_tests.py 生成）
  加 --strict 可把基线一起纳入判定。
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
METRICS = ("statement_coverage", "branch_coverage", "executable_rate", "mutation_score", "hallucination_rate")
PIPELINE_ERROR_HINTS = ("internal", "traceback", "unhandled", "proxy_error", "none_type", "attributeerror")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="2026-")
    ap.add_argument("--min-success", type=float, default=0.66)
    ap.add_argument(
        "--strict",
        action="store_true",
        help="把基线配置 B3/B4 也纳入判定（默认单列，不计入 PASS/FAIL）",
    )
    args = ap.parse_args()
    BASELINES = {"B3", "B4"}

    run_dirs = sorted(p for p in (ROOT / "outputs/runs").glob(f"{args.prefix}*") if p.is_dir())
    if not run_dirs:
        print("没有找到 run 目录，先跑一轮实验")
        return 1

    # 只取每个配置下"最新"的一组 run（换模型会生成新目录）
    latest: dict[str, Path] = {}
    for d in run_dirs:
        parts = d.name.split("_")
        if len(parts) < 3:
            continue
        cfg = parts[1]
        latest[cfg] = d  # 按名称排序，后面的覆盖前面的

    rows = []
    pipeline_errors = []
    for cfg, d in sorted(latest.items(), key=lambda kv: int(kv[0][1:]) if kv[0][1:].isdigit() else 99):
        for sf in sorted((d / "states").glob("*.json")):
            s = json.loads(sf.read_text(encoding="utf-8"))
            m = s.get("best_metrics") or {}
            missing = [k for k in METRICS if m.get(k) is None]
            rows.append(
                {
                    "config": s.get("config_name") or cfg,
                    "sample": s.get("sample_id"),
                    "status": s.get("status"),
                    "rounds": s.get("rounds"),
                    "missing": missing,
                    "run": d.name,
                }
            )

    by_cfg = defaultdict(list)
    for r in rows:
        by_cfg[r["config"]].append(r)

    print("=" * 72)
    print(f"{'配置':<6}{'成功/总':<10}{'状态':<28}{'指标完整':<10}")
    print("-" * 72)
    fails = []
    for cfg, rs in sorted(by_cfg.items(), key=lambda kv: int(kv[0][1:]) if kv[0][1:].isdigit() else 99):
        ok = [r for r in rs if r["status"] == "completed"]
        rate = len(ok) / len(rs) if rs else 0.0
        statuses = defaultdict(int)
        for r in rs:
            statuses[r["status"]] += 1
        incomplete = [r for r in ok if r["missing"]]
        note = ",".join(f"{k}×{v}" for k, v in statuses.items())
        print(f"{cfg:<6}{len(ok)}/{len(rs):<8}{note:<28}{'是' if not incomplete else '否'}")
        is_baseline = cfg in BASELINES and not args.strict
        if rate < args.min_success and not is_baseline:
            fails.append(f"{cfg} 成功率 {rate:.0%} < {args.min_success:.0%}")
        if incomplete and not is_baseline:
            fails.append(f"{cfg} 有 {len(incomplete)} 个完成样本指标缺失")
        if is_baseline and rate < args.min_success:
            print(
                f"        └ 基线配置，需前置条件（{'Python 3.10 环境' if cfg == 'B3' else '人工测试文件'}），"
                "不计入判定"
            )
        for r in rs:
            reason = str(r.get("status") or "")
            if any(h in reason.lower() for h in PIPELINE_ERROR_HINTS):
                pipeline_errors.append(r)

    print("-" * 72)
    print(f"共 {len(rows)} 个任务级状态，失败/跳过明细见下：")
    for r in rows:
        if r["status"] != "completed":
            print(f"  {r['config']:<5}{str(r['sample'])[-40:]:<42}{r['status']}")

    print("\n" + "=" * 72)
    if pipeline_errors:
        print("检测到链路级异常：")
        for r in pipeline_errors:
            print(f"  {r['config']} {r['sample']} {r['status']}")
        fails.append("存在链路级异常")
    if fails:
        print("结论：未达验收标准")
        for f in fails:
            print(f"  - {f}")
        return 1
    print("结论：通过验收，可以上服务器跑批量")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
