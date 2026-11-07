"""
测试结果与评估报告对象
=====================================
结构化封装执行反馈、变异测试等环节流转的数据对象。

当前包含：
- MutationInfo：变异体信息（步骤13，对应变更10缺陷注入口径），
  供 feedback_builder 变异反馈模板与步骤18-20 变异测试模块消费。
"""

from pydantic import BaseModel, Field
from typing import Any, Optional


class MutationInfo(BaseModel):
    """
    变异体信息模型（变更10：缺陷注入口径）。

    描述一个变异体的完整元数据：
    - 来源：由哪个变异算子（operator）在哪个位置（location）产生
    - 内容：原始代码片段与变异后代码片段
    - 状态：等价变异体标记 + 杀死状态（killed/alive/equivalent）

    等价变异体在反馈阶段即标记，避免后续联合筛选误判。
    """

    mutant_id: str = Field(description="变异体唯一标识，如 'M001'")
    operator: str = Field(
        description="变异算子，如 AOR（算术运算符替换）/ LCR（逻辑常量替换）/ ROR（关系运算符替换）"
    )
    location: str = Field(description="变异位置描述，如 '第12行 if条件'")
    original_code: str = Field(description="原始代码片段")
    mutated_code: str = Field(description="变异后代码片段")
    is_equivalent: bool = Field(
        default=False,
        description="是否为等价变异体（语义不变的变异，变更10口径）",
    )
    kill_status: str = Field(
        default="alive",
        description="杀死状态：killed / alive / equivalent",
    )


class ErrorParseResult(BaseModel):
    """
    报错解析结果（步骤15，方案A：复用步骤12错误码）。

    描述一条 pytest 执行报错的完整解析结果，
    被步骤16（执行反馈生成器）和后续步骤15路由直接消费。
    """

    error_type: str = Field(description="错误类型名，如 'AssertionError'")
    error_message: str = Field(description="错误详情文本")
    test_name: str = Field(description="失败的测试用例名")
    line_number: Optional[int] = Field(default=None, description="报错行号（若能提取）")
    error_code: str = Field(description="结构化错误码，如 'E101'")
    severity: str = Field(description="分级标注：致命 / 严重 / 轻微")
    traceback_snippet: Optional[str] = Field(default=None, description="traceback 摘要")


class ExecutionFeedbackResult(BaseModel):
    """
    执行反馈生成结果（步骤16，执行反馈生成器输出）。

    由 ExecutionFeedbackGenerator 产出，
    被步骤26主流程状态机直接消费。
    """

    feedback_text: str = Field(description="最终反馈文本（基础版精简 / 扩充版为完整修复 prompt）")
    error_code: str = Field(description="结构化错误码（如 'E101'）")
    severity: str = Field(description="分级标注：致命 / 严重 / 轻微")
    line_number: Optional[int] = Field(default=None, description="报错行号")
    mode: str = Field(description="反馈模式：'basic' / 'extended'")
    parsed_error: Optional[ErrorParseResult] = Field(default=None, description="原始解析结果（扩充版保留便于路由复用）")


class BranchCoverageInfo(BaseModel):
    """单个分支的覆盖情况（步骤17，BranchExtractor + CoverageAnalyzer 联合输出）"""

    branch: Any = Field(description="步骤10的 BranchInfo 对象（Any 避免循环导入）")
    is_covered: bool = Field(description="该分支是否被测试覆盖")
    uncovered_line_numbers: list[int] = Field(
        default_factory=list, description="该分支内未覆盖的具体行号列表"
    )


class CoverageAnalysisResult(BaseModel):
    """
    覆盖率分析结果（步骤17，CoverageAnalyzer 输出）。

    行覆盖率 + 分支覆盖率双维度统计，
    未覆盖行映射到具体业务分支（if/elif/for/while/try/except），
    输出直接兼容步骤12的 build_coverage_prompt(uncovered_lines=, uncovered_branches=)。
    """

    total_lines: int = Field(description="被测代码有效总行数（剔除空行和注释）")
    covered_lines: int = Field(description="已覆盖有效行数")
    uncovered_lines: list[int] = Field(description="未覆盖的有效行号列表")
    line_coverage_rate: float = Field(description="行覆盖率 0.0 ~ 1.0")
    total_branches: int = Field(description="分支总数（来自 BranchExtractor）")
    covered_branches: int = Field(description="已覆盖分支数")
    uncovered_branches: list[BranchCoverageInfo] = Field(description="未覆盖分支详情")
    branch_coverage_rate: float = Field(description="分支覆盖率 0.0 ~ 1.0")
    mapped_uncovered_branches: list[dict] = Field(
        default_factory=list,
        description="供步骤12 build_coverage_prompt() 直接消费的格式，每个 dict 含 {line, branch_type, condition}",
    )


class MutationTestSummary(BaseModel):
    """
    变异测试执行汇总结果（步骤19，MutationTester 输出）。

    逐个变异体注入被测代码、运行测试、判断杀死状态后聚合统计，
    被步骤20（变异反馈生成器）和步骤26（主流程变异终止条件判断）直接消费。
    """

    total_mutants: int = Field(description="参与测试的变异体总数")
    killed_count: int = Field(description="被杀死的变异体数（测试失败）")
    survived_count: int = Field(description="存活变异体数（测试通过）")
    error_count: int = Field(description="执行出错的变异体数（语法错/运行异常，非杀死也非存活）")
    mutation_score: float = Field(
        description="变异杀死率 MS = killed / total × 100%（变更10：不做等价变异体排除；"
        "抽样开启时 total 为实际执行的抽样数）"
    )
    results: list[MutationInfo] = Field(description="更新 kill_status 后的完整变异体列表")
    execution_time_ms: float = Field(default=0.0, description="总执行耗时（毫秒）")
    sampling_enabled: bool = Field(default=False, description="本轮回合是否启用了变异体抽样（步骤21）")
    full_mutant_count: int = Field(default=0, description="抽样前的变异体总数（未抽样时等于 total_mutants）")
