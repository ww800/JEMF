"""
实验配置档案表（步骤 33～42，阶段三）
=====================================
用一份集中的 profile 表驱动 B1～B8 八组配置，保证八组实验
"同评测集、同模型、同种子、同指标口径"，避免在业务代码中散落开关。

设计原则：
1. 所有实验开关、轮次预算、Prompt 模式、评分权重均在此定义；
2. core/pipeline.py、scripts/run_experiment.py 只读取 profile，不硬编码开关；
3. B7 以 approx_sota=True 明确标注"按 MuTAP 原文机制近似实现"，
   不与本文方法的变异通道消融（B6）混为一谈；
4. B4 为人工测试效果上界参考，primary_comparison=False，不参与显著性检验。
"""

from __future__ import annotations

from typing import Dict, Optional

from pydantic import BaseModel, Field


# ============================================================
# 0. 可复用的 Prompt 文本（全部集中在本配置层）
# ============================================================
COT_GUIDANCE: str = (
    "请先完成思维链分析，再输出测试代码：\n"
    "1. 分析被测方法的分支结构、循环、异常抛出点与边界条件；\n"
    "2. 列出每个分支对应的正常值、边界值与异常值；\n"
    "3. 为每个分支逐条设计 pytest 用例；\n"
    "4. 最后只输出 ```python 包裹的完整测试代码。"
)

B7_MUTANT_INJECTION_GUIDANCE: str = (
    "MuTAP 式近似 Prompt：仅针对下列未能杀死的存活变异体补充测试，"
    "每轮固定轮次迭代，只做变异体定向补强，不做覆盖率补全。"
)

H2_REINFORCE_HEADER: str = (
    "以下测试被幻觉过滤器标记为'待补强'（H2 家族），"
    "请在本次变异精化中一并补强其断言："
)

# 统一多轮择优准则：八组使用同一套权重，避免"择优标准因组而异"引入混淆。
# 论文未对各组分别定义最优轮次口径，故取四指标等权，最简且可复现。
UNIFIED_SCORE_WEIGHTS: Dict[str, float] = {
    "statement_coverage": 0.25,
    "branch_coverage": 0.25,
    "executable_rate": 0.25,
    "mutation_score": 0.25,
}


