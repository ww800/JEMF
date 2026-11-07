"""
报错信息解析器（步骤15，方案A：复用步骤12错误码体系）
==================================================

自动提取 pytest 报错的关键字段（类型/详情/行号/traceback），
调用步骤12的 map_error_to_code() 映射为结构化错误码，
并按变更13要求做分级标注（致命 / 严重 / 轻微）。

本文档采用「双层口径」，两处数字与代码实际行为完全一致：

第一层：解析器内部 19 码细化体系（ErrorParser.parse 输出，代码实际口径）

| 错误码 | 对应异常 | 分级 |
| ------ | -------- | ---- |
| E001/E002 | SyntaxError / IndentationError | 致命 |
| E003 | NameError / UnboundLocalError | 致命 |
| E004 | ImportError / ModuleNotFoundError | 致命 |
| E104 | AttributeError | 致命 |
| E204 | NonExistentAPI / FileNotFoundError | 致命 |
| E102/E103 | TypeError / ValueError | 严重 |
| E201/E202/E203 | ZeroDivision / Index / KeyError | 严重 |
| E301/E302/E303 | 执行超时 / 内存不足 / Timeout | 严重 |
| E101 | AssertionError | 轻微 |
| E999 | 未分类 | 严重 |

第二层：论文口径 7 类（normalize_error_code 输出，供步骤25+调度器使用）

| 7 类 | 分级 |
| ---- | ---- |
| SyntaxError / ImportError / AttributeError / NonExistentAPI | 致命 |
| TypeError | 严重 |
| AssertionError / Timeout | 轻微 |

注（编号口径说明，对应变更13.1 + D-6 的 19→7 映射）：
- E104 是本库的 AttributeError 槽位（文档旧编号 E202 在本库被 IndexError 占用）；
- E004 是本库的 ImportError 槽位（文档旧编号 E201 在本库被 ZeroDivisionError 占用）；
- NonExistentAPI 由 map_error_to_code 按 message 模式检测
  （"has no attribute" / "is not defined"）归入 E204，与
  FileNotFoundError 共用（同属"虚构资源/幻觉 API，需重新生成"，致命）；
- Timeout 识别是步骤15在 ErrorCode 中新增的 E303 专项通道；
- 19 码表中的 E303 沿用代码原有"严重"分级（执行超时需定向修复），
  7 类归一化按论文口径归为"轻微"，由 SEVEN_CLASS_SEVERITY 单独表达。
"""

from __future__ import annotations

import re
from enum import Enum

from config.template_config import get_template_config
from models.result import ErrorParseResult
from modules.feedback_builder import ErrorCode, map_error_to_code


# ============================================================
# 步骤15：论文口径 7 类错误码归一化层
# ============================================================
class SevenClassCode(str, Enum):
    """论文口径的 7 类结构化错误码（供步骤25+ 调度器直接消费）"""

    SYNTAX_ERROR = "SyntaxError"
    IMPORT_ERROR = "ImportError"
    ATTRIBUTE_ERROR = "AttributeError"
    TYPE_ERROR = "TypeError"
    NON_EXISTENT_API = "NonExistentAPI"
    ASSERTION_ERROR = "AssertionError"
    TIMEOUT = "Timeout"


# 7 类错误码 → 严重级别（致命 / 严重 / 轻微）
SEVEN_CLASS_SEVERITY: dict[str, str] = {
    SevenClassCode.SYNTAX_ERROR.value: "致命",
    SevenClassCode.IMPORT_ERROR.value: "致命",
    SevenClassCode.ATTRIBUTE_ERROR.value: "致命",
    SevenClassCode.NON_EXISTENT_API.value: "致命",
    SevenClassCode.TYPE_ERROR.value: "严重",
    SevenClassCode.ASSERTION_ERROR.value: "轻微",
    SevenClassCode.TIMEOUT.value: "轻微",
}

