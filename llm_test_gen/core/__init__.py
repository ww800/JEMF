"""
核心流程层
=====================================
提供测试执行器与主流程状态机编排。
- TestRunner: 将测试代码写入临时文件并调用 pytest 执行、解析结果
"""

from .test_runner import TestRunner, TestRunResult, TestCaseFailure

__all__ = [
    "TestRunner",
    "TestRunResult",
    "TestCaseFailure",
]
