"""
执行反馈模块（步骤16 + 步骤17）
=====================================
执行反馈 + coverage 覆盖率统计的一体化模块，包含两个子组件：

1. ExecutionFeedbackGenerator（步骤16）
   - 编排 ErrorParser（步骤15）和 FeedbackBuilder（步骤12）
   - 自动将 pytest 失败信息拼接为标准化修复反馈
   - 支持基础版/扩充版切换，批量按严重程度排序

2. CoverageAnalyzer（步骤17）
   - 集成 coverage.py（命令行已装 pytest-cov，这里走 API）
   - 统计行覆盖率与分支覆盖率
   - 结合 BranchExtractor（步骤10）将未覆盖行映射到业务分支
   - 输出直接兼容 FeedbackBuilder.build_coverage_prompt()

两个组件的输出均为步骤26主流程状态机消费，
分别对应"测试执行失败修复"和"覆盖率补足"两条路由。
"""

import ast
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

try:
    import coverage as _coverage_mod  # 重命名避免和 Python 内置 name 冲突
except ImportError:
    _coverage_mod = None  # 未安装时延迟报错（analyze() 调用时抛 ImportError）

from config.template_config import get_template_config
from core.code_sanitize import import_roots as _import_roots
from core.code_sanitize import plain_import_aliases as _plain_import_aliases
from core.code_sanitize import split_future_imports as _split_future_imports
from core.subprocess_tree import run_capture as _run_capture
from models.context import BranchInfo
from models.result import (
    BranchCoverageInfo,
    CoverageAnalysisResult,
    ErrorParseResult,
    ExecutionFeedbackResult,
)
from modules.branch_extractor import BranchExtractor
from modules.error_parser import ErrorParser
from modules.feedback_builder import FeedbackBuilder

logger = logging.getLogger(__name__)

# 覆盖率执行超时（秒）。生成的测试可能死循环（如 pyparsing 的 indentedBlock
# 在异常 indent 栈上无限回溯），同进程 pytest 一旦卡住会拖死整批实验，
# 因此统一放到子进程里跑并硬性超时。
COVERAGE_TIMEOUT_SECONDS = int(os.environ.get("JEMF_COVERAGE_TIMEOUT", "180"))


class CoverageTimeoutError(RuntimeError):
    """覆盖率执行超时（生成的测试死循环/阻塞）"""


