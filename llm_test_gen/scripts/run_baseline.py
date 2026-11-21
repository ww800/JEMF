#!/usr/bin/env python3
"""
B5 / B6 基线运行入口（步骤24 交付物）
=====================================
用法:
    python scripts/run_baseline.py --config B5 --target-file path/to/module.py --method func_name
    python scripts/run_baseline.py --config B6 --target-file path/to/module.py --method Class.method

- B5：仅执行反馈闭环（core/execution_loop.py）
- B6：仅变异反馈闭环（core/mutation_loop.py）

结果通过 core/recorder 落盘到 outputs/runs/{run_id}/，
并在 .done 中标记完成，重复执行时自动跳过（断点续跑）。
"""

from __future__ import annotations

import argparse
import ast
import builtins
import re
import sys
import textwrap
from pathlib import Path

# 允许从项目根目录直接运行
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.config import get_settings
from config.profiles import get_profile
from core.mutation_loop import MutationLoop
from core.execution_loop import ExecutionLoop
from core.recorder import Recorder
from models.record import RunRecord, SampleRecord
from modules.complexity_calculator import ComplexityCalculator
from modules.llm_client import get_llm_client
from modules.mutation_tester import MutationTester
from modules.mutator import Mutator
from modules.prompt_builder import PromptBuilder
from utils.helpers import extract_code_block, safe_filename, timestamp
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 源码定位
# ============================================================
def _detect_project_root(target_file: Path) -> Path:
    """向上回溯到不含 __init__.py 的目录，作为被测项目的 import 根目录"""
    current = target_file.parent.resolve()
    while (current / "__init__.py").exists() and current.parent != current:
        current = current.parent
    return current


def _detect_project_name(target_file: Path) -> str:
    """
    识别项目名（用于 B4 人工测试目录 data/manual_tests/<project>/）。

    优先取 `data/projects/<项目>-<版本>/` 中的项目名并去掉版本后缀；
    不在 projects 目录下时退回被测文件的上一级目录名。
    """
    parts = target_file.resolve().parts
    if "projects" in parts:
        idx = len(parts) - 1 - parts[::-1].index("projects")
        if idx + 1 < len(parts):
            raw = parts[idx + 1]
            head, sep, tail = raw.rpartition("-")
            if sep and tail[:1].isdigit():
                return head
            return raw
    return target_file.parent.name


