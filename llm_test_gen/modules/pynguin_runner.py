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

import importlib.util
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from config.config import get_settings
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


# ============================================================
# 2. 运行器
# ============================================================
class PynguinRunner:
    """Pynguin 命令行封装（不依赖 pynguin 的 Python API）"""

    def __init__(
        self,
        output_dir: Optional[str | Path] = None,
        timeout_seconds: int = 300,
    ) -> None:
        """
        参数:
            output_dir: 输出根目录（相对路径按项目根解析）
            timeout_seconds: 单次生成超时（秒）
        """
        settings = get_settings()
        if output_dir is None:
            self.output_root = settings.path.experiments_dir / "pynguin"
        else:
            root = Path(output_dir)
            self.output_root = root if root.is_absolute() else settings.path.project_root / root
        self.timeout_seconds = int(timeout_seconds)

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
    # 主入口
    # --------------------------------------------------------
    def generate(
        self,
        target_code: str,
        module_name: str = "target",
        seed: int = 42,
    ) -> PynguinResult:
        """
        调用 Pynguin 生成测试。任何异常均转为结构化失败/跳过结果。

        参数:
            target_code: 被测方法源码（写入临时模块文件）
            module_name: 临时模块名（Pynguin --module-name）
            seed: 随机种子
        """
        # 未安装：优雅降级，不写任何临时文件
        if not self.is_available():
            logger.info("Pynguin 未安装，B3 记为 skipped")
            return PynguinResult(status="skipped", fail_reason="pynguin_not_installed")

        work_dir = Path(tempfile.mkdtemp(prefix="pynguin_src_"))
        out_dir = self.output_root / f"{safe_filename(module_name)}_{uuid.uuid4().hex[:8]}"
        module_file = work_dir / f"{module_name}.py"
        command: list[str] = []
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            module_file.write_text(target_code.strip() + "\n", encoding="utf-8")
            command = [
                sys.executable,
                "-m",
                "pynguin",
                "--project-path",
                str(work_dir),
                "--module-name",
                module_name,
                "--output-path",
                str(out_dir),
                "--seed",
                str(seed),
            ]
            proc = subprocess.run(
                command,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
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
                test_code=self._adapt_pynguin_code(code, module_name),
                output_dir=str(out_dir),
                command=command,
            )
        except subprocess.TimeoutExpired:
            logger.warning("Pynguin 生成超时（%ss）", self.timeout_seconds)
            return PynguinResult(
                status="failed",
                fail_reason="pynguin_timeout",
                output_dir=str(out_dir),
                command=command,
            )
        except Exception as exc:  # noqa: BLE001 - 不中断整批实验
            logger.warning("Pynguin 执行失败: %s", exc)
            return PynguinResult(
                status="failed",
                fail_reason=f"pynguin_error: {type(exc).__name__}: {exc}",
                output_dir=str(out_dir),
                command=command,
            )
        finally:
            # 临时源码目录可安全清理；正式输出目录保留供追溯
            try:
                for path in sorted(work_dir.glob("*"), reverse=True):
                    path.unlink()
                work_dir.rmdir()
            except OSError:
                pass

    # --------------------------------------------------------
    # 统一 schema 转换
    # --------------------------------------------------------
    @staticmethod
    def _adapt_pynguin_code(code: str, module_name: str) -> str:
        """
        将 Pynguin 测试代码适配到本项目的拼接式执行方式。

        TestRunner 会把被测源码与测试代码拼接到同一文件，
        因此删除 `from <module> import *` / `import <module>`，
        并把 `module.func()` 形式改写为 `func()`。
        """
        text = code
        text = re.sub(
            rf"^\s*from\s+{re.escape(module_name)}\s+import\s+\*\s*$",
            "",
            text,
            flags=re.MULTILINE,
        )
        text = re.sub(
            rf"^\s*import\s+{re.escape(module_name)}\s*$",
            "",
            text,
            flags=re.MULTILINE,
        )
        text = re.sub(rf"\b{re.escape(module_name)}\.", "", text)
        return text.strip()


__all__ = ["PynguinResult", "PynguinRunner"]
