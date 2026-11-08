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
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from config.config import get_settings
from config.constants import TEST_FILE_PATTERN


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


def _import_roots(code: str) -> set[str]:
    """返回代码顶层 import 的模块根名（如 more_itertools）"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    roots: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def _plain_import_aliases(code: str) -> dict[str, str]:
    """收集 `import X as alias` 的 alias → 模块名映射"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
    return aliases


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
        settings = get_settings()
        self._outputs_dir: Path = settings.path.experiments_dir.parent  # outputs/ 目录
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
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,  # 单文件超时 2 分钟
                cwd=str(test_path.parent),
            )
            stdout = result.stdout
            stderr = result.stderr
            return_code = result.returncode

        except subprocess.TimeoutExpired:
            return TestRunResult(
                passed=False,
                raw_output="",
                raw_stderr="pytest 执行超时（120s）",
                return_code=-1,
            ).to_dict()

        except Exception as e:
            return TestRunResult(
                passed=False,
                raw_output="",
                raw_stderr=f"pytest 调用异常: {type(e).__name__}: {e}",
                return_code=-1,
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
            # 清理临时文件
            if self._cleanup and temp_path.exists():
                temp_path.unlink()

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
        parts: list[str] = [target_body]
        restore: list[str] = []

        if names:
            entries = ", ".join(f"{name!r}: {name}" for name in names)
            parts.append(f"_JEMF_LOCAL_DEFS = {{{entries}}}")
            restore.append("globals().update(_JEMF_LOCAL_DEFS)")

        # 手工/上游测试常用 `import 包名 as 别名`（如 import more_itertools as mi）
        roots = _import_roots(target_body)
        aliases = {
            alias: module
            for alias, module in _plain_import_aliases(test_code).items()
            if module.split(".")[0] in roots
            and module.split(".")[0] not in sys.stdlib_module_names
            and alias != "pytest"
        }
        if aliases:
            restore.append("import sys as _jemf_bind_sys")
            for alias in aliases:
                restore.append(
                    f"globals()[{alias!r}] = _jemf_bind_sys.modules[__name__]"
                )

        parts.append(test_code)
        if restore:
            parts.append("\n".join(restore))
        return "\n\n\n".join(parts)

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
