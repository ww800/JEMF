"""
单函数测试执行器
=====================================
负责将生成的测试代码写入临时文件，调用 pytest 执行单文件测试，
并捕获、解析执行结果（成功/失败/报错信息）。

核心流程：
1. 将测试代码写入 outputs/ 目录下的临时文件
2. 使用 subprocess 调用 pytest 命令行执行该文件
3. 捕获 stdout/stderr，解析为结构化结果
4. 清理临时文件

结构化结果字段：
- passed: 是否全部通过
- total: 总用例数
- passed_count: 成功数
- failed_count: 失败数
- errors_count: 报错数（收集阶段错误）
- failures: 失败详情列表（用例名、错误信息）
- raw_output: 原始输出日志
- return_code: pytest 退出码
"""

import ast
import logging
import re
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from config.config import get_settings
from core.code_sanitize import import_roots as _import_roots
from core.code_sanitize import plain_import_aliases as _plain_import_aliases
from core.code_sanitize import split_future_imports as _split_future_imports
from core.code_sanitize import strip_real_module_target_imports as _strip_real_module_target_imports
from core.subprocess_tree import run_capture

logger = logging.getLogger(__name__)


# ============================================================
# 1. 结构化结果定义
# ============================================================
@dataclass
class TestCaseFailure:
    """单个失败用例的详情"""

    test_name: str           # 用例全名（如 test_divide_by_zero）
    error_type: str          # 错误类型（如 AssertionError, ValueError）
    error_message: str       # 错误详细信息
    traceback_snippet: str   # traceback 摘要（最后几行）


@dataclass
class TestRunResult:
    """
    pytest 执行的结构化结果。

    字段说明：
    - passed: 是否全部通过（无失败、无报错）
    - total: 总用例数
    - passed_count: 成功通过数
    - failed_count: 失败数
    - errors_count: 报错数（收集阶段 / fixture 错误等）
    - failures: 失败用例详情列表
    - raw_output: 原始 stdout 输出
    - raw_stderr: 原始 stderr 输出
    - return_code: pytest 退出码（0=全部通过, 1=有失败, 2=报错）
    """

    passed: bool = False
    total: int = 0
    passed_count: int = 0
    failed_count: int = 0
    errors_count: int = 0
    xfailed_count: int = 0
    failures: list[TestCaseFailure] = field(default_factory=list)
    raw_output: str = ""
    raw_stderr: str = ""
    return_code: int = -1

    def to_dict(self) -> dict:
        """转换为字典格式，方便序列化"""
        return {
            "passed": self.passed,
            "total": self.total,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "errors_count": self.errors_count,
            "xfailed_count": self.xfailed_count,
            "failures": [
                {
                    "test_name": f.test_name,
                    "error_type": f.error_type,
                    "error_message": f.error_message,
                    "traceback_snippet": f.traceback_snippet,
                }
                for f in self.failures
            ],
            "raw_output": self.raw_output,
            "return_code": self.return_code,
        }


