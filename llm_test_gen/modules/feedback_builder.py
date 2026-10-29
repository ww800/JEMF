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
from enum import Enum
from typing import Optional

from config.config import get_settings
from config.template_config import get_template_config
from models.result import MutationInfo


# ============================================================
# 结构化错误码（步骤12扩展，对应变更13错误码映射表）
# ============================================================
class ErrorCode(str, Enum):
    """
    结构化错误码，供步骤15的 If-Else 启发式路由（变更3）直接消费。

    编码规则：
    - E0xx：语法与结构类错误
    - E1xx：断言与逻辑类错误
    - E2xx：运行时异常类错误
    - E3xx：超时与资源类错误
    - W0xx：覆盖率类警告
    - E999：未分类错误
    """

    # 语法与结构类
    SYNTAX_ERROR = "E001"           # 语法错误
    INDENTATION_ERROR = "E002"      # 缩进错误
    NAME_ERROR = "E003"             # 未定义名称
    IMPORT_ERROR = "E004"           # 导入错误

    # 断言与逻辑类
    ASSERTION_ERROR = "E101"        # 断言失败（测试逻辑问题）
    TYPE_ERROR = "E102"             # 类型错误
    VALUE_ERROR = "E103"            # 值错误
    ATTRIBUTE_ERROR = "E104"        # 属性不存在

    # 运行时异常类
    ZERO_DIVISION = "E201"          # 除零错误
    INDEX_ERROR = "E202"            # 索引越界
    KEY_ERROR = "E203"              # 键不存在
    FILE_NOT_FOUND = "E204"         # 文件不存在

    # 超时与资源类
    TIMEOUT_ERROR = "E301"          # 执行超时
    MEMORY_ERROR = "E302"           # 内存不足
    TIMEOUT = "E303"                # 新增：TimeoutError / 含 timeout 关键词（步骤15专用，方案A复用）

    # 覆盖率类
    COVERAGE_INSUFFICIENT = "W001"  # 覆盖率不足
    BRANCH_MISSED = "W002"          # 分支未覆盖
    LINE_MISSED = "W003"            # 行未覆盖

    # 其他
    UNKNOWN_ERROR = "E999"          # 未分类错误