# ============================================================
# 1. Profile 数据模型
# ============================================================
class ProfileConfig(BaseModel):
    """单组实验配置的完整开关组合"""

    config_name: str = Field(description="实验配置名：B1～B8")
    display_name: str = Field(description="展示名（汇总表/论文表头）")
    description: str = Field(default="", description="配置说明")
    source: str = Field(
        default="llm",
        description="测试来源：llm（LLM 生成）/ pynguin（Pynguin 生成）/ manual（人工测试）",
    )
    prompt_mode: str = Field(
        default="zero_shot",
        description="初始生成 Prompt 模式：zero_shot / cot / not_applicable",
    )
    cot_guidance: str = Field(default="", description="CoT 模式下追加的思维链引导文本")

    # ---- 主流程能力开关（全部由本表驱动） ----
    enable_filter: bool = Field(default=False, description="是否启用幻觉过滤（静态过滤环节）")
    enable_routing: bool = Field(default=False, description="是否启用双通道启发式路由 R1～R4")
    enable_execution_feedback: bool = Field(default=False, description="是否启用执行反馈闭环")
    enable_mutation_feedback: bool = Field(default=False, description="是否启用变异反馈闭环")
    enable_joint_selection: bool = Field(default=False, description="是否启用联合筛选")
    h2_flag_feedback: bool = Field(
        default=False,
        description="是否把 H2 待补强标记回流到变异精化 Prompt",
    )

    # ---- 轮次与终止条件 ----
    max_exec_rounds: Optional[int] = Field(default=None, description="执行通道最大轮次")
    max_mutation_rounds: Optional[int] = Field(default=None, description="变异通道最大轮次")
    max_total_rounds: Optional[int] = Field(default=None, description="双通道总轮次上限")
    no_improve_limit: Optional[int] = Field(default=None, description="执行通道连续无提升上限")
    mutation_no_improve_limit: Optional[int] = Field(
        default=None, description="变异通道连续无提升上限"
    )
    fixed_rounds: bool = Field(
        default=False, description="是否固定轮次迭代（B7 MuTAP 式近似，关闭提前停止）"
    )
    mutation_feedback_mode: str = Field(
        default="extended", description="变异反馈 Prompt 模式：extended / basic"
    )

    # ---- 指标口径 ----
    score_weights: Dict[str, float] = Field(
        default_factory=lambda: {
            "statement_coverage": 1.0 / 3.0,
            "branch_coverage": 1.0 / 3.0,
            "executable_rate": 1.0 / 3.0,
            "mutation_score": 0.0,
        },
        description="多轮择优评分权重：SC / BC / ER / MS",
    )
    measure_hallucination: bool = Field(
        default=True, description="是否计算 HR（非 LLM 来源按论文口径记为 0）"
    )
    token_cost_zero: bool = Field(
        default=False, description="TC 是否强制记为 0（Pynguin / 人工测试无 LLM 调用）"
    )

    # ---- 实验定位与外部方法标注 ----
    approx_sota: bool = Field(
        default=False, description="是否为外部同类方法的机制近似实现（B7）"
    )
    primary_comparison: bool = Field(
        default=True, description="是否参与主对比结论的显著性检验（B4 为效果上界参考）"
    )
    b7_prompt_guidance: str = Field(default="", description="B7 每轮变异注入 Prompt 的前置说明")
    h2_reinforce_header: str = Field(default="", description="H2 待补强信息注入变异 Prompt 的标题")
    execution_fallback_prompt: str = Field(
        default="测试执行未通过但未能解析出具体失败用例，请重新生成可运行的 pytest 测试代码。",
        description="执行反馈生成器无失败详情时的兜底提示",
    )

    # ---- 外部工具参数 ----
    pynguin_timeout_seconds: int = Field(default=300, gt=0, description="Pynguin 单次生成超时")
    pynguin_search_time: int = Field(
        default=60,
        gt=0,
        description="Pynguin 搜索时长（秒）；官方默认 600s，本地实验需显式收敛",
    )
    pynguin_output_dir: str = Field(
        default="outputs/experiments/pynguin", description="Pynguin 输出目录（相对项目根）"
    )
    manual_tests_dir: str = Field(
        default="data/manual_tests", description="人工测试目录（相对项目根）"
    )

    @property
    def mode(self) -> str:
        """流程模式：none / execution / mutation / dual"""
        if self.enable_routing and self.enable_execution_feedback and self.enable_mutation_feedback:
            return "dual"
        if self.enable_execution_feedback:
            return "execution"
        if self.enable_mutation_feedback:
            return "mutation"
        return "none"

    @property
    def channel_label(self) -> str:
        """单轮记录的默认通道标签（无反馈闭环时使用）"""
        if self.source == "pynguin":
            return "pynguin"
        if self.source == "manual":
            return "manual"
        return "initial"