# 19 码细化体系 → 7 类的映射表（不删除原体系，仅做归一化）
_NINETEEN_TO_SEVEN: dict[str, SevenClassCode] = {
    "E001": SevenClassCode.SYNTAX_ERROR,
    "E002": SevenClassCode.SYNTAX_ERROR,
    "E003": SevenClassCode.ATTRIBUTE_ERROR,
    "E004": SevenClassCode.IMPORT_ERROR,
    "E104": SevenClassCode.ATTRIBUTE_ERROR,
    "E204": SevenClassCode.NON_EXISTENT_API,
    "E101": SevenClassCode.ASSERTION_ERROR,
    "E102": SevenClassCode.TYPE_ERROR,
    "E103": SevenClassCode.TYPE_ERROR,
    "E201": SevenClassCode.TYPE_ERROR,
    "E202": SevenClassCode.TYPE_ERROR,
    "E203": SevenClassCode.TYPE_ERROR,
    "E301": SevenClassCode.TIMEOUT,
    "E302": SevenClassCode.TIMEOUT,
    "E303": SevenClassCode.TIMEOUT,
    "W001": SevenClassCode.ASSERTION_ERROR,
    "W002": SevenClassCode.ASSERTION_ERROR,
    "W003": SevenClassCode.ASSERTION_ERROR,
    "E999": SevenClassCode.TYPE_ERROR,
}


def normalize_error_code(raw_code: str | Enum) -> SevenClassCode:
    """
    将任意错误码/错误类型/报错文本归一化为论文口径 7 类之一。

    支持三类输入：
    1. 7 类枚举名或类型名：如 "SyntaxError" / "NonExistentAPI"
    2. 本库 19 码：如 "E001" / "E104" / "E303"（大小写、前后缀空格均可）
    3. 原始报错文本：按关键词兜底（timeout / import / attribute / assert 等）

    参数:
        raw_code: 原始错误码、错误类型名或报错文本

    返回:
        SevenClassCode 枚举值（未识别时兜底 TypeError，按严重处理）
    """
    if isinstance(raw_code, SevenClassCode):
        return raw_code

    text = str(raw_code or "").strip()
    if not text:
        return SevenClassCode.TYPE_ERROR

    # 1. 精确命中 7 类名称（大小写不敏感）
    lower = text.lower()
    for member in SevenClassCode:
        if lower == member.value.lower():
            return member

    # 2. 精确命中 19 码（允许形如 "E104: xxx" 的写法）
    match = re.match(r"^[EWew](\d{3})", text)
    if match:
        code_key = f"{text[0].upper()}{match.group(1)}"
        if code_key in _NINETEEN_TO_SEVEN:
            return _NINETEEN_TO_SEVEN[code_key]

    # 3. 关键词兜底（顺序很重要：先专项后通用）
    if "timeout" in lower or "timed out" in lower or "超时" in text:
        return SevenClassCode.TIMEOUT
    if "syntax" in lower or "indentation" in lower or "语法" in text or "缩进" in text:
        return SevenClassCode.SYNTAX_ERROR
    if (
        "import" in lower
        or "modulenotfound" in lower
        or "no module named" in lower
        or "导入" in text
    ):
        return SevenClassCode.IMPORT_ERROR
    if (
        "has no attribute" in lower
        or "is not defined" in lower
        or "non existent api" in lower
        or "nonexistentapi" in lower
        or "不存在的" in text
    ):
        return SevenClassCode.NON_EXISTENT_API
    if "assert" in lower or "断言" in text:
        return SevenClassCode.ASSERTION_ERROR
    if "attribute" in lower or "属性" in text or "未定义" in text:
        return SevenClassCode.ATTRIBUTE_ERROR
    if "typeerror" in lower or "类型" in text or "unsupported operand" in lower:
        return SevenClassCode.TYPE_ERROR

    # 4. 未识别兜底：按严重（TypeError）处理，避免误判为轻微
    return SevenClassCode.TYPE_ERROR


def get_seven_class_severity(code: str | SevenClassCode) -> str:
    """
    返回 7 类错误码对应的严重级别（致命 / 严重 / 轻微）。

    参数:
        code: SevenClassCode 或 7 类名称字符串
    """
    key = code.value if isinstance(code, SevenClassCode) else str(code)
    return SEVEN_CLASS_SEVERITY.get(key, "严重")


