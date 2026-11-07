"""
模板参数化配置（步骤14：模板参数化改造）
=====================================
将 prompt_builder / feedback_builder 中所有约束文本、阈值、
角色话术集中管理，支持：

- 统一修改：改一处配置，所有模板同步生效
- 功能开关：enable_* 字段支持运行时关闭某类模板
- 动态调整：reload_template_config() 运行时覆盖参数
- 错误码覆盖：error_code_overrides 自定义映射（变更13扩展点）

对应变更13的 Token 统计前置准备和步骤25的精确统计。
"""

from pydantic import BaseModel, Field


class TemplateConfig(BaseModel):
    """模板体系总配置"""

    # ========== 模板版本（步骤14：实验可追溯） ==========
    prompt_version: str = Field(
        default="v1.0",
        description="Prompt 模板版本号，写入日志用于结果可追溯",
    )

    # ========== 通用约束话术 ==========
    constraint_code_only: str = Field(
        default="只输出代码，不要包含解释性文字、markdown代码块标记外的任何文本",
        description="通用约束：只输出代码",
    )
    constraint_no_extra_deps: str = Field(
        default="不要引入被测代码之外的额外依赖",
        description="通用约束：不引入额外依赖",
    )
    constraint_pass_pytest: str = Field(
        default="生成的测试代码必须能通过 pytest 执行",
        description="通用约束：必须通过pytest",
    )

    # ========== 初始生成模板参数 ==========
    initial_coverage_requirement: str = Field(
        default=(
            "覆盖要求：\n"
            "1. 覆盖所有正常逻辑分支，确保核心功能正确。\n"
            "2. 覆盖所有异常分支，验证错误输入和异常情况下的行为。\n"
            "3. 覆盖边界值，包括空值、零值、最大/最小值等临界情况。"
        ),
        description="初始生成模板的覆盖要求话术",
    )

    # ========== 角色设定话术 ==========
    role_initial: str = Field(
        default="你是一个 Python 单元测试生成专家。请根据被测代码生成高质量的 pytest 单元测试。",
        description="初始生成角色设定",
    )
    role_fix: str = Field(
        default="你是一个 Python 单元测试修复专家。当前生成的测试代码执行失败，请根据下方错误信息修复测试代码。",
        description="运行失败修复角色设定",
    )
    role_coverage: str = Field(
        default="你是一个 Python 单元测试增强专家。当前测试代码的覆盖率未达到目标，请补充测试用例以覆盖未覆盖的代码路径。",
        description="覆盖率补充角色设定",
    )
    role_mutation: str = Field(
        default="你是一个 Python 单元测试增强专家，专精于变异测试。当前测试用例未能杀死一个变异体，请分析变异体的语义差异并生成新的测试用例来杀死它。",
        description="变异反馈角色设定",
    )

    # ========== 执行反馈模板参数 ==========
    fix_max_rounds: int = Field(default=5, description="执行反馈最大修复轮次（与 IterationConfig.max_exec_rounds 对齐）")
    fix_output_constraints: list[str] = Field(
        default_factory=lambda: [
            "只输出修复后的完整测试代码，不要包含解释性文字",
            "保持原有测试结构不变，只修改导致失败的部分",
            "不要引入被测代码之外的额外依赖",
            "修复后的代码必须能通过 pytest 执行",
        ],
        description="运行失败修复模板的输出约束列表",
    )
    fix_repair_requirements: list[str] = Field(
        default_factory=lambda: [
            "仔细分析报错日志，定位失败原因（断言错误、导入缺失、语法错误、异常不匹配等）。",
            "针对性修复测试代码逻辑或导入错误，不要修改被测函数本身。",
            "保留原有有效的测试用例，仅修复或替换有问题的部分。",
            "修复后需重新覆盖正常逻辑分支、所有异常分支和边界值。",
        ],
        description="运行失败修复模板的修复要求列表",
    )

    # ========== 覆盖率补充模板参数 ==========
    coverage_target_default: float = Field(default=0.8, description="默认覆盖率目标")
    coverage_output_constraints: list[str] = Field(
        default_factory=lambda: [
            "只输出新增的测试函数代码，不要重复已有测试",
            "每个未覆盖的分支至少生成一个测试用例",
            "新增测试必须能通过 pytest 执行",
            "不要引入额外依赖",
        ],
        description="覆盖率补充模板的输出约束列表",
    )

    # ========== 变异反馈模板参数 ==========
    mutation_max_rounds: int = Field(default=3, description="变异反馈最大轮次")
    mutation_output_constraints: list[str] = Field(
        default_factory=lambda: [
            "只输出新增的测试函数代码，不要修改已有测试",
            "新测试必须能区分原始代码和变异代码的执行结果",
            "针对变异位置的逻辑分支设计断言",
            "不要引入额外依赖",
            "如果变异体是等价变异体（语义不变），输出 '# EQUIVALENT_MUTANT' 并说明原因",
        ],
        description="变异反馈模板的输出约束列表",
    )

    # ========== 阈值参数 ==========
    token_estimate_max: int = Field(default=4000, description="Prompt最大估算Token数")
    context_truncate_max: int = Field(default=2000, description="上下文截断上限(字符)")
    error_log_raw_max_chars: int = Field(
        default=2000, description="报错日志 raw_output 截断上限(字符)，步骤14迁移"
    )
    error_log_stderr_max_chars: int = Field(
        default=1000, description="报错日志 raw_stderr 截断上限(字符)，步骤14迁移"
    )
    mutation_test_timeout_seconds: int = Field(
        default=30, description="单个变异体 pytest 执行超时(秒)，超时按杀死处理"
    )
    complexity_simple_threshold: int = Field(default=3, description="圈复杂度'简单'上限")
    complexity_medium_threshold: int = Field(default=6, description="圈复杂度'中等'上限(≥7为复杂)")

    # ========== 变异测试抽样（步骤21：控制实验成本） ==========
    enable_mutation_sampling: bool = Field(
        default=True, description="是否启用变异体抽样（关闭则执行全部变异体）"
    )
    mutation_sampling_ratio: float = Field(
        default=0.3, ge=0.0, le=1.0, description="抽样比例（默认 30%）"
    )
    mutation_sampling_min_count: int = Field(
        default=20, ge=1, description="抽样最少变异体数量（默认 20）"
    )

    # ========== 变异反馈模式（步骤23：基础版/扩展版双模式） ==========
    mutation_feedback_mode: str = Field(
        default="extended",
        description="变异反馈模式：basic（精简定向）/ extended（完整三层模板）",
    )

    # ========== 功能开关 ==========
    enable_mutation_feedback: bool = Field(default=True, description="是否启用变异反馈模板")
    enable_coverage_prompt: bool = Field(default=True, description="是否启用覆盖率补充模板")
    enable_error_code_routing: bool = Field(default=True, description="是否启用结构化错误码(供步骤15路由)")
    enable_batch_mutation: bool = Field(default=True, description="是否启用批量变异反馈")
    enable_token_truncation: bool = Field(default=True, description="是否启用Token估算与截断")

    # ========== 错误码映射覆盖(高级) ==========
    error_code_overrides: dict[str, str] = Field(
        default_factory=dict,
        description="错误类型到错误码的自定义映射覆盖，如 {'CustomError': 'E999'}",
    )


# 全局单例
template_config = TemplateConfig()


def get_template_config() -> TemplateConfig:
    """获取模板配置单例"""
    return template_config


def reload_template_config(**overrides) -> TemplateConfig:
    """运行时重新加载配置（用于测试或动态调整）"""
    global template_config
    template_config = TemplateConfig(**overrides)
    return template_config
