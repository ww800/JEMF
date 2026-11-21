"""
Pynguin 基线运行器（步骤 38，B3）
=====================================
调用 Pynguin 生成单元测试并转换为统一 schema（纯 pytest 代码文本），
之后与其它配置共用 TestRunner / CoverageAnalyzer / MutationTester 计算指标。

关键约束：
- 本方法不调用 LLM，TC 由主流程按 profile.token_cost_zero 记为 0；
- Pynguin 可能未安装：必须优雅降级为 status="skipped"、
  fail_reason="pynguin_not_installed"，不得抛出异常中断整批实验。
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from config.config import get_settings
from core.subprocess_tree import run_capture
from utils.helpers import safe_filename
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 结果模型
# ============================================================
class PynguinResult(BaseModel):
    """Pynguin 生成结果（统一 schema）"""

    status: str = Field(description="success / skipped / failed")
    test_code: str = Field(default="", description="转换后的 pytest 测试代码")
    fail_reason: Optional[str] = Field(default=None, description="跳过/失败原因")
    output_dir: Optional[str] = Field(default=None, description="Pynguin 输出目录")
    command: list[str] = Field(default_factory=list, description="实际执行的命令（便于复现）")
    evidence_path: Optional[str] = Field(
        default=None, description="超时时的堆栈证据文件（core.stack_dump 落盘）"
    )


# ============================================================
# 2. 运行器
# ============================================================
class PynguinRunner:
    """Pynguin 命令行封装（不依赖 pynguin 的 Python API）"""

    def __init__(
        self,
        output_dir: Optional[str | Path] = None,
        timeout_seconds: int = 300,
        search_time: int = 60,
    ) -> None:
        """
        参数:
            output_dir: 输出根目录（相对路径按项目根解析）
            timeout_seconds: 单次生成超时（秒）
            search_time: Pynguin 搜索时长（秒）；官方默认 600s，必须显式收敛
        """
        settings = get_settings()
        if output_dir is None:
            self.output_root = settings.path.experiments_dir / "pynguin"
        else:
            root = Path(output_dir)
            self.output_root = root if root.is_absolute() else settings.path.project_root / root
        self.timeout_seconds = int(timeout_seconds)
        self.search_time = int(search_time)

    # --------------------------------------------------------
    # 可用性检测
    # --------------------------------------------------------
    @staticmethod
    def is_available() -> bool:
        """Pynguin 是否已安装（仅检查模块可导入，不触发命令行）"""
        try:
            return importlib.util.find_spec("pynguin") is not None
        except (ImportError, ValueError):
            return False

    # --------------------------------------------------------
    # 环境变量
    # --------------------------------------------------------
    @staticmethod
    def _build_env() -> dict[str, str]:
        """
        Pynguin 启动前强制检查 PYNGUIN_DANGER_AWARE，
        未设置会直接退出并返回 returncode=-1。
        """
        env = dict(os.environ)
        env.setdefault("PYNGUIN_DANGER_AWARE", "1")
        return env

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def generate(
        self,
        target_code: str,
        module_name: str = "target",
        seed: int = 42,
        project_path: Optional[str | Path] = None,
        module_qualname: Optional[str] = None,
    ) -> PynguinResult:
        """
        调用 Pynguin 生成测试。任何异常均转为结构化失败/跳过结果。

        两种模式：
        1. 临时模块模式（默认）：把 target_code 写入临时目录，适合自包含的小函数；
        2. 真实项目模式（project_path 非空）：直接在项目根上分析真实模块，
           避免大项目因缺少依赖上下文而分析失败，是 B3 的推荐用法。

        参数:
            target_code: 被测方法源码（仅临时模块模式使用）
            module_name: 临时模块名（Pynguin --module-name）
            seed: 随机种子
            project_path: 真实项目根目录；提供时走真实项目模式
            module_qualname: 真实模块的限定名，如 sqlparse.engine.grouping
        """
        # 未安装：优雅降级，不写任何临时文件
        if not self.is_available():
            logger.info("Pynguin 未安装，B3 记为 skipped")
            return PynguinResult(status="skipped", fail_reason="pynguin_not_installed")

        real_project = project_path is not None
        if real_project:
            work_dir = Path(project_path).resolve()
            pynguin_module = module_qualname or module_name
            temp_dir: Optional[Path] = None
        else:
            temp_dir = Path(tempfile.mkdtemp(prefix="pynguin_src_"))
            work_dir = temp_dir
            pynguin_module = module_name
        out_dir = self.output_root / f"{safe_filename(pynguin_module.replace('.', '_'))}_{uuid.uuid4().hex[:8]}"
        command: list[str] = []
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            if not real_project:
                (work_dir / f"{pynguin_module}.py").write_text(
                    target_code.strip() + "\n", encoding="utf-8"
                )
            command = [
                sys.executable,
                "-m",
                "pynguin",
                "--project-path",
                str(work_dir),
                "--module-name",
                pynguin_module,
                "--output-path",
                str(out_dir),
                "--seed",
                str(seed),
                "--maximum-search-time",
                str(self.search_time),
            ]
            # Pynguin 内部会 fork multiprocessing worker；原生 timeout 只杀主进程，
            # worker 持有 stdout 管道会让 communicate 永久阻塞（实测卡死 28 分钟）。
            # 改用进程树安全执行，超时连带清理所有后代进程。
            proc = run_capture(
                command,
                cwd=str(work_dir),
                text=True,
                timeout=self.timeout_seconds,
                env=self._build_env(),
                label="pynguin",
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                reason = f"pynguin_returncode_{proc.returncode}"
                if detail:
                    reason += f": {detail[-1][:200]}"
                return PynguinResult(
                    status="failed",
                    fail_reason=reason,
                    output_dir=str(out_dir),
                    command=command,
                )

            generated = sorted(out_dir.rglob("test_*.py"))
            if not generated:
                return PynguinResult(
                    status="failed",
                    fail_reason="pynguin_no_test_output",
                    output_dir=str(out_dir),
                    command=command,
                )
            code = generated[0].read_text(encoding="utf-8")
            return PynguinResult(
                status="success",
                test_code=self._adapt_pynguin_code(code, pynguin_module),
                output_dir=str(out_dir),
                command=command,
            )
        except subprocess.TimeoutExpired as exc:
            evidence = getattr(exc, "evidence_path", None)
            logger.warning(
                "Pynguin 生成超时（%ss），堆栈证据: %s", self.timeout_seconds, evidence
            )
            return PynguinResult(
                status="failed",
                fail_reason="pynguin_timeout",
                output_dir=str(out_dir),
                command=command,
                evidence_path=evidence,
            )
        except Exception as exc:  # noqa: BLE001 - 不中断整批实验
            logger.exception("Pynguin 执行失败: %s", exc)
            return PynguinResult(
                status="failed",
                fail_reason=f"pynguin_error: {type(exc).__name__}: {exc}",
                output_dir=str(out_dir),
                command=command,
            )
        finally:
            # 只清理自己创建的临时源码目录；真实项目目录绝不能动
            if temp_dir is not None:
                try:
                    for path in sorted(temp_dir.glob("*"), reverse=True):
                        path.unlink()
                    temp_dir.rmdir()
                except OSError:
                    pass

    # --------------------------------------------------------
    # 统一 schema 转换
    # --------------------------------------------------------
    @staticmethod
    def _adapt_pynguin_code(code: str, module_name: str) -> str:
        """
        将 Pynguin 测试代码适配到本项目的拼接式执行方式。

        TestRunner 会把被测源码与测试代码拼接到同一文件，因此需要：
        - 删除 `from <module> import *` / `import <module>`
        - 删除 `alias = sys.modules["<module>"]`（Pynguin 0.4x 的写法）
        - 把 `module.func()` / `alias.func()` 改写成 `func()`
        """
        text = code
        qual = re.escape(module_name)

        # Pynguin 0.4x：把模块对象存到局部别名，再通过别名调用
        alias_match = re.search(
            rf"^\s*(\w+)\s*=\s*sys\.modules\[\s*['\"]{qual}['\"]\s*\]\s*$",
            text,
            flags=re.MULTILINE,
        )
        alias = alias_match.group(1) if alias_match else ""
        if alias_match:
            text = text.replace(alias_match.group(0), "")

        text = re.sub(rf"^\s*from\s+{qual}\s+import\s+\*\s*$", "", text, flags=re.MULTILINE)
        text = re.sub(rf"^\s*import\s+{qual}\s*$", "", text, flags=re.MULTILINE)
        if alias:
            text = re.sub(rf"\b{re.escape(alias)}\.", "", text)
        text = re.sub(rf"\b{qual}\.", "", text)
        return text.strip()

    @staticmethod
    def select_tests_for_method(code: str, method_name: str) -> str:
        """
        只保留调用了目标方法的测试函数。

        Pynguin 以模块为单位生成测试，而评测集是方法级；
        若把整个模块的测试都拿来跑，其它函数的失败会污染 ER。
        返回空串表示 Pynguin 本轮没有覆盖到该目标方法。
        """
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return code
        lines = code.splitlines(keepends=True)

        def node_text(node: ast.AST) -> str:
            start = getattr(node, "lineno", 1)
            for deco in getattr(node, "decorator_list", []):
                start = min(start, deco.lineno)
            end = getattr(node, "end_lineno", start)
            return "".join(lines[start - 1 : end])

        kept: set[int] = set()
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test"):
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                func = call.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if name == method_name:
                    kept.add(id(node))
                    break

        if not kept:
            return ""

        segments: list[str] = []
        for node in tree.body:
            is_test_func = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")
            if is_test_func and id(node) not in kept:
                continue
            segments.append(node_text(node))
        return "".join(segments).strip()


__all__ = ["PynguinResult", "PynguinRunner"]
