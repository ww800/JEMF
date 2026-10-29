"""
数据模型层
=====================================
结构化封装跨模块流转的数据对象：
- context.py: 代码上下文对象（FunctionContext / BranchInfo / RaiseInfo）
- result.py:  测试结果与评估报告对象（MutationInfo / ErrorParseResult）
"""

from .context import BranchInfo, FunctionContext, RaiseInfo
from .result import (
    BranchCoverageInfo,
    CoverageAnalysisResult,
    ErrorParseResult,
    ExecutionFeedbackResult,
    MutationInfo,
)

__all__ = [
    "BranchCoverageInfo",
    "BranchInfo",
    "CoverageAnalysisResult",
    "ErrorParseResult",
    "ExecutionFeedbackResult",
    "FunctionContext",
    "MutationInfo",
    "RaiseInfo",
]
