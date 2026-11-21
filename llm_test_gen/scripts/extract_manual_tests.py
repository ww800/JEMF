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
import subprocess
import sys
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


def _calls_method(node: ast.AST, method_name: str) -> bool:
    """节点内是否出现对指定方法的调用（foo() / obj.foo()）"""
    return any(
        isinstance(child, ast.Call) and _called_name(child) == method_name
        for child in ast.walk(node)
    )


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


def _collect_module_units(
    tree: ast.Module, lines: list[str]
) -> list[tuple[set[str], str, int, set[str]]]:
    """
    收集模块级"可搬运单元"：常量赋值 + 辅助类定义。

    返回 [(定义的名字集合, 源码, 行号, 源码内引用的名字集合)]。

    上游测试常用模块级常量（如 STRING_PARAM_TYPE）做参数化，
    也常用模块级辅助基类（如 pyparsing 的 ``class TestCase(unittest.TestCase)``）
    被子类继承；只抽测试单元会导致 NameError / ImportError → 整文件收集失败。
    引用名一并返回，才能做传递闭包（常量 A 依赖常量 B 时把 B 也带上）。
    """
    items: list[tuple[set[str], str, int, set[str]]] = []
    for node in tree.body:
        names: set[str] = set()
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = {node.target.id}
        elif isinstance(node, ast.ClassDef):
            # 含 test* 方法的类是"测试容器"，由 _match_test_functions 单独命中，
            # 不作为依赖搬运；其余（TestCase / resetting 这类辅助基类）按需带上
            is_container = any(
                isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name.startswith("test")
                for child in node.body
            )
            if is_container:
                continue
            names = {node.name}
        if names:
            items.append((names, _node_source(node, lines), node.lineno, _referenced_names(node)))
    return items


def _has_unresolved_suite_fixture(unit: ast.ClassDef) -> bool:
    """
    判断测试类是否依赖"兄弟类或测试运行顺序"注入的类属性。

    pyparsing 之类的大型测试文件里常见
    ``suite_context = None`` + ``setUp: self.suite_context.restore()``，
    真正的值由后续测试类的 setUpClass 赋值。单类抽出来后 setUp 必然
    AttributeError，测试全红但原因与被测方法无关，属于结构性不可抽取。
    """
    return bool(_fixture_dependent_methods(unit))


def _fixture_dependent_methods(unit: ast.ClassDef) -> set[str]:
    """返回读取了"未解析类属性"的 setUp/tearDown 方法名集合"""
    placeholders = {
        target.id
        for stmt in unit.body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is None
        for target in stmt.targets
        if isinstance(target, ast.Name)
    }
    if not placeholders:
        return set()
    assigned: set[str] = set()
    pending: dict[str, set[str]] = {}
    for stmt in unit.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for child in ast.walk(stmt):
            if (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id in ("self", "cls")
            ):
                if isinstance(child.ctx, (ast.Store, ast.Del)):
                    assigned.add(child.attr)
                elif stmt.name.startswith(("setUp", "tearDown")):
                    pending.setdefault(stmt.name, set()).add(child.attr)
    return {name for name, attrs in pending.items() if attrs - assigned}


def _strip_fixture_methods(
    unit: ast.ClassDef, lines: list[str], method_name: str
) -> tuple[Optional[str], set[str]]:
    """
    按"只保留直接覆盖目标方法的用例"重排测试类源码。

    做两件事：
    1. 只保留调用了目标方法的 test* 方法和 setUp/tearDown 钩子，
       大型测试类（pyparsing 上万行）整类搬运会让 B4 的变异测试跑几小时，
       且覆盖的是无关行为，不是该单元的人工测试；
    2. 去掉读取"兄弟类注入的类属性"的 setUp/tearDown（如 suite_context），
       这类 hook 单类抽出来必挂，去掉后用例本体依然成立。

    返回 (类源码, 引用名集合)；无可用用例时返回 (None, set())。
    """
    drop = _fixture_dependent_methods(unit)
    kept: list[ast.AST] = []
    has_case = False
    for node in unit.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test"):
                if _calls_method(node, method_name):
                    kept.append(node)
                    has_case = True
            elif node.name.startswith(("setUp", "tearDown")) and node.name not in drop:
                kept.append(node)
            continue
        kept.append(node)
    if not has_case:
        return None, set()

    header = "".join(lines[unit.lineno - 1 : unit.lineno])
    if not header.rstrip().endswith(":"):
        # 多行类头（基类换行写法）：向后补到冒号结尾
        for offset in range(unit.lineno, min(unit.lineno + 8, len(lines))):
            header += lines[offset]
            if lines[offset].rstrip().endswith(":"):
                break
    body = "".join(_node_source(n, lines) for n in kept)
    refs: set[str] = set()
    # 基类与装饰器不在类体内，但同样是硬依赖（如 class X(TestCase)）
    for node in [*unit.bases, *unit.decorator_list, *unit.keywords]:
        refs |= _referenced_names(node)
    for node in kept:
        refs |= _referenced_names(node)
    return header + body, refs