# ============================================================
# 2. B1～B8 配置档案表（唯一事实来源）
# ============================================================
PROFILES: Dict[str, ProfileConfig] = {
    "B1": ProfileConfig(
        config_name="B1",
        display_name="Zero-shot",
        description="单轮初始生成，无任何反馈、过滤与筛选",
        source="llm",
        prompt_mode="zero_shot",
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    "B2": ProfileConfig(
        config_name="B2",
        display_name="CoT",
        description="仅初始 Prompt 增加思维链引导，其余执行链路与 B1 完全一致",
        source="llm",
        prompt_mode="cot",
        cot_guidance=COT_GUIDANCE,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    "B3": ProfileConfig(
        config_name="B3",
        display_name="Pynguin",
        description="Pynguin 自动测试生成，不调用 LLM，TC 记为 0",
        source="pynguin",
        prompt_mode="not_applicable",
        measure_hallucination=False,
        token_cost_zero=True,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
        # 复杂样本上 Pynguin 启动/fork worker 可能超过默认 300s（实测 dft 卡满 300s）；
        # 按上机清单建议放宽到 900s，避免基线因工具超时而非方法原因失败。
        pynguin_timeout_seconds=900,
    ),
    "B4": ProfileConfig(
        config_name="B4",
        display_name="人工测试上界",
        description="人工测试效果上界参考，不参与主对比显著性检验，TC=0",
        source="manual",
        prompt_mode="not_applicable",
        measure_hallucination=False,
        token_cost_zero=True,
        primary_comparison=False,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    "B5": ProfileConfig(
        config_name="B5",
        display_name="执行反馈",
        description="仅执行反馈闭环（本文方法的执行通道消融）",
        source="llm",
        prompt_mode="zero_shot",
        enable_execution_feedback=True,
        max_exec_rounds=5,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    "B6": ProfileConfig(
        config_name="B6",
        display_name="变异反馈",
        description="仅变异反馈闭环（本文方法的变异通道消融）",
        source="llm",
        prompt_mode="zero_shot",
        enable_mutation_feedback=True,
        max_mutation_rounds=3,
        mutation_feedback_mode="extended",
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    "B7": ProfileConfig(
        config_name="B7",
        display_name="MuTAP 式（近似）",
        description="外部同类方法近似：固定轮次、仅存活变异体注入、无执行反馈/过滤/筛选",
        source="llm",
        prompt_mode="zero_shot",
        enable_mutation_feedback=True,
        max_mutation_rounds=3,
        fixed_rounds=True,
        mutation_feedback_mode="basic",
        approx_sota=True,
        b7_prompt_guidance=B7_MUTANT_INJECTION_GUIDANCE,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    "B8": ProfileConfig(
        config_name="B8",
        display_name="本文方法（全流程）",
        description="幻觉过滤 + 双通道路由 + 执行/变异闭环 + 联合筛选",
        source="llm",
        prompt_mode="zero_shot",
        enable_filter=True,
        enable_routing=True,
        enable_execution_feedback=True,
        enable_mutation_feedback=True,
        enable_joint_selection=True,
        h2_flag_feedback=True,
        max_total_rounds=8,
        mutation_feedback_mode="extended",
        h2_reinforce_header=H2_REINFORCE_HEADER,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    # ---- 步骤 56/57：阶段六消融配置（从 B8 派生，仅单开关不同） ----
    # B9 = JEMF w/o HF：关闭幻觉过滤，其余开关与 B8 完全一致；
    # primary_comparison=False → 不进主对比显著性检验，但进 summary 表。
    "B9": ProfileConfig(
        config_name="B9",
        display_name="JEMF w/o HF",
        description="消融 A：与 B8 完全相同，仅 enable_filter=False（关闭幻觉过滤）",
        source="llm",
        prompt_mode="zero_shot",
        enable_filter=False,
        enable_routing=True,
        enable_execution_feedback=True,
        enable_mutation_feedback=True,
        enable_joint_selection=True,
        h2_flag_feedback=True,
        max_total_rounds=8,
        mutation_feedback_mode="extended",
        h2_reinforce_header=H2_REINFORCE_HEADER,
        primary_comparison=False,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
    # B10 = JEMF w/o Selection：关闭联合筛选，其余开关与 B8 完全一致。
    "B10": ProfileConfig(
        config_name="B10",
        display_name="JEMF w/o Selection",
        description="消融 B：与 B8 完全相同，仅 enable_joint_selection=False（关闭联合筛选）",
        source="llm",
        prompt_mode="zero_shot",
        enable_filter=True,
        enable_routing=True,
        enable_execution_feedback=True,
        enable_mutation_feedback=True,
        enable_joint_selection=False,
        h2_flag_feedback=True,
        max_total_rounds=8,
        mutation_feedback_mode="extended",
        h2_reinforce_header=H2_REINFORCE_HEADER,
        primary_comparison=False,
        score_weights=dict(UNIFIED_SCORE_WEIGHTS),
    ),
}


# ============================================================
# 3. 对外访问函数
# ============================================================
def get_profile(config_name: str) -> ProfileConfig:
    """
    按配置名获取 profile（大小写不敏感）。

    异常:
        KeyError: 配置名不在 B1～B8 表中
    """
    key = str(config_name).strip().upper()
    if key not in PROFILES:
        raise KeyError(f"未知实验配置: {config_name}（可选: {', '.join(PROFILES)}）")
    return PROFILES[key]


def list_profiles() -> list[str]:
    """返回全部配置名（按 B1～B8 顺序）"""
    return list(PROFILES.keys())


__all__ = [
    "ProfileConfig",
    "PROFILES",
    "UNIFIED_SCORE_WEIGHTS",
    "get_profile",
    "list_profiles",
    "COT_GUIDANCE",
    "B7_MUTANT_INJECTION_GUIDANCE",
    "H2_REINFORCE_HEADER",
]
