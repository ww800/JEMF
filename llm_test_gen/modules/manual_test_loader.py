"""
人工测试上界加载器（步骤 39，B4）
=====================================
从 `data/manual_tests/<project>/<method>.py` 读取人工编写的测试文件，
交给与其它配置完全相同的指标函数计算 SC / BC / ER / MS。

定位说明：
- 本配置是"效果上界参考"，不参与主对比结论的显著性检验；
- 目录或文件不存在时友好跳过，不抛异常中断整批实验；
- 无 LLM 调用，TC=0。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from config.config import get_settings
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 结果模型
# ============================================================
class ManualTestResult(BaseModel):
    """人工测试加载结果"""

    status: str = Field(description="success / skipped / failed")
    test_code: str = Field(default="", description="人工测试代码")
    fail_reason: Optional[str] = Field(default=None, description="跳过/失败原因")
    path: Optional[str] = Field(default=None, description="实际查找的文件路径")


# ============================================================
# 2. 加载器
# ============================================================
class ManualTestLoader:
    """按 project / method 定位人工测试文件"""

    def __init__(self, root: Optional[str | Path] = None) -> None:
        """
        参数:
            root: 人工测试根目录；相对路径按项目根解析，
                  默认 `data/manual_tests`
        """
        settings = get_settings()
        base = Path(root) if root is not None else Path("data/manual_tests")
        self.root = base if base.is_absolute() else settings.path.project_root / base

    # --------------------------------------------------------
    # 主入口
    # --------------------------------------------------------
    def load(
        self,
        project: str,
        method_name: str,
        class_name: Optional[str] = None,
    ) -> ManualTestResult:
        """
        读取 `<project>/<method>.py`。

        参数:
            project: 项目名（对应根目录下的一级子目录）
            method_name: 被测方法名
            class_name: 可选类名；默认不参与文件名，兼容 `<Class>.<method>.py` 兜底
        """
        if not self.root.exists():
            logger.info("人工测试目录不存在，B4 记为 skipped: %s", self.root)
            return ManualTestResult(status="skipped", fail_reason="manual_test_dir_not_found")

        project_dir = self.root / str(project)
        # 评测集用发行名（more-itertools），主流程按包名（more_itertools）查找，两种都兼容
        alias = str(project).replace("-", "_") if "-" in str(project) else str(project).replace("_", "-")
        project_dirs = [project_dir]
        if alias != str(project):
            project_dirs.append(self.root / alias)

        candidates: list[Path] = []
        for pdir in project_dirs:
            candidates.append(pdir / f"{method_name}.py")
            if class_name:
                candidates.append(pdir / f"{class_name}.{method_name}.py")

        path = next((p for p in candidates if p.is_file()), None)
        if path is None:
            logger.info("人工测试文件不存在，B4 记为 skipped: %s", candidates[0])
            return ManualTestResult(
                status="skipped",
                fail_reason="manual_test_not_found",
                path=str(candidates[0]),
            )

        try:
            code = path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("人工测试文件读取失败: %s", exc)
            return ManualTestResult(
                status="failed",
                fail_reason=f"manual_test_read_error: {type(exc).__name__}: {exc}",
                path=str(path),
            )

        if not code.strip():
            return ManualTestResult(
                status="failed", fail_reason="manual_test_empty", path=str(path)
            )
        # 上游命名习惯不统一：pytest 风格 test_xxx、unittest 驼峰 testXxx 都要认，
        # 否则 pyparsing 这类项目会被误判为"没有测试函数"
        if not re.search(r"^\s*(async\s+)?def\s+test\w*\s*\(", code, flags=re.MULTILINE):
            return ManualTestResult(
                status="failed",
                fail_reason="manual_test_no_test_functions",
                path=str(path),
            )

        return ManualTestResult(status="success", test_code=code, path=str(path))


__all__ = ["ManualTestResult", "ManualTestLoader"]