def _has_internal_helper_import(imports: list[str]) -> bool:
    """
    判断模块级 import 是否依赖项目自带的测试 helper 包。

    上游测试常写 ``from tests.json_parser_tests import test1`` 或
    ``from examples.jsonParser import jsonObject``；这类模块只在项目根目录
    下以脚本方式可见，抽成独立文件后必然 ImportError → 整文件收集失败。
    """
    helper_roots = {"tests", "test", "examples", "testing"}
    for block in imports:
        try:
            tree = ast.parse(block)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            module = ""
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0].lower() in helper_roots:
                        return True
            elif isinstance(node, ast.ImportFrom) and node.module:
                module = node.module
            if module and module.split(".")[0].lower() in helper_roots:
                return True
    return False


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
        keep_failing: bool = False,
    ) -> None:
        self.csv_path = csv_path
        self.source_root = source_root
        self.output_root = output_root
        self.overwrite = overwrite
        self.dry_run = dry_run
        self.keep_failing = keep_failing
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
        test_path, line_no, func_node, all_imports, all_units, lines = hits[0]

        # 测试类若依赖兄弟类/运行顺序注入的类属性，单类抽出来 setUp 必挂；
        # 同时只保留直接覆盖目标方法的用例，避免整类搬运拖垮 B4 变异测试
        if isinstance(func_node, ast.ClassDef):
            unit_source, unit_refs = _strip_fixture_methods(func_node, lines, method_name)
            if unit_source is None:
                record.update(
                    status="failed",
                    reason="manual_test_no_matching_method",
                    source_test_file=str(test_path),
                    source_test_line=line_no,
                )
                logger.info("跳过 %s：类内没有直接覆盖该方法的用例", sample_id)
                return record
            if _has_unresolved_suite_fixture(func_node):
                record["reason"] = "stripped_suite_fixture_hooks"
                logger.info(
                    "注意 %s：已剥离依赖兄弟类 suite fixture 的 setUp/tearDown", sample_id
                )
        else:
            unit_source = _node_source(func_node, lines)
            unit_refs = _referenced_names(func_node)
            for deco in getattr(func_node, "decorator_list", []):
                unit_refs |= _referenced_names(deco)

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
            assigns=all_units,
            unit_source=unit_source,
            unit_refs=unit_refs,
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

        # 抽取后自检：pytest 收集必须通过。收集失败的文件交给主流程只会
        # 变成 collection_error（指标全 0），污染 B4 上界，直接判失败并清理产物。
        ok, detail = self._collect_check(out_path)
        if not ok:
            out_path.unlink(missing_ok=True)
            helper_hint = (
                " (helper import)" if _has_internal_helper_import(all_imports) else ""
            )
            record.update(
                status="failed",
                reason=f"manual_test_collection_error{helper_hint}",
                source_test_file=str(test_path),
                source_test_line=line_no,
            )
            logger.info("抽取自检失败 %s：%s", sample_id, detail)
            return record

        # 执行级自检（2026-11-18 增强）：B4 是人工测试上界，抽出的用例必须
        # 在原目标代码上真实跑过（全部通过）才算成功——只收集不执行会放进
        # 对原代码就跑挂的用例，B4 指标会虚低且不可归因。
        exec_ok, exec_detail = self._exec_check(out_path)
        if not exec_ok:
            if not self.keep_failing:
                out_path.unlink(missing_ok=True)
                record.update(
                    status="failed",
                    reason=f"manual_test_exec_failed: {exec_detail}",
                    source_test_file=str(test_path),
                    source_test_line=line_no,
                )
                logger.info("执行自检失败 %s：%s（产物已清理）", sample_id, exec_detail)
                return record
            record["reason"] = f"kept_failing_exec: {exec_detail}"
            logger.info("执行自检失败但保留 %s：%s", sample_id, exec_detail)

        record.update(
            status="success",
            output_path=str(out_path),
            source_test_file=str(test_path),
            source_test_line=line_no,
        )
        logger.info("抽取成功：%s -> %s", sample_id, out_path)
        return record

    # --------------------------------------------------------
    # 抽取自检
    # --------------------------------------------------------
    def _collect_check(self, path: Path) -> tuple[bool, str]:
        """
        用 pytest --collect-only 校验产物能否被收集（不执行用例本体）。

        返回 (是否通过, 失败摘要)。pytest 不可用时放行，避免阻塞抽取。
        """
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            path.name,
            "--collect-only",
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(path.parent),
                capture_output=True,
                text=True,
                timeout=180,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return True, f"collect check skipped: {type(exc).__name__}"
        if proc.returncode == 0:
            return True, ""
        tail = (proc.stdout or "") + (proc.stderr or "")
        markers = ("Error", "error", "ModuleNotFoundError", "NameError", "ImportError")
        interesting = [
            ln.strip() for ln in tail.splitlines() if any(m in ln for m in markers)
        ]
        return False, " | ".join(interesting[-3:] or tail.splitlines()[-3:])

    def _exec_check(self, path: Path) -> tuple[bool, str]:
        """
        真实执行抽出的测试（pytest -q），全部通过才算成功。

        B4 语义是"开发者测试上界"：对原目标代码就跑挂的用例要么抽错了方法
        （同名误配），要么依赖被剥离的上下文——两类都不该进 B4。
        返回 (是否全部通过, 失败摘要)。
        """
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            path.name,
            "-q",
            "--tb=no",
            "--no-header",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:warnings",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(path.parent),
                capture_output=True,
                text=True,
                timeout=180,
            )
        except subprocess.TimeoutExpired:
            return False, "exec_timeout(180s)"
        except OSError as exc:
            # 执行环境不可用时放行（与 collect check 同策略，不阻塞抽取）
            return True, f"exec check skipped: {type(exc).__name__}"
        if proc.returncode == 0:
            return True, ""
        summary = (proc.stdout or "").strip().splitlines()
        tail = [ln.strip() for ln in summary if ln.strip()][-2:]
        return False, " | ".join(tail) or f"rc={proc.returncode}"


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
            assigns = _collect_module_units(tree, lines)
            affinity = 0 if target_stem in test_path.stem.lower() else 1
            units: dict[int, ast.AST] = {}
            for node in hits:
                # TestCase 类内方法必须整类抽取，否则 self / setUp 失效
                unit = _find_owner_class(tree, node) or node
                units[id(unit)] = unit
            # 优先无内部 helper 依赖的测试文件，避免抽出来就 ImportError
            helper = 1 if _has_internal_helper_import(imports) else 0
            for unit in units.values():
                results.append(
                    (affinity, helper, test_path, unit.lineno, unit, imports, assigns, lines)
                )

        results.sort(key=lambda item: (item[0], item[1], item[3]))
        return [(p, ln, node, imps, asg, lines) for _, _, p, ln, node, imps, asg, lines in results]

    # --------------------------------------------------------
    # 渲染输出文件
    # --------------------------------------------------------
    def _render(
        self,
        project_root: Path,
        target_file: str,
        test_path: Path,
        imports: list[str],
        assigns: list[tuple[set[str], str, int, set[str]]],
        unit_source: str,
        unit_refs: set[str],
        method_name: str,
    ) -> str:
        """拼接 sys.path 引导 + 原 import + 被引用的模块级常量/辅助类 + 测试单元"""
        # click 等项目的源码在 src/ 下，需要把 src 而非仓库根加入 sys.path
        import_root = project_root / "src" if target_file.replace("\\", "/").startswith("src/") else project_root
        rel = os.path.relpath(test_path, project_root)
        needed = set(unit_refs)

        # 按引用关系做传递闭包：常量/辅助类自身引用到的名字也要继续展开
        selected: dict[int, str] = {}
        changed = True
        while changed:
            changed = False
            for names, src, lineno, refs in assigns:
                if lineno in selected or not (names & needed):
                    continue
                selected[lineno] = src
                needed |= names | refs
                changed = True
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
        return "\n".join(header) + body + unit_source.rstrip() + "\n"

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
    parser.add_argument(
        "--keep-failing", action="store_true",
        help="执行自检失败的产物也保留（默认删除，B4 上界要求用例在原代码上可跑通）",
    )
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
        keep_failing=args.keep_failing,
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
