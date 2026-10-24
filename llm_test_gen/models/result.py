"""
测试结果与评估报告对象
=====================================
结构化封装执行反馈、变异测试等环节流转的数据对象。

当前包含：
- MutationInfo：变异体信息（步骤13，对应变更10缺陷注入口径），
  供 feedback_builder 变异反馈模板与步骤18-20 变异测试模块消费。
"""

from pydantic import BaseModel, Field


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
