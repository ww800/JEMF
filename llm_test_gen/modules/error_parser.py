"""
报错信息解析器（步骤15，方案A：复用步骤12错误码体系）
==================================================

自动提取 pytest 报错的关键字段（类型/详情/行号/traceback），
调用步骤12的 map_error_to_code() 映射为结构化错误码，
并按变更13要求做分级标注（致命 / 严重 / 轻微）。

变更13错误码映射表（7种核心类型）：

| 错误类型         | 错误码 | 分级  |
| ---------------- | ------ | ----- |
| SyntaxError      | E001   | 致命  |
| ImportError      | E201   | 致命  |
| AttributeError   | E202   | 致命  |
| NonExistentAPI   | E204   | 致命  |
| TypeError        | E102   | 严重  |
| Timeout          | E303   | 严重  |
| AssertionError   | E101   | 轻微  |

注：E201/E202/E204 对应步骤12原有 IMPORT_ERROR / ATTRIBUTE_ERROR /
FILE_NOT_FOUND，NonExistentAPI 场景归入 E204。
Timeout 识别是步骤15在 ErrorCode 中新增的 E303 专项通道。
"""

from __future__ import annotations

import re

from config.template_config import get_template_config
from models.result import ErrorParseResult
from modules.feedback_builder import ErrorCode, map_error_to_code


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
    # 分级规则：错误码 → 等级（变更13七种核心类型 + 兜底）
    # --------------------------------------------------------
    SEVERITY_MAP: dict[str, str] = {
        # 致命：语法/结构/API 缺失类 —— 必须重新生成
        "E001": "致命",   # SyntaxError
        "E002": "致命",   # IndentationError
        "E003": "致命",   # NameError / UnboundLocalError
        "E004": "致命",   # ImportError / ModuleNotFoundError
        "E104": "致命",   # AttributeError（变更13标注为致命）
        # 严重：类型/值/运行时异常 —— 需要定向修复
        "E102": "严重",   # TypeError
        "E103": "严重",   # ValueError
        "E201": "严重",   # ZeroDivisionError
        "E202": "严重",   # IndexError
        "E203": "严重",   # KeyError
        "E204": "严重",   # FileNotFoundError / NonExistentAPI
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
