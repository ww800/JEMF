"""
路由决策与失败归因统计（bug #23 / #24 修复效果的量化口径）
==========================================================
从 `outputs/runs/<run>/states/*.json` 汇总每个配置的：

- 任务级：completed / failed / skipped、平均轮次、平均 token；
- 决策级：`route_decisions` 的 rule（R1–R4）与 resolution 分布；
- 重点指标：**no_signal 率**（bug #24 靶点）与 **R4 terminate 率**（bug #23 靶点）；
- 失败归因：`fail_reason` 前缀计数。

用途：
1. 新旧代码同一批样本的对照（旧代码 no_signal 约占 R4 的 40%、R4 terminate 的 71 轮里 63 轮 failed）；
2. 论文附录里"路由行为的可解释性"统计表；
3. 后续回归时确认修复没有回退。

用法：
```bash
cd llm_test_gen
python -m scripts.route_stats --date 2026-11-18 --seed 42 --configs B5,B6,B7,B8,B9,B10
python -m scripts.route_stats --date 2026-11-18 --seed 42 --out outputs/reports/route_stats_s42.csv
```
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Optional

DEFAULT_RUNS = "outputs/runs"
DEFAULT_REPORT_DIR = "outputs/reports"
DONE_STATUSES = {"completed", "success"}


def _iter_state_files(
    runs_root: Path, date: str, seed: Optional[str], configs: Optional[set[str]]
) -> list[Path]:
    files: list[Path] = []
    for path in sorted(runs_root.glob(f"{date}_*/states/*.json")):
        run_name = path.parent.parent.name
        # 目录名：<date>_<config>_<seed>_<model> 或 <date>_<config>_<seed>
        parts = run_name.split("_")
        if len(parts) < 3:
            continue
        config = parts[1]
        run_seed = parts[2]
        if configs and config not in configs:
            continue
        if seed and run_seed != seed:
            continue
        files.append(path)
    return files


def _fail_bucket(reason: str) -> str:
    """把 fail_reason 归到稳定桶，便于计数（原始文本仍是长句）。"""
    if not reason:
        return "(empty)"
    text = str(reason)
    for marker, label in (
        ("manual_test_not_found", "manual_test_not_found"),
        ("collection_error", "collection_error"),
        ("CollectionError", "collection_error"),
        ("timeout", "timeout"),
        ("Timeout", "timeout"),
        # 403/WAF 必须排在「模型调用失败」之前：后者的文本里也含 403 原文，
        # 否则基础设施故障会被并进普通 LLM 失败桶。
        ("waf拦截", "waf_403"),
        ("error code: 403", "waf_403"),
        ("模型调用失败", "llm_call_failed"),
        ("pynguin", "pynguin_error"),
    ):
        if marker in text:
            return label
    return text.split("：")[0].split(":")[0][:40]


def collect(files: list[Path]) -> tuple[list[dict], dict[str, dict]]:
    rows: list[dict] = []
    per_config: dict[str, dict] = {}

    for path in files:
        state = json.loads(path.read_text(encoding="utf-8"))
        config = state.get("config_name") or "?"
        bucket = per_config.setdefault(
            config,
            {
                "tasks": 0,
                "status": Counter(),
                "rounds": [],
                "tokens": [],
                "rules": Counter(),
                "resolutions": Counter(),
                "fail_reasons": Counter(),
            },
        )
        bucket["tasks"] += 1
        bucket["status"][state.get("status") or "?"] += 1
        rounds = state.get("rounds")
        if isinstance(rounds, int):
            bucket["rounds"].append(rounds)
        tokens = state.get("token_used")
        if isinstance(tokens, (int, float)) and tokens:
            bucket["tokens"].append(tokens)

        decisions = state.get("route_decisions") or []
        for decision in decisions:
            bucket["rules"][decision.get("rule") or "?"] += 1
            bucket["resolutions"][decision.get("resolution") or "?"] += 1
            rows.append(
                {
                    "config": config,
                    "sample": state.get("sample_id"),
                    "status": state.get("status"),
                    "rounds": rounds,
                    "rule": decision.get("rule"),
                    "resolution": decision.get("resolution"),
                    "target": decision.get("route"),
                    "tests_passed": decision.get("tests_passed"),
                    "alive_mutants": decision.get("alive_mutants"),
                    "error_codes": "|".join(decision.get("error_codes") or []),
                }
            )

        reason = state.get("fail_reason") or ""
        if reason:
            bucket["fail_reasons"][_fail_bucket(reason)] += 1

    return rows, per_config


def summarize(per_config: dict[str, dict]) -> list[dict]:
    out: list[dict] = []
    for config in sorted(per_config, key=lambda c: (len(c), c)):
        b = per_config[config]
        total = b["tasks"] or 1
        decisions = sum(b["resolutions"].values()) or 1
        r4 = sum(v for k, v in b["rules"].items() if k == "R4")
        no_signal = b["resolutions"].get("no_signal", 0)
        terminate = b["resolutions"].get("terminate", 0)
        repair = (
            b["resolutions"].get("fallback_execution", 0)
            + b["resolutions"].get("assertion_repair", 0)
            + b["resolutions"].get("execution_first", 0)
            + b["resolutions"].get("single_signal", 0)
            + b["resolutions"].get("hard_error_first", 0)
            + b["resolutions"].get("mutation_preferred", 0)
        )
        avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else 0.0  # noqa: E731
        out.append(
            {
                "config": config,
                "tasks": b["tasks"],
                "completed": sum(v for k, v in b["status"].items() if k in DONE_STATUSES),
                "failed": b["status"].get("failed", 0),
                "skipped": b["status"].get("skipped", 0),
                "decisions": sum(b["resolutions"].values()),
                "decisions_per_task": round(sum(b["resolutions"].values()) / total, 2),
                "R4_decisions": r4,
                "no_signal": no_signal,
                "no_signal_share": round(no_signal / decisions, 3),
                "terminate": terminate,
                "repair_routes": repair,
                "avg_rounds": avg(b["rounds"]),
                "avg_tokens": avg(b["tokens"]),
                "rules": " ".join(f"{k}:{v}" for k, v in sorted(b["rules"].items())),
                "resolutions": " ".join(
                    f"{k}:{v}" for k, v in sorted(b["resolutions"].items(), key=lambda kv: -kv[1])
                ),
                "top_fail": " ".join(
                    f"{k}:{v}" for k, v in b["fail_reasons"].most_common(3)
                ),
            }
        )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="路由决策与失败归因统计")
    parser.add_argument("--runs", default=DEFAULT_RUNS)
    parser.add_argument("--date", required=True, help="run 日期前缀，如 2026-11-18")
    parser.add_argument("--seed", default=None, help="只统计指定种子，如 42")
    parser.add_argument("--configs", default=None, help="逗号分隔配置名，缺省全部")
    parser.add_argument("--out", default=None, help="summary CSV 输出路径")
    parser.add_argument("--detail-out", default=None, help="决策级 CSV 输出路径")
    args = parser.parse_args()

    configs = {c.strip() for c in args.configs.split(",")} if args.configs else None
    files = _iter_state_files(Path(args.runs), args.date, args.seed, configs)
    if not files:
        print(f"[空] 没有匹配的 state 文件：{args.runs}/{args.date}_*")
        return 1

    rows, per_config = collect(files)
    summary = summarize(per_config)

    header = (
        f"{'cfg':<5}{'tasks':>6}{'ok':>5}{'fail':>5}{'skip':>5}"
        f"{'decis':>7}{'R4':>5}{'noSig':>7}{'noSig%':>8}{'term':>6}{'repair':>8}"
        f"{'avgRnd':>8}{'avgTok':>9}"
    )
    print(header)
    print("-" * len(header))
    for row in summary:
        print(
            f"{row['config']:<5}{row['tasks']:>6}{row['completed']:>5}{row['failed']:>5}"
            f"{row['skipped']:>5}{row['decisions']:>7}{row['R4_decisions']:>5}"
            f"{row['no_signal']:>7}{row['no_signal_share']:>8.1%}{row['terminate']:>6}"
            f"{row['repair_routes']:>8}{row['avg_rounds']:>8.1f}{row['avg_tokens']:>9.0f}"
        )
    print()
    for row in summary:
        print(f"[{row['config']}] rules: {row['rules']}")
        print(f"       resolutions: {row['resolutions']}")
        if row["top_fail"]:
            print(f"       fail: {row['top_fail']}")

    report_dir = Path(DEFAULT_REPORT_DIR)
    out_path = Path(args.out) if args.out else report_dir / f"route_stats_{args.date}_seed{args.seed or 'all'}.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(summary[0].keys()))
        writer.writeheader()
        writer.writerows(summary)
    print(f"\n[写出] {out_path}")

    if args.detail_out:
        detail_path = Path(args.detail_out)
        detail_path.parent.mkdir(parents=True, exist_ok=True)
        with detail_path.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"[写出] {detail_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