def extract_method_source(
    target_file: Path, method: str
) -> tuple[str, SampleRecord]:
    """
    从目标文件提取被测方法源码并构造 SampleRecord。

    参数:
        target_file: 被测 Python 文件
        method: 方法名，支持 "Class.method" 或 "method"

    返回:
        (方法源码, SampleRecord)
    """
    source = target_file.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)
    parts = method.split(".", 1)
    wanted_class = parts[0] if len(parts) == 2 else None
    wanted_method = parts[-1]

    found = None
    class_name = None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != wanted_method:
            continue
        # 若指定了类名，必须匹配所在类
        if wanted_class:
            parent_classes = [
                c.name for c in ast.walk(tree)
                if isinstance(c, ast.ClassDef) and node in c.body
            ]
            if wanted_class not in parent_classes:
                continue
            class_name = wanted_class
        else:
            for c in ast.walk(tree):
                if isinstance(c, ast.ClassDef) and node in c.body:
                    class_name = c.name
                    break
        found = node
        break

    if found is None:
        raise ValueError(f"未在 {target_file} 中找到方法: {method}")

    start = min(
        [found.lineno] + [d.lineno for d in getattr(found, "decorator_list", [])]
    )
    end = getattr(found, "end_lineno", found.lineno)
    # 类方法在源码中带缩进，直接拼到模块顶层会 unexpected indent。
    # dedent 去掉公共缩进后再拼 import header（header 自身无缩进），
    # 保证方法体相对缩进不变、整段源码可 ast.parse。
    method_source = textwrap.dedent("\n".join(lines[start - 1:end]))

    try:
        complexity = ComplexityCalculator(method_source).calculate()
        cc = complexity.cyclomatic_complexity
        level = complexity.complexity_level
        ftype = complexity.function_type
    except Exception:
        cc, level, ftype = 1, "简单", "其他"

    sample_id = safe_filename(f"{target_file.stem}::{class_name}.{found.name}" if class_name else f"{target_file.stem}::{found.name}")
    sample = SampleRecord(
        sample_id=sample_id,
        project=_detect_project_name(target_file),
        commit="local",
        file=str(target_file.resolve()),
        class_name=class_name,
        method_name=found.name,
        loc=end - start + 1,
        cyclomatic_complexity=cc,
        complexity_level=level,
        function_type=ftype,
    )

    # 补入模块级 import：方法体与装饰器（如 @recurse(sql.Over)）常引用模块内符号，
    # 仅拼接方法本身会导致 NameError（收集阶段直接报错），进而无法执行任何用例
    future_imports: list[str] = []
    other_imports: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        segment = ast.get_source_segment(source, node)
        if not segment:
            continue
        # from __future__ 必须位于文件最顶部，单独摘出置前，
        # 否则拼上 bootstrap/import 头后整文件 SyntaxError → 收集失败
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            future_imports.append(segment)
        else:
            other_imports.append(segment)
    header_imports = other_imports
    code_context = method_source
    if future_imports or header_imports:
        # 首行把项目根目录加入 sys.path：拼接后的临时文件位于 outputs/，
        # 默认无法 import 被测项目（如 sqlparse），会导致收集阶段 ModuleNotFoundError
        project_root = _detect_project_root(target_file)
        bootstrap = (
            "import sys as _jemf_sys; "
            f"_jemf_sys.path.insert(0, r'{project_root}') "
            f"if r'{project_root}' not in _jemf_sys.path else None"
        )
        header_lines = [*future_imports, bootstrap]
        # 补充顶层包 import：生成用例常直接写 sqlparse.xxx / click.xxx
        top_package = _detect_top_package(target_file, project_root)
        if top_package:
            header_lines.append(f"import {top_package}")
        header_lines.extend(header_imports)
        # 相对导入在 outputs/ 独立临时文件里必然 ModuleNotFoundError
        # （相对的是 llm_test_gen.outputs 而非被测包），按被测模块限定名
        # 改写为绝对导入，见 _absolutize_relative_import_lines。
        module_qualname = _module_qualname(target_file, project_root)
        header_lines = _absolutize_relative_import_lines(header_lines, module_qualname)
        # 补齐同模块依赖：单方法拼接时 unique_justseen/_zip_equal 等符号
        # 否则会在方法体执行时 NameError，全部用例变成不可执行
        dependencies = _referenced_module_dependencies(tree, found, found.name)
        if dependencies and module_qualname:
            header_lines.append(
                f"from {module_qualname} import {', '.join(dependencies)}"
            )
        code_context = "\n".join(header_lines) + "\n\n" + method_source

    # 方法级样本的绑定问题：
    # 拼出来的被测副本里只有"方法"这个自由函数，没有它所属的类。测试若写
    # `ParseResults([...]).deepcopy()`，用的是真实类的方法 → 覆盖率只统计到
    # def 行（实测 SC 恒为 0.06），而写 `deepcopy(obj)` 的测试才能测到副本，
    # 同一批数据的口径随 LLM 写法漂移。
    # 这里补一个"真实类的子类"把方法绑回去：两种调用方式都落到插桩副本。
    if class_name:
        qualname = _module_qualname(target_file, _detect_project_root(target_file))
        if qualname:
            real_alias = f"_JemfReal{class_name}"
            code_context += (
                f"\n\nfrom {qualname} import {class_name} as {real_alias}\n\n"
                f"class {class_name}({real_alias}):\n"
                f"    {found.name} = {found.name}\n"
            )
        else:
            logger.debug("未解析出模块限定名，跳过类绑定: %s", target_file)
    return code_context, sample


def _absolutize_relative_import_lines(
    header_lines: list[str], module_qualname: str
) -> list[str]:
    """
    把头部的相对导入（如 from ._compat import isatty）改写为绝对导入。

    方法级拼接会把被测模块的模块级 import 原样拷进 outputs/ 下的独立临时
    文件，相对导入在该文件里指向 llm_test_gen.outputs.* 而非被测包，
    pytest 收集阶段整文件报错 → ER=0/MS=0 的口径分裂。按被测模块限定名
    （如 click.termui）换算：level=L → 去掉限定名末 L 段得到基准包
    （click.termui 的 from .x import y → from click.x import y）。
    无法换算（超出包根/无限定名）时保留原行。
    """
    if not module_qualname:
        return header_lines
    pkg_parts = module_qualname.split(".")
    pattern = re.compile(r"^(\s*from\s+)(\.{1,})([\w\.]*)\s*(import\b.*)$")
    out: list[str] = []
    for chunk in header_lines:
        # 元素可能是多行文本（如 from .util import (\n    a,\n    b,\n)），
        # 必须按物理行拆分后逐行匹配，否则 $ 锚定失败整段漏改写
        for line in chunk.split("\n"):
            m = pattern.match(line)
            if not m:
                out.append(line)
                continue
            level = len(m.group(2))
            keep = len(pkg_parts) - level
            if keep < 0:
                out.append(line)
                continue
            base = ".".join(pkg_parts[:keep])
            module = m.group(3)
            new_mod = f"{base}.{module}" if module else base
            out.append(f"{m.group(1)}{new_mod} {m.group(4)}")
    return out


