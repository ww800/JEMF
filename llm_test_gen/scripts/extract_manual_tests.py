"""
B4 人工测试上界抽取脚本（步骤 39 配套工具）
================================================
从各开源项目的官方测试套件中，静态抽取覆盖目标方法的开发者测试函数，
落盘为 `data/manual_tests/<project>/<method>.py`，供 ManualTestLoader 读取。

设计约束：
- 只读取上游测试源码，不改动、不执行，产物不入库（见 .gitignore）；
- 抽取失败不抛异常，按 status 记录到 manifest，便于论文说明 B4 有效样本数；
- 产物文件头部注入项目根 sys.path 引导，保证在任意工作目录下可 import 被测包。

用法：

```bash
cd llm_test_gen

# 只做静态扫描，不写文件
python -m scripts.extract_manual_tests --limit 2 --dry-run

# 试抽前两个样本
python -m scripts.extract_manual_tests --limit 2

# 指定样本
python -m scripts.extract_manual_tests \
  --sample "more-itertools::more_itertools/recipes.py::unique"

# 全量抽取
python -m scripts.extract_manual_tests
```
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
from pathlib import Path
from typing import Optional

from config.config import get_settings
from utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_CSV = "outputs/dataset/eval_set_120.csv"
DEFAULT_SOURCE_ROOT = "data/projects"
DEFAULT_OUTPUT_ROOT = "data/manual_tests"
MANIFEST_NAME = "manual_tests_manifest.json"


# ============================================================
# 1. AST 工具
# ============================================================
def _called_name(node: ast.AST) -> str:
    """取出调用表达式的被调名：foo() -> foo，obj.foo() -> foo"""
    func = getattr(node, "func", None)
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _match_test_functions(tree: ast.Module, method_name: str) -> list[ast.AST]:
    """
    在测试模块中找出调用了目标方法的测试函数。

    只认函数名以 test 开头的顶层或类内函数，避免把 helper 当成用例。
    """
    hits: list[ast.AST] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test"):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and _called_name(child) == method_name:
                hits.append(node)
                break
    return hits


def _is_top_level_import(node: ast.AST) -> bool:
    return isinstance(node, (ast.Import, ast.ImportFrom)) and getattr(node, "col_offset", 1) == 0


def _find_owner_class(tree: ast.Module, func_node: ast.AST) -> Optional[ast.ClassDef]:
    """找出测试函数所属的 TestCase 类；顶层函数返回 None"""
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and any(child is func_node for child in node.body):
            return node
    return None


def _node_source(node: ast.AST, lines: list[str]) -> str:
    """按行号取节点源码；函数节点会把装饰器一并带上"""
    start = getattr(node, "lineno", 1)
    for deco in getattr(node, "decorator_list", []):
        start = min(start, deco.lineno)
    end = getattr(node, "end_lineno", start)
    return "".join(lines[start - 1 : end])


def _collect_top_imports(tree: ast.Module, lines: list[str]) -> list[str]:
    """收集模块级 import 语句的原始源码（跨行 import 一并保留）"""
    blocks: list[str] = []
    seen: set[str] = set()
    for node in tree.body:
        if not _is_top_level_import(node):
            continue
        text = _node_source(node, lines)
        if text.strip() and text not in seen:
            seen.add(text)
            blocks.append(text)
    return blocks


def _collect_module_assigns(
    tree: ast.Module, lines: list[str]
) -> list[tuple[set[str], str, int]]:
    """
    收集模块级赋值，返回 [(定义的名字集合, 源码, 行号)]。

    上游测试常用模块级常量（如 STRING_PARAM_TYPE）做参数化，
    只抽测试函数会导致 NameError，需要按引用关系一并带上。
    """
    items: list[tuple[set[str], str, int]] = []
    for node in tree.body:
        names: set[str] = set()
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = {node.target.id}
        if names:
            items.append((names, _node_source(node, lines), node.lineno))
    return items


def _referenced_names(node: ast.AST) -> set[str]:
    """收集节点源码中引用到的所有标识符"""
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


# ============================================================
# 2. 抽取器
# ============================================================
class ManualTestExtractor:
    """按评测集逐条抽取开发者测试"""

    def __init__(
        self,
        csv_path: Path,
        source_root: Path,
        output_root: Path,
        overwrite: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.csv_path = csv_path
        self.source_root = source_root
        self.output_root = output_root
        self.overwrite = overwrite
        self.dry_run = dry_run
        self.records: list[dict] = []
        self._used_paths: dict[Path, str] = {}

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def run(
        self,
        limit: Optional[int] = None,
        samples: Optional[set[str]] = None,
        project: Optional[str] = None,
    ) -> list[dict]:
        rows = self._load_rows()
        if project:
            rows = [r for r in rows if r["project"] == project]
        if samples:
            rows = [r for r in rows if r["sample_id"] in samples]
        if limit is not None:
            rows = rows[:limit]
        if not rows:
            logger.warning("没有匹配到任何待抽取样本")
            return []

        for row in rows:
            self.records.append(self.extract_one(row))
        return self.records

    # --------------------------------------------------------
    # 单条抽取
    # --------------------------------------------------------
    def extract_one(self, row: dict) -> dict:
        sample_id = row["sample_id"]
        project = row["project"]
        version = row.get("source_version") or ""
        method_name = row["method_name"]
        class_name = (row.get("class_name") or "").strip()
        target_file = row["file"]

        record: dict = {
            "sample_id": sample_id,
            "project": project,
            "method_name": method_name,
            "class_name": class_name,
            "target_file": target_file,
            "status": "skipped",
            "reason": "",
            "source_test_file": "",
            "source_test_line": 0,
            "output_path": "",
        }

        project_root = self._locate_project_root(project, version)
        if project_root is None:
            record["reason"] = "project_root_not_found"
            logger.info("跳过 %s：未找到项目目录 %s-%s", sample_id, project, version)
            return record

        hits = self._search_in_tests(project_root, target_file, method_name)
        if not hits:
            record["reason"] = "no_developer_test_found"
            logger.info("跳过 %s：上游测试未直接调用 %s", sample_id, method_name)
            return record

        # 命中多个时取第一个（优先同模块对应的测试文件，见 _search_in_tests 排序）
        test_path, line_no, func_node, all_imports, all_assigns, lines = hits[0]

        # 默认 <method>.py，便于 pytest 按模块名导入；同项目重名时才加类名前缀
        out_name = f"{method_name}.py"
        out_path = self.output_root / project / out_name
        if self._used_paths.get(out_path, sample_id) != sample_id:
            out_name = f"{class_name or 'Unknown'}.{method_name}.py"
            out_path = self.output_root / project / out_name
        self._used_paths.setdefault(out_path, sample_id)

        if out_path.exists() and not self.overwrite:
            record.update(
                status="exists",
                reason="output_file_already_exists",
                output_path=str(out_path),
                source_test_file=str(test_path),
                source_test_line=line_no,
            )
            logger.info("已存在，跳过写入：%s", out_path)
            return record

        code = self._render(
            project_root=project_root,
            target_file=target_file,
            test_path=test_path,
            imports=all_imports,
            assigns=all_assigns,
            unit=func_node,
            lines=lines,
            method_name=method_name,
        )

        out_path.parent.mkdir(parents=True, exist_ok=True)
        if self.dry_run:
            record.update(
                status="dry_run",
                output_path=str(out_path),
                source_test_file=str(test_path),
                source_test_line=line_no,
            )
            logger.info("dry-run 命中：%s -> %s", sample_id, out_path)
            return record

        out_path.write_text(code, encoding="utf-8")

        record.update(
            status="success",
            output_path=str(out_path),
            source_test_file=str(test_path),
            source_test_line=line_no,
        )
        logger.info("抽取成功：%s -> %s", sample_id, out_path)
        return record

    # --------------------------------------------------------
    # 定位项目目录
    # --------------------------------------------------------
    def _locate_project_root(self, project: str, version: str) -> Optional[Path]:
        exact = self.source_root / f"{project}-{version}"
        if version and exact.is_dir():
            return exact
        candidates = sorted(self.source_root.glob(f"{project}-*"))
        return candidates[0] if candidates else None

    # --------------------------------------------------------
    # 在上游 tests/ 中搜索
    # --------------------------------------------------------
    def _search_in_tests(
        self, project_root: Path, target_file: str, method_name: str
    ) -> list[tuple[Path, int, ast.AST, list[str], list, list[str]]]:
        """
        返回 [(测试文件, 行号, 测试单元节点, 模块级 import, 模块级赋值, 源码行)]。

        排序规则：测试文件名与目标模块名越接近，优先级越高
        （recipes.py -> test_recipes.py），降低同名方法误配概率。
        """
        tests_dir = project_root / "tests"
        if not tests_dir.is_dir():
            return []

        target_stem = Path(target_file).stem.lower()
        results: list[tuple[int, Path, int, ast.AST, list[str], list, list[str]]] = []

        for test_path in sorted(tests_dir.rglob("test_*.py")):
            try:
                source = test_path.read_text(encoding="utf-8", errors="ignore")
                tree = ast.parse(source)
            except (SyntaxError, OSError) as exc:
                logger.debug("测试文件解析失败 %s: %s", test_path, exc)
                continue

            hits = _match_test_functions(tree, method_name)
            if not hits:
                continue

            lines = source.splitlines(keepends=True)
            imports = _collect_top_imports(tree, lines)
            assigns = _collect_module_assigns(tree, lines)
            affinity = 0 if target_stem in test_path.stem.lower() else 1
            units: dict[int, ast.AST] = {}
            for node in hits:
                # TestCase 类内方法必须整类抽取，否则 self / setUp 失效
                unit = _find_owner_class(tree, node) or node
                units[id(unit)] = unit
            for unit in units.values():
                results.append((affinity, test_path, unit.lineno, unit, imports, assigns, lines))

        results.sort(key=lambda item: (item[0], item[2]))
        return [(p, ln, node, imps, asg, lines) for _, p, ln, node, imps, asg, lines in results]

    # --------------------------------------------------------
    # 渲染输出文件
    # --------------------------------------------------------
    def _render(
        self,
        project_root: Path,
        target_file: str,
        test_path: Path,
        imports: list[str],
        assigns: list[tuple[set[str], str, int]],
        unit: ast.AST,
        lines: list[str],
        method_name: str,
    ) -> str:
        """拼接 sys.path 引导 + 原 import + 被引用的模块级常量 + 测试单元"""
        # click 等项目的源码在 src/ 下，需要把 src 而非仓库根加入 sys.path
        import_root = project_root / "src" if target_file.replace("\\", "/").startswith("src/") else project_root
        rel = os.path.relpath(test_path, project_root)
        needed = _referenced_names(unit)

        # 按引用关系挑选模块级常量，循环两轮处理常量之间的依赖
        selected: dict[int, str] = {}
        for _ in range(2):
            for names, src, lineno in assigns:
                if names & needed and lineno not in selected:
                    selected[lineno] = src
                    needed |= names
        const_block = "".join(selected[k] for k in sorted(selected))

        header = [
            f'"""B4 人工测试上界：从上游开发者测试抽取（{rel}，方法 {method_name}）',
            "",
            "本文件由 scripts/extract_manual_tests.py 自动生成，产物不入库。",
            '"""',
            "",
            "import sys as _jemf_sys",
            "from pathlib import Path as _jemf_Path",
            "",
            f"_JEMF_PROJECT_ROOT = _jemf_Path(r'{import_root}')",
            "if str(_JEMF_PROJECT_ROOT) not in _jemf_sys.path:",
            "    _jemf_sys.path.insert(0, str(_JEMF_PROJECT_ROOT))",
            "",
        ]
        body = "".join(imports).rstrip() + "\n\n"
        if const_block:
            body += const_block.rstrip() + "\n\n\n"
        return "\n".join(header) + body + _node_source(unit, lines).rstrip() + "\n"

    # --------------------------------------------------------
    # CSV
    # --------------------------------------------------------
    def _load_rows(self) -> list[dict]:
        if not self.csv_path.is_file():
            raise FileNotFoundError(f"评测集不存在: {self.csv_path}")
        with self.csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))