# ============================================================
# 1.1 被测符号绑定工具
# ============================================================
def _module_level_names(code: str) -> list[str]:
    """返回代码顶层定义的函数／类／变量名（用于保护被测副本不被测试 import 覆盖）"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            names.extend(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    return names




# ============================================================
# 2. 测试执行器
# ============================================================
class TestRunner:
    """
    单文件测试执行器。

    将测试代码写入临时文件 → 调用 pytest → 解析结果 → 清理临时文件。
    所有配置从 get_settings() 读取，不硬编码。
    """

    def __init__(self) -> None:
        """
        初始化，从全局配置读取路径和参数。
        """
        # 临时测试文件写系统临时目录，避免污染仓库工作区
        # （outputs/ 是版本库目录，批量跑会堆上千个 test_temp_*.py）
        self._outputs_dir: Path = Path(tempfile.mkdtemp(prefix="jemf_tests_"))
        self._python_executable: str = sys.executable  # 当前 Python 解释器路径
        self._cleanup: bool = True  # 执行后是否清理临时文件

    # --------------------------------------------------------
    # 核心方法1：执行指定路径的测试文件
    # --------------------------------------------------------
    def run_test_file(self, test_file_path: str | Path) -> dict:
        """
        接收测试文件路径，执行 pytest 并返回解析后的结构化结果。

        参数:
            test_file_path: 测试文件路径

        返回:
            包含执行结果的字典（参见 TestRunResult.to_dict()）
        """
        test_path = Path(test_file_path).resolve()

        if not test_path.exists():
            raise FileNotFoundError(f"测试文件不存在: {test_path}")

        # 构建 pytest 命令
        cmd = self._build_pytest_command(test_path)

        # 执行 pytest（强制捕获 stdout/stderr）
        # 用进程树安全执行：超时会杀掉 pytest 及可能派生的 worker，
        # 避免 worker 持有管道导致 communicate 永久阻塞
        try:
            result = run_capture(
                cmd,
                timeout=120,  # 单文件超时 2 分钟
                cwd=str(test_path.parent),
                text=True,
                label="pytest",
            )
            stdout = result.stdout
            stderr = result.stderr
            return_code = result.returncode

        except subprocess.TimeoutExpired as exc:
            # 超时取证路径：evidence_path 由 run_capture 在杀进程前落盘
            evidence = getattr(exc, "evidence_path", None)
            note = f"pytest 执行超时（120s）" + (f"；堆栈证据: {evidence}" if evidence else "")
            return TestRunResult(
                passed=False,
                raw_output="",
                raw_stderr=note,
                return_code=-1,
                # bug #24：run 级失败明细也要给路由/反馈留信号，否则只能 no_signal 终止
                failures=[TestCaseFailure(
                    test_name="(run-level)",
                    error_type="Timeout",
                    error_message=note,
                    traceback_snippet="",
                )],
            ).to_dict()

        except Exception as e:
            note = f"pytest 调用异常: {type(e).__name__}: {e}"
            return TestRunResult(
                passed=False,
                raw_output="",
                raw_stderr=note,
                return_code=-1,
                failures=[TestCaseFailure(
                    test_name="(run-level)",
                    error_type="PytestError",
                    error_message=note,
                    traceback_snippet="",
                )],
            ).to_dict()

        # 解析输出
        return self.parse_output(stdout, stderr, return_code)

    # --------------------------------------------------------
    # 核心方法2：接收测试代码字符串，写入临时文件并执行
    # --------------------------------------------------------
    def run_target_code(self, test_code: str, target_code: str | None = None) -> dict:
        """
        接收测试代码字符串，自动写入 outputs/ 临时文件，
        调用 run_test_file 执行，并返回结果。

        参数:
            test_code: 测试代码字符串（完整的 pytest 测试文件内容）
            target_code: 被测函数源代码（可选）。若提供，将拼接在测试代码前，
                         使被测函数定义与测试代码位于同一文件中，避免 NameError。

        返回:
            包含执行结果的字典
        """
        # 生成唯一临时文件名
        temp_name = f"test_temp_{uuid.uuid4().hex[:8]}.py"
        temp_path = self._outputs_dir / temp_name

        # 确保输出目录存在
        self._outputs_dir.mkdir(parents=True, exist_ok=True)

        # 拼接被测代码与测试代码（被测代码在前，测试代码在后）
        if target_code:
            content = self._compose_with_binding_guard(target_code, test_code)
        else:
            content = test_code
        temp_path.write_text(content, encoding="utf-8")

        try:
            # 执行测试
            result = self.run_test_file(temp_path)
            return result
        finally:
            # 清理临时文件：失败绝不允许影响任务结果
            # （Windows 文件句柄未释放、杀软扫描、沙箱删除钩子都会让 unlink 抛异常，
            #  从 finally 冒出去会把一个已经跑完的任务判成失败）
            if self._cleanup:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError as exc:  # noqa: BLE001
                    logger.debug(
                        "临时测试文件清理失败（忽略）: %s (%s)", temp_path, exc
                    )

    # --------------------------------------------------------
    # 辅助：拼接被测代码 + 绑定保护
    # --------------------------------------------------------
    @staticmethod
    def _compose_with_binding_guard(target_code: str, test_code: str) -> str:
        """
        拼接被测代码与测试代码，并防止测试里的真实模块 import 覆盖被测副本。

        LLM 生成用例常写 `from more_itertools import unique`；若直接拼接，
        该 import 会把被测副本 unique 覆盖成项目原实现，导致覆盖率与变异得分
        全部测到"原模块"而不是被测副本。这里在测试代码之后恢复被测符号绑定，
        使用例真正执行被测代码。
        """
        target_body = target_code.rstrip()
        names = _module_level_names(target_body)
        # 与 CoverageAnalyzer._prepare_test_code 同口径：剥离"从真实模块 import 被测符号"
        # 的语句。否则 LLM 写 `from group_over_module import group_over`（幻觉模块）会在
        # 收集阶段 ImportError → ER=0/MS=0，而覆盖率分析器侧已剥离 → SC/BC 照常统计，
        # 造成同一轮测试 SC=1.0 但 ER=0 的口径分裂，好解被联合筛选误杀。
        # target_name 传 "" 表示无独立 target 模块（被测代码已拼进本文件），不跳过任何 import。
        if names:
            test_code = _strip_real_module_target_imports(test_code, set(names), "")
        parts: list[str] = [target_body]
        restore: list[str] = []

        if names:
            entries = ", ".join(f"{name!r}: {name}" for name in names)
            parts.append(f"_JEMF_LOCAL_DEFS = {{{entries}}}")
            restore.append("globals().update(_JEMF_LOCAL_DEFS)")

        # 手工/上游测试常用 `import 包名 as 别名`（如 import more_itertools as mi）
        # 也要看测试代码自己的 import：被测模块内部多用相对 import，
        # 只看被测代码会把 `import pyparsing` 漏掉，覆盖率随之恒为 0。
        roots = _import_roots(target_body) | _import_roots(test_code)
        aliases = {
            alias: module
            for alias, module in _plain_import_aliases(test_code).items()
            if module.split(".")[0] in roots
            and module.split(".")[0] not in sys.stdlib_module_names
            and alias != "pytest"
        }
        if aliases:
            # 不能把 `import pyparsing as pp` 整个别名换成"本测试文件"：
            # 本文件只内联了被测符号，pp.Word / ppc.alphanums 之类会全部消失。
            # 正确做法是让别名仍指向真实包，只把被测符号逐个覆盖成内联副本。
            restore.append("import sys as _jemf_bind_sys")
            names_repr = ", ".join(repr(n) for n in sorted(names))
            for idx, (alias, module) in enumerate(aliases.items()):
                var = f"_jemf_bind_mod_{idx}"
                restore.extend(
                    [
                        f"{var} = _jemf_bind_sys.modules.get({module!r})",
                        f"if {var} is not None:",
                        f"    for _jemf_n in ({names_repr},):",
                        f"        if hasattr(_jemf_bind_sys.modules[__name__], _jemf_n):",
                        f"            setattr({var}, _jemf_n, getattr(_jemf_bind_sys.modules[__name__], _jemf_n))",
                    ]
                )

        # future import 必须位于整个文件最前，否则用例自带
        # `from __future__ import annotations` 时整文件 SyntaxError
        futures, body_code = _split_future_imports(test_code)
        parts.append(body_code)
        if restore:
            parts.append("\n".join(restore))
        merged = "\n\n\n".join(parts)
        if futures:
            merged = "\n".join(futures) + "\n\n" + merged
        return merged

    # --------------------------------------------------------
    # 核心方法3：解析 pytest 输出文本
    # --------------------------------------------------------
    def parse_output(
        self,
        stdout: str,
        stderr: str,
        return_code: int,
    ) -> dict:
        """
        专门负责解析 pytest 的输出文本，提取通过率、失败用例及错误信息。

        支持解析 pytest 默认输出格式（short test summary info + FAILED 行）
        以及简洁模式（--tb=short 风格的 traceback）。

        参数:
            stdout: pytest 标准输出
            stderr: pytest 标准错误输出
            return_code: pytest 退出码

        返回:
            结构化结果字典
        """
        result = TestRunResult(
            raw_output=stdout,
            raw_stderr=stderr,
            return_code=return_code,
        )

        # --- 解析通过/失败/报错数量 ---
        # pytest 输出末尾通常有类似 "===== 3 passed, 1 failed in 0.5s =====" 的摘要
        summary_pattern = r"(\d+)\s+passed"
        failed_pattern = r"(\d+)\s+failed"
        error_pattern = r"(\d+)\s+errors?"
        xfailed_pattern = r"(\d+)\s+xfailed"

        passed_match = re.search(summary_pattern, stdout)
        failed_match = re.search(failed_pattern, stdout)
        error_match = re.search(error_pattern, stdout)
        xfailed_match = re.search(xfailed_pattern, stdout)

        result.passed_count = int(passed_match.group(1)) if passed_match else 0
        result.failed_count = int(failed_match.group(1)) if failed_match else 0
        result.errors_count = int(error_match.group(1)) if error_match else 0
        # Pynguin 会把随机输入导致的预期异常标成 xfail；这些用例确实被执行了，
        # 不计入总数会让「全部 xfail」被误判为 0 用例（B3 会整组变成 failed）
        result.xfailed_count = int(xfailed_match.group(1)) if xfailed_match else 0
        result.total = (
            result.passed_count + result.failed_count + result.errors_count + result.xfailed_count
        )
        result.passed = (
            return_code == 0
            and result.failed_count == 0
            and result.errors_count == 0
            and result.passed_count > 0
        )

        # --- 解析失败用例详情 ---
        # 匹配 FAILED 行：如 "FAILED test_temp_xxx.py::test_divide - AssertionError: ..."
        failed_line_pattern = re.compile(
            r"FAILED\s+(\S+?)::(\S+?)(?:\s+-\s+(.+))?$",
            re.MULTILINE,
        )

        for match in failed_line_pattern.finditer(stdout):
            file_name = match.group(1)
            test_name = match.group(2)
            error_detail = match.group(3) or ""

            # 尝试分离错误类型和错误信息
            error_parts = error_detail.split(":", 1)
            error_type = error_parts[0].strip() if error_parts else ""
            error_message = error_parts[1].strip() if len(error_parts) > 1 else error_detail

            # 从完整输出中提取该用例的 traceback 摘要
            traceback_snippet = self._extract_traceback(stdout, test_name)

            result.failures.append(TestCaseFailure(
                test_name=f"{file_name}::{test_name}",
                error_type=error_type,
                error_message=error_message,
                traceback_snippet=traceback_snippet,
            ))

        # --- 兜底：测试未通过却没有任何失败明细（bug #24，2026-11-18）---
        # pytest 内部错误 / 0 用例收集 / 执行超时等场景下 stdout 没有
        # "N failed" 摘要行，旧版直接返回空 failures —— 路由层只能看到
        # passed=False 且无信号 → R4 terminate，把可修复的情况白白放弃
        # （占旧路由 R4 终止的约 40%）。合成一条 run 级结构化失败，
        # 让路由 / 反馈 / 诊断有信号可用；test_name 用 (run-level)，
        # filter_failed_tests 按函数名剔除时不会误删任何用例。
        if not result.passed and not result.failures and result.errors_count == 0:
            stderr_text = (stderr or "").strip()
            stdout_text = (stdout or "").strip()
            if result.return_code == 5 or "no tests ran" in stdout_text:
                error_type = "CollectionError"
                message = "pytest 未收集到任何用例（no tests ran）"
            elif (
                result.return_code < 0
                or "timeout" in stderr_text.lower()
                or "超时" in stderr_text
            ):
                error_type = "Timeout"
                message = (
                    stderr_text.splitlines()[-1] if stderr_text else "pytest 执行超时"
                )
            else:
                error_type = "PytestError"
                # 注意：空串 splitlines() 返回 []，直接 [-1] 会越界（seed 7 批次的教训）
                stderr_lines = stderr_text.splitlines()
                stdout_lines = stdout_text.splitlines()
                message = (
                    (stderr_lines[-1] if stderr_lines else "")
                    or (stdout_lines[-1] if stdout_lines else "")
                    or f"pytest 退出码 {result.return_code} 但无摘要输出"
                )
            result.failures.append(TestCaseFailure(
                test_name="(run-level)",
                error_type=error_type,
                error_message=message,
                traceback_snippet="",
            ))

        return result.to_dict()

    # --------------------------------------------------------
    # 辅助方法：构建 pytest 命令
    # --------------------------------------------------------
    def _build_pytest_command(self, test_path: Path) -> list[str]:
        """
        构建 pytest 命令行参数列表。

        使用当前 Python 解释器的 -m pytest 调用，避免 PATH 问题。
        附加 --tb=short 以获取精简 traceback，便于解析。
        """
        return [
            self._python_executable,
            "-m", "pytest",
            str(test_path),
            "--tb=short",       # 精简 traceback
            "-v",               # 详细模式，显示每个用例结果
            "--no-header",      # 不显示 pytest 版本头信息
        ]

    # --------------------------------------------------------
    # 辅助方法：从输出中提取指定用例的 traceback 摘要
    # --------------------------------------------------------
    def _extract_traceback(self, stdout: str, test_name: str) -> str:
        """
        从 pytest 完整输出中提取指定测试用例的 traceback 摘要。

        策略：找到用例名所在行，向后收集直到下一个 FAILED 行或文件结束。
        """
        lines = stdout.splitlines()
        snippet_lines: list[str] = []
        capturing = False

        for line in lines:
            if test_name in line and ("FAILED" in line or "ERROR" in line or "assert" in line.lower()):
                capturing = True

            if capturing:
                snippet_lines.append(line)
                # 遇到下一个用例的 FAILED 行时停止
                if len(snippet_lines) > 1 and line.startswith("FAILED"):
                    break

        # 最多取最后 10 行作为摘要
        return "\n".join(snippet_lines[-10:]) if snippet_lines else ""

    # --------------------------------------------------------
    # 辅助方法：不清理临时文件（调试用）
    # --------------------------------------------------------
    def keep_temp_files(self) -> None:
        """禁用临时文件清理，便于调试时查看生成的测试文件。"""
        self._cleanup = False


# ============================================================
# 3. 测试入口
# ============================================================
if __name__ == "__main__":
    print("=" * 60)
    print("  TestRunner 自测")
    print("=" * 60)

    runner = TestRunner()

    # --- 测试1：一个会通过的测试 ---
    print("\n[测试1] 通过的测试用例")
    print("-" * 40)

    target = "def add(a, b):\n    return a + b\n"

    passing_code = """\
