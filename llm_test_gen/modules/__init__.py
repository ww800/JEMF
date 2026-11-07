"""
能力模块层
=====================================
提供测试生成闭环所需的原子能力：
- llm_client:       模型接入抽象层（OpenAI 兼容，适配 Ollama / 商用 API）
- prompt_builder:   初始提示词构造
- feedback_builder: 执行反馈/修复提示词构造
- hallucination_filter: 六级幻觉过滤（步骤25～29）
- selector:           覆盖—变异—规模联合筛选（步骤30～32）
"""

from .llm_client import (
    BaseLLMClient,
    LLMResponse,
    OpenAICompatibleClient,
    TokenUsage,
    get_llm_client,
)
from .prompt_builder import PromptBuilder
from .feedback_builder import FeedbackBuilder
from .error_parser import ErrorParser
from .executor import CoverageAnalyzer, ExecutionFeedbackGenerator
from .mutator import Mutator
from .mutation_tester import MutationTester
from .mutation_feedback import MutationFeedbackGenerator
from .hallucination_filter import (
    FilterResult,
    FilterStats,
    FlaggedTest,
    HallucinationFilter,
    RemovedTest,
    TestCaseInfo,
)
from .selector import (
    CandidateTest,
    GreedyStep,
    JointSelector,
    SelectionComparison,
    SelectionResult,
    compare,
)

__all__ = [
    "BaseLLMClient",
    "LLMResponse",
    "TokenUsage",
    "OpenAICompatibleClient",
    "get_llm_client",
    "PromptBuilder",
    "FeedbackBuilder",
    "ErrorParser",
    "ExecutionFeedbackGenerator",
    "CoverageAnalyzer",
    "Mutator",
    "MutationTester",
    "MutationFeedbackGenerator",
    "HallucinationFilter",
    "FilterResult",
    "FilterStats",
    "FlaggedTest",
    "RemovedTest",
    "TestCaseInfo",
    "JointSelector",
    "CandidateTest",
    "GreedyStep",
    "SelectionResult",
    "SelectionComparison",
    "compare",
]
