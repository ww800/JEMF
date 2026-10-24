"""
提示构造模块
=====================================
根据解析结果动态构造 LLM 提示词：
- 代码上下文注入
- Few-shot 示例选择（预留）
- 历史反馈注入（迭代修正，预留步骤12-14扩展）
- 支持多轮对话模板

三层固定文本结构：
1. 角色设定 — 指示 LLM 扮演专业 Python 单元测试工程师
2. 输出约束 — 代码格式、命名规范、依赖限制、断言要求
3. 覆盖要求 — 正常分支 / 异常分支 / 边界值

各层文本定义为独立方法，方便子类继承重写。
"""

from config.config import get_settings
from config.constants import TEST_FILE_PATTERN, TEST_FUNC_PATTERN
from config.template_config import get_template_config


# ============================================================
# PromptBuilder：基础提示词构建器
# ============================================================
class PromptBuilder:
    """
    基础 Prompt 模板构建器。

    为被测 Python 函数生成标准化的 LLM 提示词。
    采用三层固定文本 + 动态代码拼接的结构，易于后续步骤扩展
    （步骤12-14将添加执行反馈、变异反馈等动态信息）。
    """

    # --------------------------------------------------------
    # 第一层：角色设定（固定文本）
    # --------------------------------------------------------
    ROLE_PROMPT: str = (
        "你是一位专业的 Python 单元测试工程师，"
        "精通 pytest 测试框架，具备丰富的测试用例设计经验。"
        "你的任务是为给定的 Python 函数编写高质量的单元测试。"
    )

    # --------------------------------------------------------
    # 第二层：输出约束（固定文本）
    # --------------------------------------------------------
    OUTPUT_CONSTRAINT: str = (
        "输出要求：\n"
        "1. 仅输出 ```python 包裹的完整可运行代码，不包含任何解释文字。\n"
        "2. 测试文件和测试函数遵循 pytest 命名规范：文件名以 test_ 开头，函数名以 test_ 开头。\n"
        "3. 不要引入被测代码以外的额外依赖，仅使用 Python 标准库和 pytest。\n"
        "4. 每个测试用例使用清晰的 assert 断言，断言表达式应具有明确的语义。"
    )

    # --------------------------------------------------------
    # 第三层：覆盖要求（固定文本）
    # --------------------------------------------------------
    COVERAGE_REQUIREMENT: str = (
        "覆盖要求：\n"
        "1. 覆盖所有正常逻辑分支，确保核心功能正确。\n"
        "2. 覆盖所有异常分支，验证错误输入和异常情况下的行为。\n"
        "3. 覆盖边界值，包括空值、零值、最大/最小值等临界情况。"
    )

    def __init__(self) -> None:
        """
        初始化，从全局配置读取模型参数（如温度、token 限制等）。
        不硬编码任何配置项，全部通过 get_settings() 获取。
        """
        settings = get_settings()
        self._model_name: str = settings.model.model_name
        self._temperature: float = settings.model.temperature
        self._max_tokens: int = settings.model.max_tokens

    # --------------------------------------------------------
    # 各层文本构建方法（独立定义，方便子类重写）
    # 步骤14参数化：话术从 template_config 读取，类属性作为兜底默认值
    # --------------------------------------------------------
    def build_role_section(self) -> str:
        """构建第一层：角色设定文本。子类可重写以自定义角色。"""
        return get_template_config().role_initial

    def build_constraint_section(self) -> str:
        """
        构建第二层：输出约束文本（步骤14参数化）。

        通用约束话术（只输出代码/无额外依赖/必须通过pytest）从
        template_config 读取；命名规范引用 constants 中的命名常量，
        避免多处硬编码漂移。
        """
        tc = get_template_config()
        return (
            "输出要求：\n"
            f"1. 仅输出 ```python 包裹的完整可运行代码，{tc.constraint_code_only}。\n"
            f"2. 测试文件和测试函数遵循 pytest 命名规范："
            f"文件名匹配 {TEST_FILE_PATTERN}，函数名匹配 {TEST_FUNC_PATTERN}。\n"
            f"3. {tc.constraint_no_extra_deps}，仅使用 Python 标准库和 pytest。\n"
            f"4. 每个测试用例使用清晰的 assert 断言；{tc.constraint_pass_pytest}。"
        )

    def build_coverage_section(self) -> str:
        """构建第三层：覆盖要求文本。子类可重写以自定义覆盖策略。"""
        return self.COVERAGE_REQUIREMENT

    def build_code_section(self, target_code: str) -> str:
        """
        构建动态部分：被测代码片段。
        用 markdown 代码块包裹，标注语言为 python。
        """
        return f"被测代码如下：\n```python\n{target_code}\n```"

    # --------------------------------------------------------
    # 核心方法：拼接完整提示词
    # --------------------------------------------------------
    def build_base_prompt(self, target_code: str) -> str:
        """
        构建基础提示词：三层固定文本 + 动态被测代码。

        参数:
            target_code: 被测函数的源代码字符串

        返回:
            完整的提示词字符串，各层之间用空行分隔
        """
        sections: list[str] = [
            self.build_role_section(),
            self.build_constraint_section(),
            self.build_coverage_section(),
            self.build_code_section(target_code),
        ]
        return "\n\n".join(sections)

    def build_prompt_with_context(
        self,
        target_code: str,
        context: dict | None = None,
    ) -> str:
        """
        构建带额外上下文的提示词（预留扩展接口）。

        当前阶段直接调用 build_base_prompt。
        后续步骤12-14将通过 context 参数注入执行反馈、变异反馈等信息，
        子类可重写此方法实现多轮迭代提示。

        参数:
            target_code: 被测函数的源代码字符串
            context: 额外上下文字典（如函数名、参数列表、历史反馈等），可选

        返回:
            完整的提示词字符串
        """
        return self.build_base_prompt(target_code)

    @property
    def model_name(self) -> str:
        """当前配置的模型名称"""
        return self._model_name

    @property
    def temperature(self) -> float:
        """当前配置的生成温度"""
        return self._temperature


# ============================================================
# 测试入口
# ============================================================
if __name__ == "__main__":
    # 示例被测函数
    sample_code = """def divide(a, b):
    if b == 0:
        raise ValueError("除数不能为零")
    return a / b"""

    builder = PromptBuilder()

    print(f"模型: {builder.model_name}")
    print(f"温度: {builder.temperature}")
    print(f"{'=' * 60}")
    print("生成的提示词：")
    print(f"{'=' * 60}")
    prompt = builder.build_base_prompt(sample_code)
    print(prompt)
    print(f"{'=' * 60}")

    # 测试带上下文的调用（当前等同于 build_base_prompt）
    prompt_with_ctx = builder.build_prompt_with_context(
        sample_code,
        context={"func_name": "divide", "params": ["a", "b"]},
    )
    print(f"\n带上下文调用结果与基础提示词一致: {prompt == prompt_with_ctx}")