def test_add_positive():
    assert add(1, 2) == 3

def test_add_negative():
    assert add(-1, -2) == -3

def test_add_zero():
    assert add(0, 0) == 0
"""

    result1 = runner.run_target_code(passing_code, target_code=target)
    print(f"  通过: {result1['passed']}")
    print(f"  总数: {result1['total']}, 成功: {result1['passed_count']}, 失败: {result1['failed_count']}")
    print(f"  退出码: {result1['return_code']}")

    # --- 测试2：一个有失败的测试 ---
    print("\n[测试2] 包含失败的测试用例")
    print("-" * 40)

    failing_code = """\
def test_add_correct():
    assert add(1, 2) == 3

def test_add_wrong():
    assert add(1, 2) == 4  # 故意写错的断言
"""

    result2 = runner.run_target_code(failing_code, target_code=target)
    print(f"  通过: {result2['passed']}")
    print(f"  总数: {result2['total']}, 成功: {result2['passed_count']}, 失败: {result2['failed_count']}")
    if result2["failures"]:
        print(f"  失败详情:")
        for f in result2["failures"]:
            print(f"    - 用例: {f['test_name']}")
            print(f"      类型: {f['error_type']}")
            print(f"      信息: {f['error_message'][:80]}")

    # --- 测试3：语法报错的测试 ---
    print("\n[测试3] 语法报错")
    print("-" * 40)

    error_code = """\
def test_syntax_error(:
    pass
"""

    result3 = runner.run_target_code(error_code)
    print(f"  通过: {result3['passed']}")
    print(f"  退出码: {result3['return_code']}")
    print(f"  stderr 前100字符: {result3.get('raw_stderr', '')[:100]}")

    print(f"\n{'=' * 60}")
