"""
通用辅助函数
=====================================
项目内通用工具函数（纯工具，不含业务逻辑）：
- 时间戳与安全文件名
- JSON 序列化兜底（支持 Pydantic 模型、dataclass、Path、set）
- JSON 文件读写
- 从 LLM 输出中提取 Python 代码块
"""

from __future__ import annotations

import dataclasses
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any


# ============================================================
# 1. 时间戳与文件名
# ============================================================
def timestamp(fmt: str = "%Y%m%d_%H%M%S") -> str:
    """
    返回当前本地时间戳字符串。

    参数:
        fmt: strftime 格式，默认 "YYYYmmdd_HHMMSS"
    """
    return datetime.now().strftime(fmt)


def today_str(fmt: str = "%Y-%m-%d") -> str:
    """返回当天日期字符串，默认 "YYYY-MM-DD"（日志/运行目录命名用）"""
    return datetime.now().strftime(fmt)


def safe_filename(name: str) -> str:
    """
    将任意字符串转换为文件系统安全的文件名。

    策略：保留字母、数字、下划线、中划线、点，其余字符替换为下划线；
    连续下划线折叠；去掉首尾下划线与点；空结果兜底为 "unnamed"。

    参数:
        name: 原始名称（如方法名、模型名、样本标识）

    返回:
        安全文件名
    """
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff.]+", "_", str(name))
    cleaned = re.sub(r"_+", "_", cleaned).strip("_.")
    return cleaned or "unnamed"


# ============================================================
# 2. JSON 序列化兜底
# ============================================================
def _default_json(obj: Any) -> Any:
    """json.dumps 的 default 回调：处理常见不可序列化类型"""
    if hasattr(obj, "model_dump"):
        # Pydantic v2 模型
        return obj.model_dump()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, tuple)):
        return list(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)


def to_json(obj: Any, ensure_ascii: bool = False, indent: int | None = None) -> str:
    """
    JSON 序列化兜底：Pydantic / dataclass / Path / set / datetime 均可序列化。

    参数:
        obj: 任意对象
        ensure_ascii: 是否转义中文（默认 False）
        indent: 缩进空格数，None 表示紧凑输出

    返回:
        JSON 字符串
    """
    return json.dumps(obj, ensure_ascii=ensure_ascii, indent=indent, default=_default_json)


def to_dict(obj: Any) -> Any:
    """将对象转换为可 JSON 序列化的字典/列表（用于落盘前清洗）"""
    return json.loads(to_json(obj))


def write_json(path: str | Path, obj: Any, indent: int = 2) -> Path:
    """
    将对象写入 JSON 文件（自动创建父目录，UTF-8）。

    参数:
        path: 目标文件路径
        obj: 待写入对象
        indent: 缩进空格数

    返回:
        写入的文件 Path
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(to_json(obj, indent=indent), encoding="utf-8")
    return target


def read_json(path: str | Path, default: Any = None) -> Any:
    """
    读取 JSON 文件；文件不存在或解析失败时返回 default。
    """
    target = Path(path)
    if not target.exists():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return default


# ============================================================
# 3. 代码块提取
# ============================================================
def extract_code_block(text: str | object, default_lang: str = "python") -> str:
    """
    从 LLM 输出中提取 ```python ... ``` 代码块内容。

    优先级：```python 块 → 任意 ``` 块 → 原始文本（清理首尾空白）。
    兼容传入 LLMResponse（自动 str() 转换）。

    参数:
        text: LLM 原始输出（str 或可转为 str 的对象）
        default_lang: 首选语言标记
    """
    raw = str(text)
    for pattern in (
        rf"```{default_lang}\s*\n(.*?)```",
        r"```\s*\n(.*?)```",
    ):
        matches = re.findall(pattern, raw, re.DOTALL)
        if matches:
            return matches[0].strip()
    return raw.strip()


def truncate_text(text: str, max_chars: int, suffix: str = "...(已截断)") -> str:
    """
    截断过长文本，避免提示词/日志膨胀。

    参数:
        text: 原始文本
        max_chars: 最大保留字符数
        suffix: 截断后追加的提示
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars] + suffix
