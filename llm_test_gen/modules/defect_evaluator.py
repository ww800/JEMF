"""
受控缺陷集 DR / Precision / F1 计算器（步骤 48，阶段五）
=====================================
指标口径（与论文 RQ3 一致，本 docstring 即口径说明）：

- 对**缺陷版本**运行某配置最终测试套件，任一测试失败（或执行报错）= 该缺陷被检出；
- 对**原始版本**运行同一套件，任一测试失败 = 误报（套件在正确代码上不稳定）；
- DR（Detection Rate，召回）= 检出数 / 注入缺陷总数；
- Precision = 检出数 / (检出数 + 误报数)；
- F1 = 2 · Precision · DR / (Precision + DR)（两者为 0 时记 0）。

注意：受控缺陷集是论文的受控验证，非主结果（主结果仍为变异得分 MS）。

执行复用现有 core/test_runner.py 的 TestRunner（子进程 pytest，离线本地执行，
不调用 LLM、不联网）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from core.test_runner import TestRunner
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 结果结构
# ============================================================
@dataclass
class DefectDetection:
    """单个成对（原始/缺陷）样本的检出结果"""

    defect_id: str
    detected: bool = False        # 缺陷版本上任一测试失败
    false_positive: bool = False  # 原始版本上任一测试失败
    detail: str = ""              # 备注（如原始版本即失败的原因摘要）


@dataclass
class DefectEvalSummary:
    """受控缺陷集整体评估结果"""

    total: int = 0
    detected: int = 0
    false_positives: int = 0
    detection_rate: float = 0.0   # DR
    precision: float = 0.0
    f1: float = 0.0
    detections: List[DefectDetection] = field(default_factory=list)


# ============================================================
# 2. 计算器
# ============================================================
def run_suite(target_code: str, test_code: str, runner: TestRunner) -> bool:
    """
    在给定源码版本上运行测试套件。

    返回:
        True  = 任一测试失败/报错（缺陷版本上 → 检出；原始版本上 → 误报）
        False = 全部通过
    """
    result = runner.run_target_code(test_code, target_code=target_code)
    return not bool(result.get("passed", False))


def evaluate_defect_detection(
    test_code: str,
    pairs: Sequence[Tuple[str, str, str]],
    runner: Optional[TestRunner] = None,
) -> DefectEvalSummary:
    """
    按口径计算 DR / Precision / F1。

    参数:
        test_code: 某配置最终测试套件代码（pytest 文件内容）
        pairs: (defect_id, original_source, defective_source) 三元组列表，
               原始与缺陷版本必须成对给出（来自 defects_manifest.json）
        runner: 可选注入的 TestRunner（便于离线验证替换）

    返回:
        DefectEvalSummary（含逐缺陷检出明细）
    """
    executor = runner or TestRunner()
    summary = DefectEvalSummary()

    for defect_id, original, defective in pairs:
        detection = DefectDetection(defect_id=defect_id)
        try:
            detection.detected = run_suite(defective, test_code, executor)
        except Exception as exc:  # noqa: BLE001 - 单缺陷执行异常不中断整体
            logger.warning("缺陷版本执行异常 %s: %s", defect_id, exc)
            detection.detail = f"defective_run_error: {type(exc).__name__}"
        try:
            detection.false_positive = run_suite(original, test_code, executor)
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始版本执行异常 %s: %s", defect_id, exc)
            detection.false_positive = True
            detection.detail = f"original_run_error: {type(exc).__name__}"

        summary.detections.append(detection)
        summary.total += 1
        summary.detected += int(detection.detected)
        summary.false_positives += int(detection.false_positive)

    total = summary.total
    detected = summary.detected
    false_positives = summary.false_positives
    summary.detection_rate = detected / total if total else 0.0
    summary.precision = (
        detected / (detected + false_positives) if (detected + false_positives) else 0.0
    )
    summary.f1 = (
        2 * summary.precision * summary.detection_rate
        / (summary.precision + summary.detection_rate)
        if (summary.precision + summary.detection_rate)
        else 0.0
    )
    return summary


__all__ = [
    "DefectDetection",
    "DefectEvalSummary",
    "run_suite",
    "evaluate_defect_detection",
]
