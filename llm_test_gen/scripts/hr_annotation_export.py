"""
HR 人工标注表导出（2026-12-01）
================================
从 qwen-plus 主表的 states/*.json 中抽取被幻觉过滤器标记的测试（pending_flagged），
连同目标方法源码与完整测试代码，导出为 CSV 供真人标注。

标注目的：为 HR（幻觉测试比例）建立外部效度锚点——当前 HR 由自定规则统计，
属于"自证指标"。人工标注 50-100 个测试后，可计算规则判定与人工判定的一致率
（precision/recall），回应审稿质疑。

标注类别（对应论文定义 1）：
    H1 符号不存在：引用不存在的模块/类/函数/方法
    H2 断言恒真：无断言、断言恒真、仅检查返回类型
    H3 归一化重复：对同一方法生成近重复用例
    H4 被测方法不可达：假对象替换导致真实方法未执行
    OK 正常测试：不属于以上任一问题

用法：
    python -m scripts.hr_annotation_export --limit 100
    python -m scripts.hr_annotation_export --runs outputs/runs/2026-11-27_B8_42_qwen-plus \
        --output outputs/reports/hr_annotation_sheet.csv
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import re
import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def extract_method_source(file_path: Path, method_name: str, class_name: Optional[str]) -> str:
    """抽取目标方法源码；失败时返回空串"""
    if not file_path.exists():
        return ""
    source = file_path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ""
    lines = source.splitlines(keepends=True)

    def find(body: list[ast.AST]) -> Optional[ast.AST]:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
                return node
        return None

    target: Optional[ast.AST] = None
    if class_name:
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                target = find(node.body)
                break
    if target is None:
        target = find(tree.body)
    if target is None:
        return ""
    return "".join(lines[target.lineno - 1 : getattr(target, "end_lineno", target.lineno)])


def split_tests(code: str) -> dict[str, str]:
    """把完整测试代码按 class/function 切成 {test_id: code}"""
    result: dict[str, str] = {}
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return result
    lines = code.splitlines(keepends=True)

    def record(node: ast.AST, prefix: str = "") -> None:
        name = getattr(node, "name", "")
        key = f"{prefix}{name}" if prefix else name
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                    start, end = child.lineno - 1, getattr(child, "end_lineno", child.lineno)
                    result[f"{key}::{child.name}"] = "".join(lines[start:end])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and name.startswith("test"):
            start, end = node.lineno - 1, getattr(node, "end_lineno", node.lineno)
            result[name] = "".join(lines[start:end])

    for node in tree.body:
        record(node)
    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="导出 HR 人工标注表")
    p.add_argument("--runs", default="outputs/runs/2026-11-27_B8_42_qwen-plus")
    p.add_argument("--projects", default="data/projects")
    p.add_argument("--limit", type=int, default=100, help="最多导出的测试条数（默认 100）")
    p.add_argument("--output", default="outputs/reports/hr_annotation_sheet.csv")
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

    # 读样本元信息（从 samples/*.json），建 sample_id -> 元信息 映射
    meta: dict[str, dict] = {}
    for sf in (runs / "samples").glob("*.json"):
        payload = json.loads(sf.read_text(encoding="utf-8"))
        s = payload.get("sample") or {}
        if s.get("sample_id"):
            meta[s["sample_id"]] = s

    rows: list[dict] = []
    for stf in sorted((runs / "states").glob("*.json")):
        state = json.loads(stf.read_text(encoding="utf-8"))
        flagged = state.get("pending_flagged") or []
        if not flagged:
            continue
        sample_id = state.get("sample_id", "")
        s = meta.get(sample_id, {})
        project = str(s.get("project", ""))
        rel_file = str(s.get("file", ""))
        method = str(s.get("method_name", ""))
        cls = s.get("class_name")

        proj_dirs = [d for d in projects.iterdir() if d.is_dir() and d.name.startswith(project + "-")]
        method_src = ""
        if proj_dirs and rel_file and method:
            method_src = extract_method_source(proj_dirs[0] / rel_file, method, cls)

        code = state.get("best_code") or ""
        tests = split_tests(code)
        for item in flagged:
            test_id = item.get("test_id", "") if isinstance(item, dict) else str(item)
            if len(rows) >= args.limit:
                break
            # test_id 可能是 "Class::method" 或裸 "method"，两种键都试
            test_code = tests.get(test_id, "")
            if not test_code and "::" in test_id:
                test_code = tests.get(test_id.split("::")[-1], "")
            mname = test_id.split("::")[-1]
            if not test_code:
                # 从 best_code 按方法名抽取
                m = re.search(
                    rf"(?:^|\n)([ \t]*def {re.escape(mname)}\s*\([^)]*\)[^\n]*\n(?:[ \t]+\S.*\n|[ \t]*\n)*)",
                    code,
                )
                test_code = m.group(1) if m else ""
            if not test_code:
                # 被标记测试可能来自早期轮次、已被 best_code 剔除：
                # 从该样本所有 raw response 中按方法名抽取
                raw_prefix = re.sub(r"[^A-Za-z0-9_.\-]+", "_", sample_id.replace("::", "_"))
                pattern = rf"(?:^|\n)([ \t]*def {re.escape(mname)}\s*\([^)]*\)[^\n]*\n(?:[ \t]+\S.*\n|[ \t]*\n)*)"
                for rp in sorted((runs / "raw").glob(f"{raw_prefix}*response*.txt")):
                    try:
                        rtext = rp.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    m = re.search(pattern, rtext)
                    if m:
                        test_code = m.group(1)
                        break
            rows.append({
                "row_id": len(rows) + 1,
                "sample_id": sample_id,
                "project": project,
                "method": method,
                "complexity": s.get("complexity_level", ""),
                "seed": state.get("seed", ""),
                "test_id": test_id,
                "method_source": method_src.replace("\n", "\\n")[:3000],
                "test_code": test_code.replace("\n", "\\n")[:3000],
                "system_flag": "H2_suspected",
                "human_label": "",
                "human_note": "",
            })
        if len(rows) >= args.limit:
            break

    output.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys()) if rows else ["row_id"]
    with output.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"导出标注条目: {len(rows)}（上限 {args.limit}）")
    print(f"来源: {runs}")
    print(f"输出: {output}")
    if rows:
        print("列说明: human_label 填 H1/H2/H3/H4/OK；human_note 可写理由")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
