"""
代码上下文对象
=====================================
结构化封装被测代码的上下文信息，供提示构造、幻觉过滤、
变异反馈等下游模块消费。

字段填充节奏（对齐实验步骤）：
- 步骤9（基础语法解析）：function_name / arguments / loc / identifiers
- 步骤10（分支与异常提取）：branches / raises
- 步骤11（复杂度计算与打标）：cyclomatic_complexity / complexity_level
"""

from pydantic import BaseModel, Field


# ============================================================
# 嵌套模型（步骤10 填充，此处先定义结构）
# ============================================================
class BranchInfo(BaseModel):
    """分支节点信息：记录控制流节点的位置、类型与条件"""

    lineno: int = Field(description="分支语句所在行号")
    branch_type: str = Field(
        default="",
        description="分支类型：if/elif/else/for/while/try/except/finally/with/ifexp",
    )
    condition_text: str | None = Field(
        default=None,
        description="条件表达式源码（If/While 为条件，For 为 'target in iter'，Try/With 为 None）",
    )
    has_else: bool = Field(default=False, description="是否带有 else 分支")
    parent_branch_lineno: int | None = Field(
        default=None,
        description="父分支行号（当前分支嵌套在另一分支体内时记录，顶层为 None）",
    )


class RaiseInfo(BaseModel):
    """异常抛出节点信息：记录 raise 语句的异常类型、位置与消息"""

    exception_name: str = Field(description="抛出的异常类型名，如 ValueError")
    lineno: int = Field(description="raise 语句所在行号")
    message_text: str | None = Field(
        default=None,
        description="raise 携带的字符串消息（仅当参数为字符串常量时提取）",
    )


# ============================================================
# 函数上下文主模型
# ============================================================
class FunctionContext(BaseModel):
    """
    被测函数的结构化上下文。

    步骤9 填充：function_name / arguments / loc / identifiers
    步骤10 填充：branches / raises（当前默认空列表）
    步骤11 填充：cyclomatic_complexity / complexity_level（当前为默认值）
    """

    # ---- 步骤9：基础语法解析 ----
    function_name: str = Field(description="目标函数名")
    arguments: list[str] = Field(
        default_factory=list,
        description="参数名称列表（不含 self/cls；*args 加 * 前缀，**kwargs 加 ** 前缀）",
    )
    loc: int = Field(default=0, description="函数有效代码行数（不含空行）")
    identifiers: set[str] = Field(
        default_factory=set,
        description="合法标识符集合（函数名/参数/局部变量/属性名/调用名/import 引入名/类名/异常类型名），"
        "供幻觉过滤规则1（标识符存在性检查）消费",
    )

    # ---- 步骤10：分支与异常提取（预留，默认空） ----
    branches: list[BranchInfo] = Field(
        default_factory=list,
        description="分支节点列表（由步骤10填充）",
    )
    raises: list[RaiseInfo] = Field(
        default_factory=list,
        description="异常抛出列表（由步骤10填充）",
    )

    # ---- 步骤11：复杂度计算与打标（预留，默认值） ----
    cyclomatic_complexity: int = Field(
        default=1,
        description="圈复杂度（由步骤11填充，默认 1 = 无判定节点）",
    )
    complexity_level: str = Field(
        default="未计算",
        description="复杂度等级标签：简单/中等/复杂（由步骤11填充）",
    )