class ExecutionFeedbackGenerator:
    """
    执行反馈生成器（步骤16）。

    核心定位：步骤15(ErrorParser) 和步骤12(FeedbackBuilder) 的编排层。
    - 输入：test_runner 返回的 failures 字典列表
    - 输出：ExecutionFeedbackResult（含 feedback_text + 错误码 + 分级 + 模式）

    使用示例：

    ```python
    from modules.executor import ExecutionFeedbackGenerator

    gen = ExecutionFeedbackGenerator()  # 默认从 template_config.enable_error_code_routing 读取模式

    result = gen.generate_single(
        failure_info={"error_type": "AssertionError", "error_message": "assert 2.0==4",
                      "test_name": "test_divide", "line": 2,
                      "traceback_snippet": "assert 2.0 == 4\nAssertionError"},
        target_code=target_code_str,
        test_code=current_test_code_str,
        round_num=1,
    )

    result.feedback_text  # 修复 prompt（扩充版含错误码+分级）
    result.severity       # "轻微" / "严重" / "致命"
    result.mode           # "extended" / "basic"
    ```
    """

    # 严重程度排序权重（越小越先出）
    _SEVERITY_ORDER: dict[str, int] = {"致命": 0, "严重": 1, "轻微": 2}

    def __init__(self, enable_extended: bool | None = None) -> None:
        """
        初始化执行反馈生成器。

        参数:
            enable_extended: True=扩充版, False=基础版, None=从 template_config 读取
                （具体读取 template_config.enable_error_code_routing 开关，
                因为该开关本质上控制结构化反馈是否启用）
        """
        self.config = get_template_config()
        self.fb = FeedbackBuilder()
        if enable_extended is not None:
            self._extended: bool = enable_extended
        else:
            self._extended = self.config.enable_error_code_routing
        logger.info(
            "ExecutionFeedbackGenerator 初始化, 模式=%s",
            "扩充版" if self._extended else "基础版",
        )

    # --------------------------------------------------------
    # 公开 API
    # --------------------------------------------------------
    def generate_single(
        self,
        failure_info: dict,
        target_code: str,
        test_code: str,
        round_num: int = 1,
    ) -> ExecutionFeedbackResult:
        """
        为单个 pytest 报错生成标准化修复反馈。

        处理流程：
        1. 调用步骤15的 ErrorParser.parse() 解析 failure_info
        2. 根据当前模式选择基础版 or 扩充版生成
        3. 封装为 ExecutionFeedbackResult 返回

        参数:
            failure_info: 字典，通常来自 TestRunner.result["failures"][i]，
                支持键：error_type / error_message / test_name / line / traceback_snippet
            target_code: 被测源代码（扩充版嵌入上下文）
            test_code: 当前测试代码（扩充版嵌入上下文）
            round_num: 当前修复轮次

        返回:
            ExecutionFeedbackResult Pydantic 模型
        """
        # 1. 调用步骤15的 ErrorParser 解析
        parsed: ErrorParseResult = ErrorParser.parse(failure_info)

        # 2. 根据模式生成反馈文本
        if self._extended:
            feedback_text = self._generate_extended(parsed, target_code, test_code, round_num)
        else:
            feedback_text = self._generate_basic(parsed)

        return ExecutionFeedbackResult(
            feedback_text=feedback_text,
            error_code=parsed.error_code,
            severity=parsed.severity,
            line_number=parsed.line_number,
            mode="extended" if self._extended else "basic",
            parsed_error=parsed,
        )

    def generate_batch(
        self,
        failures: list[dict],
        target_code: str,
        test_code: str,
        round_num: int = 1,
    ) -> list[ExecutionFeedbackResult]:
        """
        批量生成反馈。

        扩充版：每个 failure 独立生成一条结果，按严重程度排序（致命→严重→轻微）；
        基础版：所有 failure 合并为一条汇总反馈，返回第一条的 error_code/severity 作为代表。

        参数:
            failures: pytest failure 字典列表（来自 TestRunner 的 failures）
            target_code: 被测源代码
            test_code: 当前测试代码
            round_num: 当前修复轮次

        返回:
            ExecutionFeedbackResult 列表（扩充版通常多条，基础版固定一条）
        """
        if not failures:
            return []

        if self._extended:
            # 扩充版：逐个生成，按严重程度排序
            results: list[ExecutionFeedbackResult] = []
            for f in failures:
                results.append(
                    self.generate_single(f, target_code, test_code, round_num)
                )
            results.sort(
                key=lambda r: self._SEVERITY_ORDER.get(r.severity, 99)
            )
            return results

        # 基础版：合并为一条汇总反馈
        parsed_list = ErrorParser.parse_batch(failures)
        summary_lines: list[str] = [f"共 {len(failures)} 个测试失败："]
        for i, parsed in enumerate(parsed_list, 1):
            line_part = f"line {parsed.line_number}" if parsed.line_number else "line ?"
            msg_part = parsed.error_message[:80]
            summary_lines.append(
                f"  {i}. [{parsed.error_code}] {parsed.error_type} "
                f"at {line_part}: {msg_part}"
            )
        feedback_text = "\n".join(summary_lines)

        return [
            ExecutionFeedbackResult(
                feedback_text=feedback_text,
                error_code=parsed_list[0].error_code,
                severity=parsed_list[0].severity,
                mode="basic",
            )
        ]

    def set_mode(self, extended: bool) -> None:
        """
        运行时切换基础版/扩充版。

        切换对当前实例立即生效，不影响 config 单例（配置仍是配置，
        实例选择哪个模式是实例态）。

        参数:
            extended: True=扩充版, False=基础版
        """
        self._extended = extended
        logger.info("执行反馈模式切换为: %s", "扩充版" if extended else "基础版")

    # --------------------------------------------------------
    # 内部：基础版反馈（精简）
    # --------------------------------------------------------
    def _generate_basic(self, parsed: ErrorParseResult) -> str:
        """
        基础版：精简反馈，只含错误类型+消息+行号。

        适合纯 LLM 基线对比（步骤26路由的 baseline 分支）。
        """
        lines: list[str] = [
            "测试执行失败。",
            f"错误类型：{parsed.error_type}",
            f"错误消息：{parsed.error_message}",
        ]
        if parsed.line_number:
            lines.append(f"失败行号：第 {parsed.line_number} 行")
        if parsed.test_name:
            lines.append(f"失败用例：{parsed.test_name}")
        lines.append("请根据以上信息修复测试代码。")
        return "\n".join(lines)

    # --------------------------------------------------------
    # 内部：扩充版反馈（调用 FeedbackBuilder.build_fix_prompt）
    # --------------------------------------------------------
    def _generate_extended(
        self,
        parsed: ErrorParseResult,
        target_code: str,
        test_code: str,
        round_num: int,
    ) -> str:
        """
        扩充版：调用步骤12的 FeedbackBuilder.build_fix_prompt()，
        附加错误码+分级标注+行号锚定+修复约束+轮次标记。

        在 build_fix_prompt 输出前追加分级 header，
        为步骤26主流程状态机提供路由决策依据。
        """
        # 构造 FeedbackBuilder 需要的 error_info 字典
        error_info: dict = {
            "error_type": parsed.error_type,
            "error_message": parsed.error_message,
            "line": parsed.line_number,
            "traceback_snippet": parsed.traceback_snippet or "",
            "test_name": parsed.test_name or "",
        }
        prompt = self.fb.build_fix_prompt(
            test_code=test_code,
            error_info=error_info,
            target_code=target_code,
            round_num=round_num,
        )

        # 在 build_fix_prompt 输出前附加分级 header（步骤15的分级结果）
        header = (
            f"[错误分级] {parsed.severity} | "
            f"错误码: {parsed.error_code} | "
            f"行号: {parsed.line_number or '未知'}\n\n"
        )
        return header + prompt


