"""
执行反馈/修复提示词构建器
=====================================
当 TestRunner 执行测试失败时，该模块负责将以下三部分信息：
- 原始被测代码
- LLM 生成的错误测试代码
- 执行报错日志（字符串或 TestRunner 返回的结构化 dict）

组装成结构化的修复提示词，交给 LLM 进行自我修复（Self-Repair），
形成"生成→执行→反馈→修复"的闭环。

三层固定文本结构：
1. 角色设定 — 指示 LLM 扮演专业 Python 单元测试修复专家
2. 输出约束 — 代码格式、命名规范、依赖限制、断言要求
3. 修复要求 — 分析报错原因、针对性修复、保留有效用例、重新覆盖分支

动态填充部分：
- 被测源代码（markdown python 代码块）
- 失败测试代码（markdown python 代码块）
- 执行失败详情/报错日志（markdown 代码块）
"""

import json
from typing import Optional

from config.config import get_settings


# ============================================================
# FeedbackBuilder：执行反馈/修复提示词构建器
# ============================================================
class FeedbackBuilder:
    """
    执行反馈/修复提示词构建器。

    在测试执行失败后，将被测代码、失败测试代码和报错信息
    组装为结构化修复提示词，驱动 LLM 进行自我修复。

    三层固定文本 + 动态填充的设计与 PromptBuilder 保持一致，
    便于后续步骤统一管理和扩展。
    """

    # --------------------------------------------------------
    # 第一层：角色设定（固定文本）
    # --------------------------------------------------------
    ROLE_PROMPT: str = (
        "你是一位专业的 Python 单元测试修复专家，"
        "精通 pytest 框架和深度调试技术。"
        "你的任务是分析失败的测试用例，修复其中的错误，"
        "使修复后的测试代码能够正确通过 pytest 执行。"
    )

    # --------------------------------------------------------
    # 第二层：输出约束（固定文本）
    # --------------------------------------------------------
    OUTPUT_CONSTRAINT: str = (
        "输出要求：\n"
        "1. 仅输出 ```python 包裹的完整可运行测试代码，不包含任何解释文字。\n"
        "2. 测试文件和测试函数遵循 pytest 命名规范：文件名以 test_ 开头，函数名以 test_ 开头。\n"
        "3. 不要引入被测代码以外的额外依赖，仅使用 Python 标准库和 pytest。\n"
        "4. 每个测试用例使用清晰的 assert 断言，断言表达式应具有明确的语义。"
    )

    # --------------------------------------------------------
    # 第三层：修复要求（固定文本）
    # --------------------------------------------------------
    REPAIR_REQUIREMENT: str = (
        "修复要求：\n"
        "1. 仔细分析报错日志，定位失败原因（断言错误、导入缺失、语法错误、异常不匹配等）。\n"
        "2. 针对性修复测试代码逻辑或导入错误，不要修改被测函数本身。\n"
        "3. 保留原有有效的测试用例，仅修复或替换有问题的部分。\n"
        "4. 修复后需重新覆盖正常逻辑分支、所有异常分支和边界值。"
    )

    def __init__(self) -> None:
        """
        初始化，从全局配置读取模型参数。
        不硬编码任何配置项，全部通过 get_settings() 获取。
        """
        settings = get_settings()
        self._model_name: str = settings.model.model_name
        self._temperature: float = settings.model.temperature
        self._max_tokens: int = settings.model.max_tokens

    # --------------------------------------------------------
    # 各层文本构建方法（独立定义，方便子类重写）
    # --------------------------------------------------------
    def build_role_section(self) -> str:
        """构建第一层：角色设定文本。子类可重写以自定义角色。"""
        return self.ROLE_PROMPT

    def build_constraint_section(self) -> str:
        """构建第二层：输出约束文本。子类可重写以自定义约束。"""
        return self.OUTPUT_CONSTRAINT

    def build_repair_section(self) -> str:
        """构建第三层：修复要求文本。子类可重写以自定义修复策略。"""
        return self.REPAIR_REQUIREMENT

    # --------------------------------------------------------
    # 动态填充部分构建方法
    # --------------------------------------------------------
    def build_target_code_section(self, target_code: str) -> str:
        """构建动态部分：被测源代码。"""
        return f"被测代码如下：\n```python\n{target_code}\n```"

    def build_failed_test_section(self, failed_test_code: str) -> str:
        """构建动态部分：失败的测试代码。"""
        return f"失败的测试代码如下：\n```python\n{failed_test_code}\n```"

    def build_error_log_section(self, error_log: str | dict) -> str:
        """
        构建动态部分：执行失败详情/报错日志。

        支持两种输入格式：
        - 字符串：直接作为日志文本嵌入
        - dict：TestRunner 返回的结构化结果，提取关键字段格式化后嵌入
        """
        formatted_log = self._format_error_log(error_log)
        return f"执行失败详情如下：\n```\n{formatted_log}\n```"

    # --------------------------------------------------------
    # 辅助方法：格式化报错日志
    # --------------------------------------------------------
    @staticmethod
    def _format_error_log(error_log: str | dict) -> str:
        """
        将报错信息格式化为可读字符串。

        参数:
            error_log: 字符串或 TestRunner 返回的结构化 dict

        返回:
            格式化后的纯文本字符串
        """
        # 如果是字符串，直接返回
        if isinstance(error_log, str):
            return error_log

        # 如果是字典（TestRunner 结构化结果），提取关键字段
        if isinstance(error_log, dict):
            lines: list[str] = []

            # 基本信息
            lines.append(f"全部通过: {error_log.get('passed', 'N/A')}")
            lines.append(f"总用例数: {error_log.get('total', 'N/A')}")
            lines.append(f"成功数: {error_log.get('passed_count', 'N/A')}")
            lines.append(f"失败数: {error_log.get('failed_count', 'N/A')}")
            lines.append(f"报错数: {error_log.get('errors_count', 'N/A')}")
            lines.append(f"退出码: {error_log.get('return_code', 'N/A')}")

            # 失败用例详情
            failures = error_log.get("failures", [])
            if failures:
                lines.append("")
                lines.append("失败用例详情：")
                for f in failures:
                    lines.append(f"  - 用例: {f.get('test_name', 'N/A')}")
                    lines.append(f"    类型: {f.get('error_type', 'N/A')}")
                    lines.append(f"    信息: {f.get('error_message', 'N/A')}")

                    # traceback 摘要
                    snippet = f.get("traceback_snippet", "")
                    if snippet:
                        lines.append(f"    traceback:")
                        for tb_line in snippet.splitlines():
                            lines.append(f"      {tb_line}")
            else:
                lines.append("")
                lines.append("失败用例详情: 无（可能是收集阶段报错）")

            # 原始输出（截断过长的输出）
            raw = error_log.get("raw_output", "")
            if raw:
                # 最多取 2000 字符，避免提示词过长
                truncated = raw[:2000]
                if len(raw) > 2000:
                    truncated += "\n...(输出已截断)"
                lines.append("")
                lines.append("原始 pytest 输出：")
                lines.append(truncated)

            # stderr 输出
            raw_err = error_log.get("raw_stderr", "")
            if raw_err:
                lines.append("")
                lines.append("stderr 输出：")
                lines.append(raw_err[:1000])

            return "\n".join(lines)

        # 其他类型，尝试 JSON 序列化
        try:
            return json.dumps(error_log, ensure_ascii=False, indent=2)
        except Exception:
            return str(error_log)

    # --------------------------------------------------------
    # 核心方法：拼接完整修复提示词
    # --------------------------------------------------------
    def build_repair_prompt(
        self,
        target_code: str,
        failed_test_code: str,
        error_log: str | dict,
    ) -> str:
        """
        构建完整的修复提示词：三层固定文本 + 三段动态填充。

        参数:
            target_code: 被测函数的源代码字符串
            failed_test_code: LLM 上轮生成的、执行失败的测试代码字符串
            error_log: 报错信息（字符串或 TestRunner 返回的结构化 dict）

        返回:
            完整的修复提示词字符串，各段之间用空行分隔
        """
        sections: list[str] = [
            # 三层固定文本
            self.build_role_section(),
            self.build_constraint_section(),
            self.build_repair_section(),
            # 三段动态填充
            self.build_target_code_section(target_code),
            self.build_failed_test_section(failed_test_code),
            self.build_error_log_section(error_log),
        ]
        return "\n\n".join(sections)

    def build_prompt_with_context(
        self,
        target_code: str,
        failed_test_code: str,
        error_log: str | dict,
        context: dict | None = None,
    ) -> str:
        """
        构建带额外上下文的修复提示词（预留扩展接口）。

        当前阶段直接调用 build_repair_prompt。
        后续步骤可通过 context 参数注入变异反馈、覆盖率信息等，
        子类可重写此方法实现多轮迭代修复。

        参数:
            target_code: 被测函数的源代码字符串
            failed_test_code: 失败的测试代码字符串
            error_log: 报错信息
            context: 额外上下文字典（如迭代轮次、历史反馈等），可选

        返回:
            完整的修复提示词字符串
        """
        return self.build_repair_prompt(target_code, failed_test_code, error_log)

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
    # 示例被测代码
    target = """def divide(a, b):
    if b == 0:
        raise ValueError("除数不能为零")
    return a / b"""

    # 示例失败测试代码（断言写错 + 缺少异常测试）
    failed_test = """import pytest
from target import divide

def test_divide_normal():
    assert divide(6, 3) == 3  # 正确

def test_divide_wrong():
    assert divide(6, 3) == 4  # 故意写错，会失败

def test_divide_by_zero():
    assert divide(1, 0) == 0  # 没用 pytest.raises，会报错
"""

    # 示例报错信息（模拟 TestRunner 返回的结构化 dict）
    mock_error_log = {
        "passed": False,
        "total": 3,
        "passed_count": 1,
        "failed_count": 1,
        "errors_count": 1,
        "failures": [
            {
                "test_name": "test_temp_xxx.py::test_divide_wrong",
                "error_type": "AssertionError",
                "error_message": "assert 2.0 == 4",
                "traceback_snippet": "    assert divide(6, 3) == 4\nAssertionError: assert 2.0 == 4",
            },
            {
                "test_name": "test_temp_xxx.py::test_divide_by_zero",
                "error_type": "ValueError",
                "error_message": "除数不能为零",
                "traceback_snippet": "    assert divide(1, 0) == 0\nValueError: 除数不能为零",
            },
        ],
        "raw_output": "===== 1 passed, 1 failed, 1 error in 0.05s =====",
        "raw_stderr": "",
        "return_code": 1,
    }

    builder = FeedbackBuilder()

    print(f"模型: {builder.model_name}")
    print(f"温度: {builder.temperature}")
    print(f"{'=' * 60}")
    print("生成的修复提示词：")
    print(f"{'=' * 60}")

    prompt = builder.build_repair_prompt(target, failed_test, mock_error_log)
    print(prompt)

    print(f"{'=' * 60}")
    print(f"\n提示词总长度: {len(prompt)} 字符")

    # 测试字符串格式的 error_log
    print(f"\n{'=' * 60}")
    print("测试字符串格式 error_log：")
    print(f"{'=' * 60}")

    prompt_str = builder.build_repair_prompt(
        target,
        failed_test,
        "E   AssertionError: assert 2.0 == 4\nE   assert 2.0 == 4",
    )
    print(f"字符串格式提示词长度: {len(prompt_str)} 字符")
