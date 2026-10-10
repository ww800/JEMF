"""
LLM Unit Test Generator
=====================================
基于大模型反馈闭环的 Python 单元测试自动生成工具。

子包说明：
- config:  全局配置、常量与枚举
- core:    核心流程编排与测试执行器
- models:  结构化数据模型（上下文、结果）
- modules: 原子能力模块（LLM 接入、提示构造、执行、变异、过滤等）
- utils:   通用工具
- outputs: 运行时临时输出（实验数据、报告、日志）

运行约定：
    项目以 llm_test_gen/ 为源码根，各模块使用绝对导入
    （如 from config.config import get_settings）。
    因此统一从 llm_test_gen/ 目录内运行：
        python -m main
    各子包的核心类请从对应子包导入，例如：
        from config.config import get_settings
        from core.test_runner import TestRunner
        from modules.llm_client import get_llm_client
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