def _detect_top_package(target_file: Path, project_root: Path) -> str:
    """返回被测文件所属顶层包名（如 sqlparse），无法判定时返回空串"""
    try:
        parts = target_file.resolve().relative_to(project_root).parts
    except ValueError:
        return ""
    if len(parts) < 2:
        return ""
    name = parts[0]
    if not name.isidentifier():
        return ""
    return name


def _module_qualname(target_file: Path, project_root: Path) -> str:
    """把被测文件路径换算成可 import 的模块名（如 more_itertools.recipes）"""
    try:
        rel = target_file.resolve().relative_to(project_root.resolve())
    except ValueError:
        return ""
    parts = list(rel.parts)
    if not parts:
        return ""
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = Path(parts[-1]).stem
    if not parts or not all(part.isidentifier() for part in parts):
        return ""
    return ".".join(parts)


def _referenced_module_dependencies(
    tree: ast.Module, function_node: ast.AST, function_name: str
) -> list[str]:
    """
    找出被测方法引用、但方法体内未定义的同模块顶层符号。

    生成测试若只拼接单个方法，`unique()` 依赖的 `unique_justseen()`、
    `grouper()` 依赖的 `_zip_equal()` 会直接 NameError，导致用例全部不可执行。
    这里只返回需要从原模块导入的依赖名，不复制依赖源码：
    - 依赖仍由项目原模块提供，语义与被测版本一致；
    - 变异体只作用于被测方法本身，不会把依赖函数的变异也算进 MS 分母。
    """
    imported_names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.asname or alias.name)

    module_names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            module_names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    module_names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            module_names.add(node.target.id)

    local_names: set[str] = set()
    loaded_names: set[str] = set()
    for node in ast.walk(function_node):
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                loaded_names.add(node.id)
            else:
                local_names.add(node.id)
        elif isinstance(node, ast.arg):
            local_names.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node is not function_node:
                local_names.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local_names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            local_names.update(node.names)

    builtin_names = set(dir(builtins))
    missing = (
        loaded_names
        - local_names
        - imported_names
        - builtin_names
        - {function_name}
    ) & module_names
    return sorted(missing)


