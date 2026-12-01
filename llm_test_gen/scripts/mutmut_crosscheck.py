"""
mutmut 交叉验证（2026-12-01）
================================
对同一批目标方法源码，分别用自研 AST 变异器（modules/mutator.py）与
mutmut 3.x（libcst 算子）生成变异体，比较算子覆盖与数量级，用于回应
"自研引擎未与 mutmut 交叉验证"的审稿质疑。

口径说明：
- 两边算子集合不同：自研 6 类（ROR/AOR/AUGASSIGN/LCR/CRP/SDL），
  mutmut 3.9 有 18 个算子、16 个类别（含 string/name/lambda/match 等）。
- 因此不比较"变异体总数是否相等"，而是比较：
  (a) 共同算子类别（operator / assignment.augmented / number / assignment）
      两边是否都能生成变异体；
  (b) 每个方法上两边变异体数量的秩相关（Spearman）；
  (c) mutmut 额外覆盖的类别清单（自研未覆盖，作为局限性如实报告）。
- 不排除等价变异体，与论文口径一致。

用法：
    python -m scripts.mutmut_crosscheck --limit 12
    python -m scripts.mutmut_crosscheck --samples outputs/reports/mutmut_crosscheck.csv
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import re
import statistics
import sys
import textwrap
from collections import Counter
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from modules.mutator import Mutator

try:
    import libcst as cst
    import libcst.matchers as cst_matchers
    import mutmut.mutation.mutators as mmp
    MUTMUT_OK = True
except ImportError as exc:  # pragma: no cover
    cst = None
    mmp = None
    MUTMUT_OK = False
    print(f"[warn] mutmut/libcst 不可用: {exc}")


def extract_method_source(file_path: Path, method_name: str, class_name: Optional[str]) -> Optional[str]:
    """从项目源码中抽取目标方法（含类方法）的源码文本"""
    if not file_path.exists():
        return None
    source = file_path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    lines = source.splitlines(keepends=True)

    def find_func(body: list[ast.AST]) -> Optional[ast.FunctionDef | ast.AsyncFunctionDef]:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
                return node
        return None

    target: Optional[ast.AST] = None
    if class_name:
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                target = find_func(node.body)
                break
    if target is None:
        target = find_func(tree.body)
    if target is None:
        return None
    start = target.lineno - 1
    end = getattr(target, "end_lineno", target.lineno)
    return "".join(lines[start:end])


def self_mutants(source: str) -> tuple[int, Counter]:
    """自研 AST 引擎：返回变异体数与算子计数"""
    mutator = Mutator()
    try:
        mutants = mutator.generate_mutants(textwrap.dedent(source))
    except Exception:
        return 0, Counter()
    if not mutants:
        return 0, Counter()
    ops = Counter()
    for m in mutants:
        op = getattr(m, "operator", None) or getattr(m, "mutation_type", None) or "unknown"
        ops[str(op)] += 1
    return len(mutants), ops


def mutmut_mutants(source: str) -> tuple[int, Counter]:
    """mutmut 3.x（libcst）：返回变异体数与类别计数"""
    if not MUTMUT_OK:
        return 0, Counter()
    try:
        module = cst.parse_module(textwrap.dedent(source))
    except Exception:
        return 0, Counter()

    total = 0
    categories: Counter = Counter()
    matcher = cst_matchers
    for node_type, category, fn in mmp.mutation_operators:
        try:
            nodes = matcher.findall(
                module, matcher.MatchIfTrue(lambda n, t=node_type: isinstance(n, t))
            )
            count = 0
            for node in nodes:
                try:
                    count += len(list(fn(node)))
                except Exception:
                    pass
        except Exception:
            continue
        total += count
        if count:
            categories[str(category)] += count
    return total, categories


def spearman(xs: list[float], ys: list[float]) -> Optional[float]:
    """无 scipy 依赖的 Spearman 秩相关"""
    if len(xs) < 3 or len(xs) != len(ys):
        return None

    def rank(vals: list[float]) -> list[float]:
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        ranks = [0.0] * len(vals)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                ranks[order[k]] = avg
            i = j + 1
        return ranks

    rx, ry = rank(xs), rank(ys)
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return round(num / den, 4) if den else None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="mutmut 与自研变异引擎交叉验证")
    p.add_argument("--limit", type=int, default=12, help="抽取的样本数（默认 12）")
    p.add_argument("--runs", default="outputs/runs/2026-11-27_B8_42_qwen-plus", help="样本 run 目录")
    p.add_argument("--projects", default="data/projects", help="项目源码根目录")
    p.add_argument("--output", default="outputs/reports/mutmut_crosscheck.csv", help="输出 CSV")
    return p


def main() -> int:
    args = build_parser().parse_args()
    runs = Path(args.runs)
    if not runs.is_absolute():
        runs = PROJECT_ROOT / runs
    projects = Path(args.projects)
    if not projects.is_absolute():
        projects = PROJECT_ROOT / projects
    output = Path(args.output)
    if not output.is_absolute():
        output = PROJECT_ROOT / output

    sample_files = sorted((runs / "samples").glob("*.json"))[: args.limit]
    rows: list[dict] = []
    self_counts: list[float] = []
    mutmut_counts: list[float] = []
    self_ops: Counter = Counter()
    mutmut_cats: Counter = Counter()

    for sf in sample_files:
        payload = json.loads(sf.read_text(encoding="utf-8"))
        sample = payload.get("sample") or {}
        if not sample:
            continue
        project = str(sample.get("project", ""))
        rel_file = str(sample.get("file", ""))
        method = str(sample.get("method_name", ""))
        cls = sample.get("class_name")
        proj_dirs = [d for d in projects.iterdir() if d.is_dir() and d.name.startswith(project + "-")]
        if not proj_dirs or not rel_file or not method:
            continue
        src_path = proj_dirs[0] / rel_file
        source = extract_method_source(src_path, method, cls)
        if not source:
            continue
        sc, so = self_mutants(source)
        mc, mo = mutmut_mutants(source)
        self_counts.append(sc)
        mutmut_counts.append(mc)
        self_ops.update(so)
        mutmut_cats.update(mo)
        rows.append({
            "sample_id": sample.get("sample_id", sf.stem),
            "project": project,
            "method": method,
            "loc": sample.get("loc", ""),
            "complexity": sample.get("complexity_level", ""),
            "self_mutants": sc,
            "mutmut_mutants": mc,
            "self_ops": ";".join(f"{k}:{v}" for k, v in so.most_common()),
            "mutmut_categories": ";".join(f"{k}:{v}" for k, v in mo.most_common()),
        })

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["sample_id"])
        writer.writeheader()
        writer.writerows(rows)

    rho = spearman(self_counts, mutmut_counts)
    print(f"交叉验证样本数: {len(rows)}")
    print(f"自研引擎变异体总数: {sum(self_counts)}")
    print(f"mutmut 变异体总数: {sum(mutmut_counts)}")
    print(f"数量秩相关 Spearman ρ = {rho}")
    print(f"自研算子分布: {dict(self_ops.most_common())}")
    print(f"mutmut 类别分布: {dict(mutmut_cats.most_common())}")
    print(f"报告: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
