"""
HR 过滤规则离线回放（2026-12-01）
====================================
用 B8 主表各样本的 LLM 原始生成（raw/initial_response），离线重放真实幻觉过滤器，
导出**真正被剔除的测试**（FilterResult.removed）及其规则与理由，供人工核对
HR 规则判定是否准确。

与 hr_annotation_export.py 的区别：
- 旧脚本抽的是 pending_flagged（H2 待补强标记，测试仍被保留），抽错了对象；
- 本脚本跑真实过滤器，取 removed（hard_remove / merge），才是真正的幻觉测试。

不调用 LLM、不花积分。

用法：
    python -m scripts.hr_filter_replay --limit 15
    python -m scripts.hr_filter_replay --output outputs/reports/hr_filter_replay.xlsx
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
import textwrap
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from modules.code_parser import CodeParser
from modules.hallucination_filter import HallucinationFilter
from modules.branch_extractor import BranchExtractor
from modules.complexity_calculator import ComplexityCalculator


def extract_class_source(tree: ast.Module, class_name: str) -> str:
    """抽取指定类的完整源码（含类定义行）"""
    lines = ast.unparse(tree).splitlines(keepends=True)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            start = node.lineno - 1
            end = getattr(node, "end_lineno", node.lineno)
            return "".join(lines[start:end])
    return ""


def build_target_code(source: str, method_name: str, class_name: Optional[str]) -> Optional[str]:
    """构造过滤器的 target_code：类方法给类源码，普通函数给函数源码"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    if class_name:
        cls_src = extract_class_source(tree, class_name)
        return cls_src if cls_src else source
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
            start, end = node.lineno - 1, getattr(node, "end_lineno", node.lineno)
            return "".join(source.splitlines(keepends=True)[start:end])
    return source


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="HR 过滤规则离线回放")
    p.add_argument("--runs", default="outputs/runs/2026-11-27_B8_42_qwen-plus")
    p.add_argument("--projects", default="data/projects")
    p.add_argument("--limit", type=int, default=15, help="处理的样本数（默认 15）")
    p.add_argument("--output", default="outputs/reports/hr_filter_replay.xlsx")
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

    versions = {
        "click": "8.1.8", "more-itertools": "10.5.0", "packaging": "24.2",
        "pyparsing": "3.2.1", "python-dateutil": "2.9.0.post0", "sqlparse": "0.5.3",
    }

    # 样本元信息
    meta: dict[str, dict] = {}
    for sf in (runs / "samples").glob("*.json"):
        payload = json.loads(sf.read_text(encoding="utf-8"))
        s = payload.get("sample") or {}
        if s.get("sample_id"):
            meta[s["sample_id"]] = s

    filt = HallucinationFilter()
    rows: list[dict] = []
    sample_files = sorted((runs / "samples").glob("*.json"))[: args.limit]

    for sf in sample_files:
        payload = json.loads(sf.read_text(encoding="utf-8"))
        s = payload.get("sample") or {}
        sid = s.get("sample_id", "")
        project = str(s.get("project", ""))
        rel_file = str(s.get("file", ""))
        method = str(s.get("method_name", ""))
        cls = s.get("class_name")

        proj_dirs = [d for d in projects.iterdir() if d.is_dir() and d.name.startswith(project + "-")]
        if not proj_dirs:
            continue
        source_path = proj_dirs[0] / rel_file
        if not source_path.exists():
            continue
        source = source_path.read_text(encoding="utf-8", errors="replace")
        target_code = build_target_code(source, method, cls)
        if not target_code:
            continue
        try:
            context = CodeParser(target_code).parse()
            extraction = BranchExtractor(target_code).extract()
            context.branches = extraction.branches
            context.raises = extraction.raises
            ComplexityCalculator(target_code).fill_context(context)
        except Exception:
            continue

        # 找初始原始生成 response
        # raw 文件名会规范化掉路径/方法名开头的下划线，用 method 末段做模糊匹配
        method_tail = method.split(".")[-1]
        all_responses = sorted((runs / "raw").glob("*initial_response*.txt"))
        responses = [p for p in all_responses if method_tail in p.name and project in p.name]
        if not responses:
            continue
        test_code = responses[0].read_text(encoding="utf-8", errors="replace")
        # 剥掉 markdown 代码块标记（真实 pipeline 在过滤前会做同样处理）
        test_code = test_code.strip()
        if test_code.startswith("```"):
            first_nl = test_code.find("\n")
            if first_nl >= 0:
                test_code = test_code[first_nl + 1:]
        if test_code.endswith("```"):
            test_code = test_code[:-3]
        test_code = test_code.strip()

        try:
            result = filt.apply(context, test_code, target_code)
        except Exception:
            continue

        for item in result.removed:
            rows.append({
                "sample_id": sid,
                "project": project,
                "method": method,
                "complexity": s.get("complexity_level", ""),
                "test_id": item.test.test_id,
                "rules": ",".join(item.rules),
                "action": item.action,
                "reason": item.reason,
                "test_code": item.test.code[:2500].replace("\n", "\\n"),
                "system_rule": ",".join(item.rules),
                "human_verdict": "",
                "human_note": "",
            })

    if not rows:
        print("没有导出任何被剔除的测试（可能 raw 文件名不匹配或过滤器未剔除）")
        return 1

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = "被剔除测试"
        headers = ["序号", "样本ID", "项目", "方法", "复杂度", "测试ID", "触发规则", "动作", "系统理由", "测试源码", "人工判定(真幻觉/误判)", "人工备注"]
        ws.append(headers)
        for i, r in enumerate(rows, 1):
            ws.append([
                i, r["sample_id"], r["project"], r["method"], r["complexity"],
                r["test_id"], r["rules"], r["action"], r["reason"],
                r["test_code"].replace("\\n", "\n"), "", "",
            ])
        widths = [6, 42, 14, 26, 10, 38, 18, 14, 60, 70, 22, 32]
        for idx, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(idx)].width = w
        for c in ws[1]:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="DDEBF7")
            c.alignment = Alignment(wrap_text=True, vertical="center")
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical="top")

        info = wb.create_sheet("说明")
        info.column_dimensions["A"].width = 110
        notes = [
            "HR 过滤规则离线回放 · 使用说明", "",
            "数据来源：B8 主表种子42，取 15 个样本的 LLM 原始生成代码，离线重放真实幻觉过滤器。",
            "本表只列「被过滤器剔除」的测试（removed），不是 H2 待补强标记。",
            "",
            "人工判定填「真幻觉」或「误判」：",
            "真幻觉 = 测试确实有问题（符号不存在/断言恒真/重复/被测方法不可达）",
            "误判 = 测试其实正常，过滤器错删了",
            "",
            "触发规则含义：rule1=标识符不存在, rule2=断言无效, rule3=重复,",
            "rule4=非法导入, rule5=异常不匹配, rule6=虚构资源, H4=被测方法不可达",
            "",
            "标记完发我，我统计过滤器精确率 = 真幻觉数 / 剔除总数。",
        ]
        for i, n in enumerate(notes, 1):
            cell = info.cell(row=i, column=1, value=n)
            if i == 1:
                cell.font = Font(bold=True)

        output.parent.mkdir(parents=True, exist_ok=True)
        wb.save(output)
    except ImportError:
        output = output.with_suffix(".csv")
        import csv
        with output.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    print(f"回放样本数: {len(sample_files)}")
    print(f"被剔除测试数: {len(rows)}")
    from collections import Counter
    print(f"规则分布: {dict(Counter(r['rules'] for r in rows))}")
    print(f"输出: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