# ============================================================
# 步骤17：覆盖率分析器
# ============================================================
def _module_level_names(target_file: str) -> set[str]:
    """
    读取被测临时模块，返回其模块级定义名（函数 / 类 / 赋值变量）。

    用于在生成测试文件里只 import 目标模块真正提供的名字：
    生成代码中的 set()/list()/len() 属于内置函数，导入会直接 ImportError。
    """
    try:
        tree = ast.parse(Path(target_file).read_text(encoding="utf-8"))
    except (SyntaxError, OSError):
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def executable_line_numbers(
    code: str, line_range: tuple[int, int] | None = None
) -> set[int]:
    """
    返回被测代码的可执行行号集合。

    统计口径（八组配置统一）：
    - 剔除空行、注释行；
    - 剔除 import / from 语句（为方法可执行补入的头文件，不属于被测逻辑）；
    - 剔除模块／函数／类的 docstring 文本行（coverage 不把文档字符串计入语句）。
    只保留真正的语句行，避免 import 与 docstring 稀释语句覆盖率 SC。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()

    docstring_lines: set[int] = set()
    import_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            start = node.lineno
            end = getattr(node, "end_lineno", start) or start
            import_lines.update(range(start, end + 1))
            continue
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            start = first.lineno
            end = getattr(first, "end_lineno", start) or start
            docstring_lines.update(range(start, end + 1))

    valid: set[int] = set()
    for index, line in enumerate(code.split("\n"), 1):
        stripped = line.strip()
        if index in docstring_lines or index in import_lines:
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(("import ", "from ")):
            continue
        valid.add(index)
    if line_range is not None:
        lo, hi = line_range
        valid = {n for n in valid if lo <= n <= hi}
    return valid


def _strip_real_module_target_imports(
    test_code: str, defined: set[str], target_name: str
) -> str:
    """
    剥离生成测试代码里"从真实项目模块 import 被测符号"的语句。

    实现统一收敛到 core.code_sanitize，避免执行器/覆盖率分析器/变异测试
    三处逻辑漂移（详见该模块文档）。
    """
    from core.code_sanitize import strip_real_module_target_imports

    return strip_real_module_target_imports(test_code, defined, target_name)


# coverage.py 依赖进程全局 sys.settrace 与共享数据文件，且 analyze 内部会 os.chdir；
# 多线程并发调用会让 tracer / 数据文件 / cwd 互相踩踏（实测 SC/BC 变 0）。
# 用类级锁串行化整个覆盖率采集；LLM 调用仍在线程池并发，不受影响。
_COVERAGE_LOCK = threading.RLock()


def _serialized_coverage(func):
    from functools import wraps

    @wraps(func)
    def wrapper(*args, **kwargs):
        with _COVERAGE_LOCK:
            return func(*args, **kwargs)

    return wrapper


class CoverageAnalyzer:
    """
    覆盖率统计与分支定位器（步骤17）。

    集成 coverage.py API（不是命令行）统计被测代码的行覆盖率，
    结合步骤10 BranchExtractor 的结果计算分支覆盖率，
    并将未覆盖行号映射到具体的业务分支（if/elif/for/while/try/except）。

    输出直接兼容步骤12的 FeedbackBuilder.build_coverage_prompt()
    （签名需要 uncovered_lines + uncovered_branches 两个列表）。

    使用示例：

    ```python
    from modules.executor import CoverageAnalyzer

    analyzer = CoverageAnalyzer()
    result = analyzer.analyze(
        target_code="def divide(a, b): ...",
        test_code="def test_divide(): assert divide(4,2) == 2.0",
    )

    result.line_coverage_rate      # 0.6
    result.branch_coverage_rate    # 0.5
    result.uncovered_lines         # [3, 4]
    result.mapped_uncovered_branches  # [{"line": 3, "branch_type": "if", "condition": "b == 0"}]

    # 格式化后直接喂给步骤12
    fb.build_coverage_prompt(
        test_code=test_code,
        target_code=target_code,
        uncovered_lines=formatted["uncovered_lines"],
        uncovered_branches=formatted["uncovered_branches"],
        current_coverage=result.line_coverage_rate,
    )
    ```
    """

    def __init__(self) -> None:
        if _coverage_mod is None:
            raise ImportError(
                "coverage.py 未安装，请运行 `pip install coverage`。"
                " 项目 requirements.txt 已包含 coverage>=7.0.0。"
            )
        self.config = get_template_config()

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    @_serialized_coverage
    def analyze(
        self,
        target_code: str,
        test_code: str,
        line_range: tuple[int, int] | None = None,
    ) -> CoverageAnalysisResult:
        """
        核心方法：统计覆盖率并定位未覆盖分支。

        完整流程：
        1. 将 target_code 和 test_code 写入临时目录下的 .py 文件
        2. 用 coverage.py API 启动追踪，运行 pytest 执行测试
        3. 收集已执行的行号集合，与被测有效行对比得到未覆盖行
        4. 调用 BranchExtractor（步骤10）提取被测代码所有分支节点
        5. 将未覆盖行映射到具体分支，计算分支覆盖率
        6. 输出 CoverageAnalysisResult，含 mapped_uncovered_branches 字段
           直接兼容步骤12的 build_coverage_prompt(uncovered_branches=...)

        参数:
            target_code: 被测函数源码（含 def 行）
            test_code: 生成的测试代码（纯测试函数文本，含 import 则自动使用）

        返回:
            CoverageAnalysisResult Pydantic 模型

        异常:
            ImportError: coverage 未安装
            RuntimeError: pytest 执行异常 / 被测代码语法错误 / 临时文件写入失败
        """
        # 1. 创建临时目录，写入两个文件
        tmp_dir = tempfile.mkdtemp(prefix="cov_")
        # ⚠️ 关键：每次用唯一的文件名（用 tmp_dir 的随机后缀当模块名后缀）
        # 否则 Python sys.modules 会缓存同名模块，第二次 analyze() 时 pytest
        # 会报 "import file mismatch" 错误（之前的 test_target.py 还在缓存里）！
        unique_tag = os.path.basename(tmp_dir)  # 如 "cov_abc123def"
        target_file = os.path.join(tmp_dir, f"target_{unique_tag}.py")
        test_file = os.path.join(tmp_dir, f"test_{unique_tag}.py")

        # ⚠️ 关键：写入前 strip()，确保磁盘文件行号从 1 开始
        # 否则 target_code 有前导空行时，coverage 追踪的行号（磁盘行号）
        # 与内部计算用的 strip().split("\n") 行号会错位！
        target_code = target_code.strip()
        test_code = test_code.strip()

        # 覆盖异常也要在 finally 中清理临时目录
        try:
            with open(target_file, "w", encoding="utf-8") as f:
                f.write(target_code)
            with open(test_file, "w", encoding="utf-8") as f:
                f.write(self._prepare_test_code(test_code, target_file))

            return self._run_coverage_analysis(
                target_code, target_file, test_file, tmp_dir, line_range
            )
        finally:
            self._cleanup_tmp(tmp_dir)

    # --------------------------------------------------------
    # 与步骤12联动的便捷方法
    # --------------------------------------------------------
    @staticmethod
    def format_for_feedback(result: CoverageAnalysisResult) -> dict:
        """
        将 CoverageAnalysisResult 格式化为步骤12 build_coverage_prompt()
        可直接消费的参数格式。

        返回:
            dict: 含 uncovered_lines / uncovered_branches / 两个覆盖率
        """
        return {
            "uncovered_lines": result.uncovered_lines,
            "uncovered_branches": result.mapped_uncovered_branches,
            "line_coverage_rate": result.line_coverage_rate,
            "branch_coverage_rate": result.branch_coverage_rate,
        }

    # --------------------------------------------------------
    # 内部：临时测试代码准备（自动 import 被测模块）
    # --------------------------------------------------------
    @staticmethod
    def _prepare_test_code(test_code: str, target_file: str) -> str:
        """
        确保测试代码能正确 import 被测模块。

        策略：
        1. 先检查测试代码里是否已有 import target_name → 有就原样返回
        2. 没有的话，用 ast 提取测试代码里调用的函数名，构造 from target import func1, func2
        3. ast 解析失败 → 兜底 import target_name

        参数:
            test_code: 原始测试代码文本
            target_file: 被测模块临时文件完整路径

        返回:
            拼接了正确 import 语句的测试代码
        """
        target_name = Path(target_file).stem
        lines = test_code.strip().split("\n")

        # 已有 import 语句 → 不修改
        if any("import" in ln and target_name in ln for ln in lines):
            return test_code

        # 尝试从 AST 提取被测函数调用名
        try:
            tree = ast.parse(test_code)
            called_funcs: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    called_funcs.add(node.func.id)
            # 只显式导入被测模块真正定义的名字：生成代码里的 set()/list()/len()
            # 是内置函数，测试文件内的辅助函数也不在目标模块里，导入会直接 ImportError。
            defined = _module_level_names(target_file)
            named_funcs = sorted(called_funcs & defined)
            # 关键：剥离生成代码里"从真实项目模块 import 被测符号"的语句。
            # 插桩后被测代码改名成 target_xxx 存于临时目录，真实子模块路径不存在，
            # 这类 import 会在 pytest 收集阶段 ImportError → collection_error。
            # 被测符号由下面的 from target import ... 统一提供，无需真实模块 import。
            test_code = _strip_real_module_target_imports(test_code, defined, target_name)
            # 同时 import *：被测模块的模块级符号（如 sqlparse / T / recurse）
            # 常被生成用例直接引用，仅按调用名导入会导致 NameError
            import_line = f"from {target_name} import *  # noqa: F401,F403"
            if named_funcs:
                import_line = (
                    f"from {target_name} import {', '.join(named_funcs)}\n" + import_line
                )
            # 测试里若再次 import 真实模块（如 from more_itertools import unique），
            # 会把被测副本覆盖成原实现，覆盖率就只统计到 import 行。
            # 在测试代码末尾把被测符号重新绑定回被测副本。
            # 注意：不能把 `import pyparsing as pp` 整个别名重绑成被测副本——
            # 被测文件通常是包内单个子模块（pyparsing/results.py），重绑后
            # pp.Word / ppc.alphanums 之类全部消失，人工测试（B4）会直接
            # AttributeError。正确做法是保留包本体，只把目标符号逐个指向副本：
            # 既让覆盖率落在插桩副本上，又不破坏包的其余能力。
            restore = [f"import {target_name} as _jemf_cov_target"]
            for name in sorted(defined):
                restore.append(f"{name} = _jemf_cov_target.{name}")
            try:
                target_source = Path(target_file).read_text(encoding="utf-8")
                roots = _import_roots(target_source) | _import_roots(test_code)
                # 被测文件所在包的根名（pyparsing/helpers.py → pyparsing）：
                # 目标模块内部多用相对 import，_import_roots 看不到，必须补上，
                # 否则测试里的 `import pyparsing` 永远匹配不到、覆盖率恒为 0。
                pkg_root = Path(target_file).parent.name
                if pkg_root and pkg_root not in ("src", "lib", ""):
                    roots.add(pkg_root)
                names_repr = ", ".join(repr(n) for n in sorted(defined))
                for idx, (alias, module) in enumerate(_plain_import_aliases(test_code).items()):
                    if (
                        module.split(".")[0] in roots
                        and module.split(".")[0] not in sys.stdlib_module_names
                        and alias != "pytest"
                    ):
                        var = f"_jemf_mod_{idx}"
                        restore.extend(
                            [
                                f"{var} = __import__('sys').modules.get({module!r})",
                                f"if {var} is not None:",
                                f"    for _jemf_n in ({names_repr},):",
                                f"        if hasattr(_jemf_cov_target, _jemf_n):",
                                f"            setattr({var}, _jemf_n, getattr(_jemf_cov_target, _jemf_n))",
                            ]
                        )
            except OSError:
                pass
            # future import 必须位于文件最前：注入的 import_line 会在正文之前，
            # 生成用例若自带 `from __future__ import annotations` 就会 SyntaxError
            futures, body_code = _split_future_imports(test_code)
            prefix = ("\n".join(futures) + "\n") if futures else ""
            return (
                prefix
                + import_line
                + "\n"
                + body_code
                + "\n\n\n"
                + "\n".join(restore)
            )
        except SyntaxError:
            # 测试代码本身语法错（LLM 生成失败），走兜底 import
            pass

        # 兜底：先把临时目录加入 sys.path 再 import *
        return (
            f"import sys\nsys.path.insert(0, '.')\n"
            f"from {target_name} import *\n{test_code}"
        )

    # --------------------------------------------------------
    # 内部：coverage.py API 执行 + 结果分析
    # --------------------------------------------------------
    def _run_coverage_analysis(
        self,
        target_code: str,
        target_file: str,
        test_file: str,
        tmp_dir: str,
        line_range: tuple[int, int] | None = None,
    ) -> CoverageAnalysisResult:
        """
        在临时目录下跑 pytest + coverage，计算覆盖率并映射分支。

        line_range 不为空时只统计该行区间（含端点）内的有效行与分支，
        用于 Pynguin 等「整模块输入、单方法评估」的基线口径对齐。

        覆盖异常会向上抛出（不吞错误），由调用方决定是否降级处理。
        """
        old_cwd = os.getcwd()
        os.chdir(tmp_dir)

        try:
            # 1. 子进程跑 pytest + coverage：
            #    同进程 pytest.main() 无法中断（生成的用例可能死循环或等输入），
            #    一个卡住的用例会把整批实验永久挂死，必须放到子进程里硬超时。
            cov_file = os.path.join(tmp_dir, ".coverage_jemf")
            cmd = [
                sys.executable,
                "-m",
                "coverage",
                "run",
                f"--source={tmp_dir}",
                f"--data-file={cov_file}",
                "-m",
                "pytest",
                "-q",
                "--tb=no",
                "--no-header",
                "-p",
                "no:warnings",
                "-p",
                "no:cacheprovider",
                test_file,
            ]
            try:
                _run_capture(
                    cmd, cwd=tmp_dir, timeout=COVERAGE_TIMEOUT_SECONDS, label="coverage"
                )
            except subprocess.TimeoutExpired as exc:
                evidence = getattr(exc, "evidence_path", None)
                raise CoverageTimeoutError(
                    f"coverage_timeout: 单次覆盖率执行超过 {COVERAGE_TIMEOUT_SECONDS}s"
                    f"（测试可能死循环），已终止子进程树"
                    + (f"；堆栈证据: {evidence}" if evidence else "")
                ) from exc

            # 2. 读取 coverage 数据（必须 load() 才会从磁盘读入）
            cov = _coverage_mod.Coverage(data_file=cov_file)
            cov.load()
            data = cov.get_data()

            # 动态获取被测模块名（每次 analyze() 都用唯一文件名）
            target_module_name = Path(target_file).stem  # 如 "target_cov_abc123"
            target_filename = os.path.basename(target_file)  # 如 "target_cov_abc123.py"

            # 3. 收集被测模块的已执行行号
            covered_lines_set: set[int] = set()
            for f in data.measured_files():
                # 匹配绝对路径中的模块名 或 文件名
                if target_module_name in f or f.endswith(target_filename):
                    covered_lines_set = set(data.lines(f) or [])
                    break

            # 4. 计算有效行号集合（统一口径：剔除空行、注释、import、docstring）
            target_lines = target_code.split("\n")
            all_line_numbers = executable_line_numbers(target_code, line_range)

            covered_line_count = len(covered_lines_set & all_line_numbers)
            uncovered_lines = sorted(all_line_numbers - covered_lines_set)
            line_coverage_rate = (
                covered_line_count / len(all_line_numbers) if all_line_numbers else 0.0
            )

            # 5. 分支覆盖率：调用 BranchExtractor（步骤10）拿分支节点
            ext = BranchExtractor(target_code)
            branch_result = ext.extract()
            all_branches: list[BranchInfo] = branch_result.branches
            # 分支同样按目标方法行区间过滤，避免整模块其余函数的分支进入分母
            if line_range is not None:
                lo, hi = line_range
                all_branches = [b for b in all_branches if lo <= b.lineno <= hi]
            total_branches = len(all_branches)
            covered_branches_count = 0
            uncovered_branch_infos: list[BranchCoverageInfo] = []
            mapped_uncovered: list[dict] = []

            for branch in all_branches:
                branch_lines = self._get_branch_line_range(branch, target_lines)
                # 关键：判断分支体（跳过定义行 branch_lines[0]）是否被覆盖
                # 仅看分支体内有没有被执行过的行——定义行本身被执行不代表分支体执行了
                branch_body_lines = branch_lines[1:]  # 跳过定义行
                branch_body_covered = [ln for ln in branch_body_lines if ln in covered_lines_set]
                branch_covered = len(branch_body_covered) > 0 or not branch_body_lines
                # 如果分支体为空（比如只有单行 pass），降级为定义行被执行即覆盖

                if branch_covered:
                    covered_branches_count += 1
                    uncovered_branch_infos.append(
                        BranchCoverageInfo(branch=branch, is_covered=True)
                    )
                else:
                    uncovered_branch_infos.append(
                        BranchCoverageInfo(
                            branch=branch,
                            is_covered=False,
                            uncovered_line_numbers=branch_body_lines,
                        )
                    )
                    # 映射为步骤12 build_coverage_prompt() 需要的格式
                    mapped_uncovered.append(
                        {
                            "line": branch.lineno,
                            "branch_type": branch.branch_type,
                            "condition": branch.condition_text or "",
                        }
                    )

            branch_coverage_rate = (
                covered_branches_count / total_branches if total_branches > 0 else 1.0
            )

            return CoverageAnalysisResult(
                total_lines=len(all_line_numbers),
                covered_lines=covered_line_count,
                uncovered_lines=uncovered_lines,
                line_coverage_rate=line_coverage_rate,
                total_branches=total_branches,
                covered_branches=covered_branches_count,
                uncovered_branches=uncovered_branch_infos,
                branch_coverage_rate=branch_coverage_rate,
                mapped_uncovered_branches=mapped_uncovered,
            )

        finally:
            # 确保 cwd 恢复
            os.chdir(old_cwd)

    # --------------------------------------------------------
    # 内部：单个分支的行号范围估算
    # --------------------------------------------------------
    @staticmethod
    def _get_branch_line_range(
        branch: BranchInfo, target_lines: list[str]
    ) -> list[int]:
        """
        估算一个分支覆盖的行号范围。

        简单策略：从 branch.lineno 出发，取缩进更深且非空的行，
        直到遇到同级或更浅缩进的行为止。最多取 15 行兜底保护。

        参数:
            branch: 步骤10 BranchExtractor 返回的 BranchInfo
            target_lines: 源码按行拆分的列表

        返回:
            行号列表（1-based）
        """
        start = branch.lineno
        if start < 1 or start > len(target_lines):
            return [start] if 1 <= start <= len(target_lines) else []

        result = [start]
        # 基准缩进：分支定义行的缩进深度
        base_indent = len(target_lines[start - 1]) - len(target_lines[start - 1].lstrip())

        max_scan = min(start + 15, len(target_lines) + 1)
        for i in range(start, max_scan):
            if i == start:
                continue
            line = target_lines[i - 1]
            if not line.strip():
                continue  # 空行不算
            indent = len(line) - len(line.lstrip())
            if indent > base_indent:
                result.append(i)
            else:
                break  # 遇到同级缩进，分支体结束

        return result

    # --------------------------------------------------------
    # 内部：临时目录清理
    # --------------------------------------------------------
    @staticmethod
    def _cleanup_tmp(tmp_dir: str) -> None:
        """清理临时目录（异常也必须清理，不抛出）"""
        try:
            shutil.rmtree(tmp_dir)
        except Exception:
            pass  # 临时目录清理失败不影响主流程
