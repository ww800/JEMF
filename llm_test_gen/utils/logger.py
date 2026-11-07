"""
日志工具
=====================================
提供统一的日志记录接口（步骤8 日志规范）：
- 控制台 + 文件双输出
- 分级别日志（DEBUG/INFO/WARNING/ERROR）
- 文件按日期落盘：outputs/logs/{YYYY-MM-DD}.log
- 格式含时间戳、模块名、级别、消息
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from config.config import get_settings

LOG_FORMAT: str = "%(asctime)s | %(name)-24s | %(levelname)-7s | %(message)s"
DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"


def get_log_path(log_dir: str | Path | None = None) -> Path:
    """
    返回当天的日志文件路径：{log_dir}/{YYYY-MM-DD}.log。

    参数:
        log_dir: 日志目录，默认 PathConfig.logs_dir（outputs/logs）
    """
    base = Path(log_dir) if log_dir is not None else get_settings().path.logs_dir
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{datetime.now().strftime('%Y-%m-%d')}.log"


def get_logger(
    name: str,
    level: int | str | None = None,
    log_dir: str | Path | None = None,
) -> logging.Logger:
    """
    获取（或创建）统一格式的 logger。

    - 控制台输出到 stdout
    - 文件输出到 outputs/logs/{日期}.log
    - 重复调用同一 name 时不会重复添加 handler

    参数:
        name: 模块名（通常传 __name__）
        level: 日志级别，默认 INFO
        log_dir: 日志目录，默认 PathConfig.logs_dir

    返回:
        配置完成的 logging.Logger
    """
    logger = logging.getLogger(name)

    if level is None:
        logger.setLevel(logging.INFO)
    elif isinstance(level, str):
        logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    else:
        logger.setLevel(level)

    # 已由本工厂配置过，直接复用
    if getattr(logger, "_project_configured", False):
        return logger

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    console = logging.StreamHandler(stream=sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)

    try:
        file_handler = logging.FileHandler(get_log_path(log_dir), encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except Exception:
        # 文件不可写时至少保留控制台输出，不影响主流程
        pass

    logger.propagate = False
    logger._project_configured = True  # type: ignore[attr-defined]
    return logger


def log_to_file(message: str, name: str = "run", log_dir: str | Path | None = None) -> Path:
    """
    直接写一行日志到当天文件（不经由 logger 层，供脚本快速记录）。

    返回:
        日志文件路径
    """
    logger = get_logger(name, log_dir=log_dir)
    logger.info(message)
    return get_log_path(log_dir)