# ============================================================
# 3. 命令行入口
# ============================================================
def _summarize(records: list[dict]) -> dict:
    stats: dict[str, int] = {}
    for r in records:
        stats[r["status"]] = stats.get(r["status"], 0) + 1
    return stats


def main() -> int:
    settings = get_settings()
    project_root = settings.path.project_root

    parser = argparse.ArgumentParser(description="从上游开发者测试抽取 B4 人工测试")
    parser.add_argument("--csv", default=DEFAULT_CSV, help="评测集 CSV（相对 llm_test_gen 根目录）")
    parser.add_argument("--source-root", default=DEFAULT_SOURCE_ROOT, help="上游项目源码根目录")
    parser.add_argument("--output-root", default=DEFAULT_OUTPUT_ROOT, help="抽取产物输出目录")
    parser.add_argument("--project", default=None, help="只处理指定项目，如 sqlparse")
    parser.add_argument("--sample", default=None, help="逗号分隔的 sample_id 列表")
    parser.add_argument("--limit", type=int, default=None, help="最多处理多少条")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在的产物")
    parser.add_argument("--dry-run", action="store_true", help="只扫描不写文件")
    args = parser.parse_args()

    def _resolve(p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else project_root / path

    csv_path = _resolve(args.csv)
    source_root = _resolve(args.source_root)
    output_root = _resolve(args.output_root)

    if args.dry_run:
        logger.info("dry-run：仅扫描，不写入任何文件")

    extractor = ManualTestExtractor(
        csv_path=csv_path,
        source_root=source_root,
        output_root=output_root,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
    )

    samples = {s.strip() for s in args.sample.split(",")} if args.sample else None
    records = extractor.run(limit=args.limit, samples=samples, project=args.project)

    stats = _summarize(records)
    logger.info("抽取完成：%s", stats)

    if not args.dry_run and records:
        manifest_path = output_root / MANIFEST_NAME
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        existing: list[dict] = []
        if manifest_path.is_file():
            try:
                existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                existing = []
        merged = {r["sample_id"]: r for r in existing}
        merged.update({r["sample_id"]: r for r in records})
        manifest_path.write_text(
            json.dumps(list(merged.values()), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info("manifest 已更新：%s", manifest_path)

    for r in records:
        logger.info(
            "%-12s %-50s %s", r["status"], r["sample_id"], r["reason"] or r["output_path"]
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