def extract_module_source(
    target_file: Path, method_name: str
) -> tuple[str, tuple[int, int] | None]:
    """
    返回（带 sys.path 引导的整模块源码, 目标方法在其中的行号区间）。

    供 B3（Pynguin）使用：Pynguin 以模块为单位分析，只喂单个方法会因缺少
    同模块依赖而无法生成有效测试。这里保留整模块，再通过行区间把覆盖率
    与变异统计收敛回目标方法，保证与其它组同口径。

    bootstrap 行插在 `from __future__` 之后，避免触发
    "future imports must occur at the beginning of the file"。
    """
    source = target_file.read_text(encoding="utf-8")
    project_root = _detect_project_root(target_file)
    import_root = project_root
    if target_file.resolve().is_relative_to(project_root / "src"):
        import_root = project_root / "src"
    bootstrap = (
        "import sys as _jemf_sys; "
        f"_jemf_sys.path.insert(0, r'{import_root}') "
        f"if r'{import_root}' not in _jemf_sys.path else None"
    )

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source, None

    insert_after = 0
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            insert_after = max(insert_after, node.end_lineno or node.lineno)

    lines = source.splitlines(keepends=True)
    lines.insert(insert_after, bootstrap + "\n")
    code = "".join(lines).strip()

    # strip 会改变行号，必须基于最终代码重新定位方法区间
    try:
        final_tree = ast.parse(code)
    except SyntaxError:
        return code, None
    for node in ast.walk(final_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
            return code, (node.lineno, node.end_lineno or node.lineno)
    return code, None


# ============================================================
# 2. 初始测试代码
# ============================================================
def load_or_generate_test_code(target_code: str, test_file: Path | None) -> str:
    """读取已有测试文件，或调用 LLM 生成初始测试代码"""
    if test_file is not None:
        return test_file.read_text(encoding="utf-8")

    prompt = PromptBuilder().build_base_prompt(target_code)
    response = get_llm_client().generate_text(prompt)
    code = extract_code_block(response.text)
    if not code.strip():
        raise RuntimeError("LLM 未返回可用测试代码")
    return code


# ============================================================
# 3. 主流程
# ============================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="B5/B6 基线运行入口")
    parser.add_argument("--config", choices=["B5", "B6"], required=True, help="实验配置")
    parser.add_argument("--target-file", required=True, help="被测 Python 文件")
    parser.add_argument("--method", required=True, help="被测方法名（支持 Class.method）")
    parser.add_argument("--seed", type=int, default=None, help="随机种子，默认取配置首个种子")
    parser.add_argument("--test-file", default=None, help="初始测试代码文件（不传则由 LLM 生成）")
    parser.add_argument("--run-id", default=None, help="自定义 run_id（默认 日期_配置名_种子）")
    parser.add_argument("--force", action="store_true", help="已完成时强制重跑")
    args = parser.parse_args()

    settings = get_settings()
    target_file = Path(args.target_file)
    if not target_file.exists():
        print(f"目标文件不存在: {target_file}")
        return 2

    seed = args.seed if args.seed is not None else settings.iteration.random_seeds[0]
    target_code, sample = extract_method_source(target_file, args.method)

    recorder = Recorder()
    run_id = args.run_id or recorder.build_run_id(
        args.config,
        seed,
        model_name=(
            settings.model.model_name
            if get_profile(args.config).source == "llm"
            else None
        ),
    )
    recorder.ensure_run(run_id)

    # 断点续跑判断
    if recorder.is_done(run_id, sample.sample_id, args.config) and not args.force:
        print(f"已完成，跳过（run_id={run_id}, sample={sample.sample_id}）。使用 --force 强制重跑。")
        return 0

    print(f"配置={args.config} run_id={run_id} sample={sample.sample_id}")
    print(f"复杂度={sample.cyclomatic_complexity}({sample.complexity_level}) LOC={sample.loc}")

    initial_test_code = load_or_generate_test_code(
        target_code, Path(args.test_file) if args.test_file else None
    )

    started_at = timestamp("%Y-%m-%dT%H:%M:%S")
    if args.config == "B5":
        loop = ExecutionLoop(
            target_code=target_code,
            sample=sample,
            config_name="B5",
            seed=seed,
            recorder=recorder,
            run_id=run_id,
        )
        result = loop.run(initial_test_code)

        # B5 只跑执行反馈，最终按需额外评估一次变异得分（仅用于报告）
        # 测试未全部通过时 MS 无意义（失败断言会杀死所有变异体），直接记 0
        try:
            from core.test_runner import TestRunner
            check = TestRunner().run_target_code(result["best_test_code"], target_code)
            if check.get("passed", False):
                summary = MutationTester().run(
                    target_code, result["best_test_code"],
                    Mutator().generate_mutants(target_code), seed=seed,
                )
                result["final_metrics"]["mutation_score"] = round(summary.mutation_score / 100.0, 4)
                result["final_metrics"]["mutation_score_percent"] = summary.mutation_score
            else:
                result["final_metrics"]["mutation_score_percent"] = 0.0
        except Exception as e:
            logger.warning("B5 变异得分评估失败: %s", e)
            result["final_metrics"]["mutation_score_percent"] = 0.0
    else:
        loop = MutationLoop(
            target_code=target_code,
            sample=sample,
            config_name="B6",
            seed=seed,
            recorder=recorder,
            run_id=run_id,
        )
        result = loop.run(initial_test_code)

    # 落盘 RunRecord + 完成标记
    rounds = recorder.load_round_records(run_id)
    run_record = RunRecord(
        run_id=run_id,
        sample=sample,
        config_name=args.config,
        rounds=rounds,
        final_metrics=result["final_metrics"],
        started_at=started_at,
        finished_at=timestamp("%Y-%m-%dT%H:%M:%S"),
        status=result["status"],
        model_name=(
            settings.model.model_name
            if get_profile(args.config).source == "llm"
            else ""
        ),
    )
    recorder.save_run_record(run_record)
    recorder.mark_done(run_id, sample.sample_id, args.config)

    # 打印指标
    fm = result["final_metrics"]
    print("\n===== 最终指标 =====")
    print(f"配置:         {args.config}")
    print(f"运行:         {run_id}")
    print(f"状态:         {result['status']}（{result['stopped_reason']}）")
    print(f"轮次:         {result['rounds']}")
    print(f"语句覆盖率:   {fm.get('statement_coverage', 0.0):.1%}")
    print(f"分支覆盖率:   {fm.get('branch_coverage', 0.0):.1%}")
    print(f"可执行率:     {fm.get('executable_rate', 0.0):.1%}")
    print(f"变异得分:     {fm.get('mutation_score_percent', 0.0):.1f}%")
    print(f"Token 消耗:   {result['token_usage']['total_tokens']}")
    print(f"Prompt 版本:  {result['prompt_version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