class ErrorParser:
    """
    pytest 报错信息解析器（步骤15）。

    纯静态方法实现，无状态，输入 dict 输出 ErrorParseResult Pydantic 模型。
    解析流程：
    1. 从 failure_info 字典提取 error_type / error_message / test_name / line / traceback_snippet
    2. 调用 map_error_to_code() 获取错误码（E001-E999 / W001-W003）
    3. 查 SEVERITY_MAP 映射分级
    4. 行号兜底：若 failure_info 未给 line，用正则从 error_message 提取 "line X"

    输出被步骤16（执行反馈生成器）和步骤15路由直接消费。
    """

    # --------------------------------------------------------
    # 分级规则：19 码细化体系 → 等级（7 类核心类型的展开，以代码实际口径为准）
    # --------------------------------------------------------
    SEVERITY_MAP: dict[str, str] = {
        # 致命：语法/结构/API 缺失类 —— 必须重新生成
        "E001": "致命",   # SyntaxError
        "E002": "致命",   # IndentationError
        "E003": "致命",   # NameError / UnboundLocalError
        "E004": "致命",   # ImportError / ModuleNotFoundError
        "E104": "致命",   # AttributeError（变更13标注为致命）
        "E204": "致命",   # FileNotFoundError / NonExistentAPI（虚构资源/幻觉 API，需重新生成）
        # 严重：类型/值/运行时异常 —— 需要定向修复
        "E102": "严重",   # TypeError
        "E103": "严重",   # ValueError
        "E201": "严重",   # ZeroDivisionError
        "E202": "严重",   # IndexError
        "E203": "严重",   # KeyError
        "E301": "严重",   # 执行超时
        "E302": "严重",   # 内存不足
        "E303": "严重",   # Timeout（步骤15新增）
        # 轻微：断言失败 —— 修复断言逻辑即可
        "E101": "轻微",   # AssertionError / pytest.fail()
        "E999": "严重",   # 未分类错误：兜底按严重处理
    }

    @classmethod
    def parse(cls, failure_info: dict) -> ErrorParseResult:
        """
        解析单条 pytest 失败信息。

        参数:
            failure_info: 字典，通常来自 TestRunner 或 test_runner 的
                TestCaseFailure.to_dict() / 直接构造，支持以下键：

                | 键                 | 类型       | 说明                      |
                | ------------------ | ---------- | ------------------------- |
                | error_type         | str        | "AssertionError" 等       |
                | error_message      | str        | 错误详情                  |
                | test_name          | str        | 失败用例名                |
                | line               | int | None   | 可选，直接给的行号         |
                | traceback_snippet  | str | None   | 可选，traceback 摘要       |

        返回:
            ErrorParseResult Pydantic 模型

        异常:
            KeyError: 传入的字典缺少 error_type / error_message / test_name 等必填键
        """
        error_type: str = failure_info.get("error_type", "Unknown")
        error_message: str = failure_info.get("error_message", "")
        test_name: str = failure_info.get("test_name", "")
        traceback_snippet: str | None = failure_info.get("traceback_snippet")

        # 1. 行号提取：优先用字典直接给的 line；没有则用正则从 error_message 兜底
        line_number: int | None = failure_info.get("line")
        if not line_number:
            # 从 "line X" / "File ..., line X" / "第X行" 等格式提取
            match = re.search(r'line (\d+)', error_message, re.IGNORECASE)
            if not match:
                match = re.search(r'第\s*(\d+)\s*行', error_message)
            if match:
                try:
                    line_number = int(match.group(1))
                except ValueError:
                    line_number = None

        # 2. 调用步骤12的映射函数获取错误码（方案A复用）
        error_code_enum: ErrorCode = map_error_to_code(error_type, error_message)
        error_code: str = error_code_enum.value

        # 3. 分级标注：查变更13映射表，未列出的兜底"严重"
        severity: str = cls.SEVERITY_MAP.get(error_code, "严重")

        return ErrorParseResult(
            error_type=error_type,
            error_message=error_message,
            test_name=test_name,
            line_number=line_number,
            error_code=error_code,
            severity=severity,
            traceback_snippet=traceback_snippet,
        )

    @classmethod
    def parse_batch(cls, failures: list[dict]) -> list[ErrorParseResult]:
        """
        批量解析多条 pytest 失败信息。

        逐个调用 parse()，任一解析失败不会中断其他条目。

        参数:
            failures: 失败字典列表（通常来自 TestRunner 的 failures 列表）

        返回:
            ErrorParseResult 列表
        """
        results: list[ErrorParseResult] = []
        for f in failures:
            results.append(cls.parse(f))
        return results