def map_error_to_code(error_type: str, error_message: str = "") -> ErrorCode:
    """
    将 pytest 返回的 error_type / error_message 映射为结构化错误码。

    该映射是变更3（If-Else 启发式路由）的决策依据：
    步骤15的调度器根据返回的 ErrorCode 决定走"重新生成"还是"定向修复"通道。

    参数:
        error_type: pytest 解析出的错误类型名（如 "AssertionError"）
        error_message: 错误详情文本（用于覆盖率等关键词兜底判断）

    返回:
        对应的 ErrorCode 枚举值
    """
    # 步骤14参数化：自定义映射覆盖优先（变更13扩展点）
    overrides = get_template_config().error_code_overrides
    if error_type in overrides:
        return ErrorCode(overrides[error_type])

    # error_type 精确映射表
    type_mapping: dict[str, ErrorCode] = {
        # 语法与结构类
        "SyntaxError": ErrorCode.SYNTAX_ERROR,
        "IndentationError": ErrorCode.INDENTATION_ERROR,
        "TabError": ErrorCode.INDENTATION_ERROR,
        "NameError": ErrorCode.NAME_ERROR,
        "UnboundLocalError": ErrorCode.NAME_ERROR,
        "ImportError": ErrorCode.IMPORT_ERROR,
        "ModuleNotFoundError": ErrorCode.IMPORT_ERROR,
        # 断言与逻辑类
        "AssertionError": ErrorCode.ASSERTION_ERROR,
        "Failed": ErrorCode.ASSERTION_ERROR,  # pytest.fail() 触发
        "TypeError": ErrorCode.TYPE_ERROR,
        "ValueError": ErrorCode.VALUE_ERROR,
        "AttributeError": ErrorCode.ATTRIBUTE_ERROR,
        # 运行时异常类
        "ZeroDivisionError": ErrorCode.ZERO_DIVISION,
        "IndexError": ErrorCode.INDEX_ERROR,
        "KeyError": ErrorCode.KEY_ERROR,
        "FileNotFoundError": ErrorCode.FILE_NOT_FOUND,
        # 超时与资源类
        "TimeoutError": ErrorCode.TIMEOUT,       # 步骤15：专项通道 E303，优先于 E301
        "MemoryError": ErrorCode.MEMORY_ERROR,
        "RecursionError": ErrorCode.MEMORY_ERROR,
    }

    if error_type in type_mapping:
        return type_mapping[error_type]

    # 关键词兜底：timeout / 覆盖率
    combined = f"{error_type} {error_message}".lower()
    if "timeout" in combined or "超时" in combined:
        return ErrorCode.TIMEOUT
    if "coverage" in combined or "cov" in combined:
        return ErrorCode.COVERAGE_INSUFFICIENT
    if "syntax" in combined or "语法" in combined:
        return ErrorCode.SYNTAX_ERROR

    return ErrorCode.UNKNOWN_ERROR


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

    # --------------------------------------------------------
    # 步骤12扩展：运行失败修复模板（含行号锚定 + 错误码标注）
    # --------------------------------------------------------
    FIX_ROLE_PROMPT: str = (
        "你是一个 Python 单元测试修复专家。"
        "当前生成的测试代码执行失败，请根据下方错误信息修复测试代码。"
    )

    FIX_OUTPUT_CONSTRAINT: str = (
        "要求：\n"
        "1. 只输出修复后的完整测试代码，不要包含解释性文字\n"
        "2. 保持原有测试结构不变，只修改导致失败的部分\n"
        "3. 不要引入被测代码之外的额外依赖\n"
        "4. 修复后的代码必须能通过 pytest 执行"
    )

    def build_fix_prompt(
        self,
        test_code: str,
        error_info: dict,
        target_code: str | None = None,
        round_num: int = 1,
        max_rounds: int | None = None,
    ) -> str:
        """
        构建运行失败修复提示词（步骤12模板，步骤14参数化）。

        三层结构：角色设定 → 输出约束 → 错误详情+上下文。
        角色话术与约束列表从 template_config 读取，
        错误详情中嵌入结构化错误码（ErrorCode）与行号锚定。

        参数:
            test_code: 当前执行失败的测试代码
            error_info: 错误信息字典，结构：
                {
                    "error_type": str,         # 如 "AssertionError"
                    "error_message": str,      # 如 "assert 2.0 == 4"
                    "line": int | None,        # 失败行号
                    "traceback_snippet": str,  # traceback 摘要
                    "test_name": str           # 失败的测试名
                }
            target_code: 被测源代码（可选，提供则嵌入上下文）
            round_num: 当前修复轮次
            max_rounds: 最大修复轮次（None 时取 template_config.fix_max_rounds）

        返回:
            格式化后的修复提示词字符串
        """
        tc = get_template_config()
        if max_rounds is None:
            max_rounds = tc.fix_max_rounds

        error_type: str = error_info.get("error_type", "UnknownError")
        error_message: str = error_info.get("error_message", "")
        line: int | None = error_info.get("line")
        traceback_snippet: str = error_info.get("traceback_snippet", "")

        # 错误码映射（变更3路由依据，嵌入提示词帮助 LLM 理解错误类别）
        error_code = map_error_to_code(error_type, error_message)

        # 错误位置行号锚定话术
        line_text = f"第 {line} 行" if line is not None else "位置未知"

        # 第三层：错误详情 + 上下文（动态填充）
        detail_parts: list[str] = [f"第 {round_num}/{max_rounds} 轮修复", ""]

        if target_code:
            detail_parts.append(f"被测代码：\n```python\n{target_code}\n```\n")

        detail_parts.append(f"当前测试代码：\n```python\n{test_code}\n```\n")

        detail_parts.append(
            "错误信息：\n"
            f"- 错误类型：{error_type}（错误码：{error_code.value}）\n"
            f"- 错误位置：{line_text}\n"
            f"- 错误消息：{error_message}\n"
            f"- Traceback：\n{traceback_snippet or '（无 traceback 信息）'}\n\n"
            "请根据以上信息修复测试代码。"
        )

        sections: list[str] = [
            tc.role_fix,
            self._format_constraints(tc.fix_output_constraints),
            "\n".join(detail_parts),
        ]
        return "\n\n".join(sections)

    @staticmethod
    def _format_constraints(constraints: list[str]) -> str:
        """将约束列表格式化为"要求：\n1. ...\n2. ..."形式的文本"""
        numbered = "\n".join(f"{i}. {c}" for i, c in enumerate(constraints, 1))
        return f"要求：\n{numbered}"

    # --------------------------------------------------------
    # 步骤12扩展：覆盖率不足补充模板
    # --------------------------------------------------------
    COVERAGE_ROLE_PROMPT: str = (
        "你是一个 Python 单元测试增强专家。"
        "当前测试代码的覆盖率未达到目标，请补充测试用例以覆盖未覆盖的代码路径。"
    )

    COVERAGE_OUTPUT_CONSTRAINT: str = (
        "要求：\n"
        "1. 只输出新增的测试函数代码，不要重复已有测试\n"
        "2. 每个未覆盖的分支至少生成一个测试用例\n"
        "3. 新增测试必须能通过 pytest 执行\n"
        "4. 不要引入额外依赖"
    )

    def build_coverage_prompt(
        self,
        test_code: str,
        target_code: str,
        uncovered_lines: list[int],
        uncovered_branches: list[dict] | None = None,
        current_coverage: float = 0.0,
        target_coverage: float | None = None,
    ) -> str:
        """
        构建覆盖率不足时的补充测试提示词（步骤12模板，步骤14参数化）。

        三层结构：角色设定 → 输出约束 → 覆盖率详情+上下文。
        角色话术与约束列表从 template_config 读取。

        参数:
            test_code: 已有的测试代码
            target_code: 被测源代码
            uncovered_lines: 未覆盖的行号列表
            uncovered_branches: 未覆盖的分支列表，
                每个元素含 {"line": int, "branch_type": str, "condition": str}
            current_coverage: 当前覆盖率（0~1）
            target_coverage: 目标覆盖率（None 时取 template_config.coverage_target_default）

        返回:
            格式化后的补充测试提示词字符串

        异常:
            RuntimeError: 配置开关 enable_coverage_prompt 关闭时抛出
        """
        tc = get_template_config()
        if not tc.enable_coverage_prompt:
            raise RuntimeError("覆盖率补充模板已禁用")
        if target_coverage is None:
            target_coverage = tc.coverage_target_default

        # 未覆盖分支格式化
        if uncovered_branches:
            branch_lines = [
                f"  - 行 {b.get('line', '?')}: {b.get('branch_type', '?')}"
                + (f"（条件：{b.get('condition')}）" if b.get("condition") else "")
                for b in uncovered_branches
            ]
            branches_text = "\n".join(branch_lines)
        else:
            branches_text = "无"

        # 第三层：覆盖率详情 + 上下文（动态填充）
        detail_section: str = (
            f"当前覆盖率：{current_coverage:.1%}（目标：{target_coverage:.1%}）\n\n"
            f"被测代码：\n```python\n{target_code}\n```\n\n"
            f"已有测试代码：\n```python\n{test_code}\n```\n\n"
            f"未覆盖行号：{uncovered_lines}\n"
            f"未覆盖分支：\n{branches_text}\n\n"
            "请生成补充测试用例，优先覆盖上述未覆盖的行和分支。"
        )

        sections: list[str] = [
            tc.role_coverage,
            self._format_constraints(tc.coverage_output_constraints),
            detail_section,
        ]
        return "\n\n".join(sections)

    # --------------------------------------------------------
    # 步骤13扩展：变异反馈模板（对应变更10缺陷注入口径）
    # --------------------------------------------------------
    MUTATION_ROLE_PROMPT: str = (
        "你是一个 Python 单元测试增强专家，专精于变异测试。"
        "当前测试用例未能杀死一个变异体（即变异后的代码仍能通过测试），"
        "请分析变异体的语义差异并生成新的测试用例来杀死它。"
    )

    MUTATION_OUTPUT_CONSTRAINT: str = (
        "要求：\n"
        "1. 只输出新增的测试函数代码，不要修改已有测试\n"
        "2. 新测试必须能区分原始代码和变异代码的执行结果（即杀死变异体）\n"
        "3. 针对变异位置的逻辑分支设计断言\n"
        "4. 不要引入额外依赖\n"
        "5. 如果变异体是等价变异体（语义不变），输出 \"# EQUIVALENT_MUTANT\" 并说明原因"
    )

    def build_mutation_prompt(
        self,
        test_code: str,
        target_code: str,
        mutation_info: MutationInfo,
        round_num: int = 1,
        max_rounds: int | None = None,
        existing_killed: int = 0,
        total_mutants: int = 0,
    ) -> str:
        """
        构建变异反馈提示词（步骤13模板，步骤14参数化）。

        当变异体未被测试用例杀死（kill_status == "alive"）时调用，
        通过三层结构（角色/约束/变异详情）引导 LLM 定向补强断言。
        角色话术与约束列表从 template_config 读取。

        参数:
            test_code: 当前测试代码
            target_code: 被测源代码
            mutation_info: 存活变异体信息（MutationInfo 模型）
            round_num: 当前变异反馈轮次
            max_rounds: 最大变异反馈轮次（None 时取 template_config.mutation_max_rounds）
            existing_killed: 已杀死的变异体数量（用于展示进度）
            total_mutants: 变异体总数

        返回:
            格式化后的变异反馈提示词字符串

        异常:
            RuntimeError: 配置开关 enable_mutation_feedback 关闭时抛出
        """
        tc = get_template_config()
        if not tc.enable_mutation_feedback:
            raise RuntimeError("变异反馈模板已禁用")
        if max_rounds is None:
            max_rounds = tc.mutation_max_rounds

        # 第三层：变异详情 + 上下文（动态填充）
        detail_section: str = (
            f"第 {round_num}/{max_rounds} 轮变异反馈\n\n"
            "变异体信息：\n"
            f"- 变异体ID：{mutation_info.mutant_id}\n"
            f"- 变异算子：{mutation_info.operator}\n"
            f"- 位置：{mutation_info.location}\n"
            f"- 原始代码：{mutation_info.original_code}\n"
            f"- 变异代码：{mutation_info.mutated_code}\n"
            f"- 等价变异体：{'是' if mutation_info.is_equivalent else '否'}\n\n"
            f"被测代码：\n```python\n{target_code}\n```\n\n"
            f"当前测试代码：\n```python\n{test_code}\n```\n\n"
            f"变异测试进度：{existing_killed}/{total_mutants} 已杀死\n\n"
            "请生成能杀死该变异体的测试用例。"
        )

        sections: list[str] = [
            tc.role_mutation,
            self._format_constraints(tc.mutation_output_constraints),
            detail_section,
        ]
        return "\n\n".join(sections)

    def build_batch_mutation_prompt(
        self,
        test_code: str,
        target_code: str,
        alive_mutants: list[MutationInfo],
        round_num: int = 1,
        max_rounds: int | None = None,
    ) -> str:
        """
        批量变异反馈（步骤13模板，步骤14参数化）。

        当多个变异体同时存活时，一次性列出全部存活变异体信息，
        要求 LLM 生成能覆盖多个变异体的综合测试用例，
        减少逐变异体往返的调用成本。

        参数:
            test_code: 当前测试代码
            target_code: 被测源代码
            alive_mutants: 存活变异体列表（MutationInfo 模型列表）
            round_num: 当前变异反馈轮次
            max_rounds: 最大变异反馈轮次（None 时取 template_config.mutation_max_rounds）

        返回:
            格式化后的批量变异反馈提示词字符串

        异常:
            RuntimeError: 配置开关 enable_mutation_feedback 或
                enable_batch_mutation 关闭时抛出
        """
        tc = get_template_config()
        if not tc.enable_mutation_feedback:
            raise RuntimeError("变异反馈模板已禁用")
        if not tc.enable_batch_mutation:
            raise RuntimeError("批量变异反馈已禁用")
        if max_rounds is None:
            max_rounds = tc.mutation_max_rounds
        # 存活变异体明细格式化
        mutant_lines: list[str] = []
        for m in alive_mutants:
            mutant_lines.append(
                f"  - {m.mutant_id} [{m.operator}] {m.location}\n"
                f"    原始：{m.original_code}\n"
                f"    变异：{m.mutated_code}"
                + ("（等价变异体）" if m.is_equivalent else "")
            )
        mutants_detail = "\n".join(mutant_lines) if mutant_lines else "  （无存活变异体）"

        # 第三层：批量变异详情 + 上下文（动态填充）
        detail_section: str = (
            f"第 {round_num}/{max_rounds} 轮变异反馈\n\n"
            f"存活变异体列表（共 {len(alive_mutants)} 个）：\n{mutants_detail}\n\n"
            f"被测代码：\n```python\n{target_code}\n```\n\n"
            f"当前测试代码：\n```python\n{test_code}\n```\n\n"
            "请生成测试用例，优先杀死语义差异最大的变异体。每个变异体至少对应一个断言。"
        )

        sections: list[str] = [
            tc.role_mutation,
            self._format_constraints(tc.mutation_output_constraints),
            detail_section,
        ]
        return "\n\n".join(sections)

    @staticmethod
    def mark_equivalent_mutant(mutant_id: str, reason: str) -> str:
        """
        生成等价变异体标记文本（变更10口径）。

        等价变异体（语义不变的变异）在反馈阶段即标记，
        供步骤20（变异反馈生成器）消费，避免后续联合筛选误判。

        参数:
            mutant_id: 变异体唯一标识
            reason: 判定为等价变异体的原因

        返回:
            标准格式的标记字符串
        """
        return f"# EQUIVALENT_MUTANT: {mutant_id}\n# Reason: {reason}"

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
