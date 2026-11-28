"""
正式显著性检验（最高标准版，2026-11-28）
=========================================================
口径（已获用户确认）：
- 数据源：llm_outputs_1128.tar.gz 内 outputs/runs/2026-11-27_*qwen-plus/samples/*.json
  （qwen-plus 三层全量主表；minimax 仅两层，不进本统计）
- 配对单位：(sample_id, seed) 逐条配对（非跨种子均值），仅 status=completed
- 指标：SC, BC, ER, MS, HR, TC（HR 含在内，修正原 statistical_tests.py 缺 HR）
- 检验：Wilcoxon 符号秩双侧（正态近似 + tie 校正，n 大与 scipy 一致）
- 效应量：Cliff's δ = P(x>y) - P(x<y)，x=B8（本文方法）
- 多重比较：Holm-Bonferroni，α=0.05
- 对比组：主对比 B1/B2/B3/B5/B6/B7 + 消融补充 B9/B10

零依赖（纯 Python），本地直接跑，只读不改任何数据。

用法:
    python scripts/stats_official.py
    python scripts/stats_official.py --archive llm_outputs_1128.tar.gz
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import tarfile
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
METRIC_KEYS = {
    "SC": "statement_coverage",
    "BC": "branch_coverage",
    "ER": "executable_rate",
    "MS": "mutation_score",
    "HR": "hallucination_rate",
    "TC": "token_cost",
}
TARGET = "B8"
PRIMARY = ["B1", "B2", "B3", "B5", "B6", "B7"]
ABLATION = ["B9", "B10"]
ALPHA = 0.05


def wilcoxon_p(diffs: Sequence[float]) -> Tuple[float, int]:
    """Wilcoxon 符号秩双侧 p 值（正态近似 + tie 校正）。"""
    nz = [d for d in diffs if abs(d) > 1e-12]
    n = len(nz)
    if n < 5:
        return float("nan"), n
    order = sorted(range(n), key=lambda i: abs(nz[i]))
    rank = [0.0] * n
    ties = []
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(abs(nz[order[j + 1]]) - abs(nz[order[i]])) < 1e-12:
            j += 1
        avg = (i + 1 + j + 1) / 2
        for k in range(i, j + 1):
            rank[order[k]] = avg
        if j > i:
            ties.append(j - i + 1)
        i = j + 1
    wp = sum(rank[i] for i in range(n) if nz[i] > 0)
    wm = sum(rank[i] for i in range(n) if nz[i] < 0)
    w = min(wp, wm)
    mu = n * (n + 1) / 4
    var = n * (n + 1) * (2 * n + 1) / 24 - sum(t ** 3 - t for t in ties) / 48
    z = (w - mu) / math.sqrt(var) if var > 0 else 0.0
    return math.erfc(abs(z) / math.sqrt(2)), n


def cliffs_delta(x: Sequence[float], y: Sequence[float]) -> float:
    wins = losses = 0
    for a in x:
        for b in y:
            if a > b + 1e-12:
                wins += 1
            elif a < b - 1e-12:
                losses += 1
    total = len(x) * len(y)
    return (wins - losses) / total if total else 0.0


def holm(p_values: Sequence[float]) -> List[float]:
    m = len(p_values)
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [0.0] * m
    running = 0.0
    for rank, idx in enumerate(order):
        running = max(running, (m - rank) * p_values[idx])
        adjusted[idx] = min(1.0, running)
    return adjusted


def load_samples(archive: Path) -> Dict[Tuple[str, str, str], dict]:
    """读 qwen-plus 全量样本级最终结果 -> (config, sample_id, seed) -> metrics。"""
    data: Dict[Tuple[str, str, str], dict] = {}
    # B1/B2/B5-B10 带 _qwen-plus 后缀；B3/B4 不调 LLM 故不带后缀
    pat = re.compile(r"outputs/runs/(2026-11-27_(B\d+)_(\d+)(?:_qwen-plus)?)/samples/[^/]+\.json$")
    import json

    with tarfile.open(archive, "r:gz") as tf:
        for name in tf.getnames():
            m = pat.search(name)
            if not m:
                continue
            cfg, seed = m.group(2), m.group(3)
            payload = json.loads(tf.extractfile(name).read().decode("utf-8"))
            if payload.get("status") != "completed":
                continue
            sid = (payload.get("sample") or {}).get("sample_id", "")
            fm = payload.get("final_metrics") or {}
            data[(cfg, sid, seed)] = fm
    return data


def run(archive: Path, output: Path) -> dict:
    data = load_samples(archive)
    configs = sorted({k[0] for k in data})
    print(f"读取 qwen-plus completed 样本: {len(data)} 条，配置: {configs}")

    records: List[dict] = []
    baselines = [b for b in PRIMARY + ABLATION if b in configs]
    for baseline in baselines:
        for mname, mkey in METRIC_KEYS.items():
            common = sorted(
                sid_seed
                for (cfg, sid, seed) in data
                if cfg == TARGET
                for sid_seed in [(sid, seed)]
                if (baseline, sid, seed) in data
            )
            x = [float(data[(TARGET, sid, seed)].get(mkey) or 0) for sid, seed in common]
            y = [float(data[(baseline, sid, seed)].get(mkey) or 0) for sid, seed in common]
            if len(common) < 5:
                p, n = float("nan"), len(common)
            else:
                p, n = wilcoxon_p([a - b for a, b in zip(x, y)])
            delta = cliffs_delta(x, y) if x and y else 0.0
            records.append(
                {
                    "group": "主对比" if baseline in PRIMARY else "消融补充",
                    "comparison": f"{TARGET} vs {baseline}",
                    "baseline": baseline,
                    "metric": mname,
                    "n_pairs": n,
                    "mean_target": round(sum(x) / len(x), 4) if x else 0,
                    "mean_baseline": round(sum(y) / len(y), 4) if y else 0,
                    "mean_diff": round((sum(x) / len(x)) - (sum(y) / len(y)), 4) if x else 0,
                    "p_value": p,
                    "p_adjusted": None,
                    "cliffs_delta": round(delta, 4),
                    "significant": "",
                }
            )

    valid = [i for i, r in enumerate(records) if not math.isnan(r["p_value"])]
    if valid:
        adj = holm([records[i]["p_value"] for i in valid])
        for idx, a in zip(valid, adj):
            records[idx]["p_adjusted"] = round(a, 6)
            records[idx]["significant"] = a < ALPHA
    for r in records:
        if math.isnan(r["p_value"]):
            r["significant"] = "skipped"

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as f:
        fields = [
            "group", "comparison", "baseline", "metric", "n_pairs",
            "mean_target", "mean_baseline", "mean_diff", "p_value",
            "p_adjusted", "cliffs_delta", "significant",
        ]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in records:
            w.writerow({k: ("" if r[k] is None else r[k]) for k in fields})
    return {"tests": len(records), "skipped": sum(1 for r in records if r["significant"] == "skipped"), "output": str(output)}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="正式显著性检验（逐种子配对 + HR + Holm）")
    p.add_argument("--archive", default=str(PROJECT_ROOT / "llm_outputs_1128.tar.gz"))
    p.add_argument("--output", default=str(PROJECT_ROOT / "outputs/reports/significance_official.csv"))
    return p


def main() -> int:
    args = build_parser().parse_args()
    summary = run(Path(args.archive), Path(args.output))
    print(f"检验完成：{summary['tests']} 项（skipped {summary['skipped']}）→ {summary['output']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
