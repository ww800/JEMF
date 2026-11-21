import platform as _platform

# Windows 兜底：Python 3.13 的 platform.system()/uname() 走 WMI 查询，
# WMI 服务响应缓慢/挂起时会阻塞整个导入链（如 aiohttp 导入阶段）。
# 置空 _wmi 使其退回注册表/_syscmd_ver 路径；非 Windows 无此属性，无操作。
if hasattr(_platform, "_wmi"):
    _platform._wmi = None

"""
配置层
=====================================
提供全局配置（Pydantic 模型）、常量与枚举定义。
通过 get_settings() 获取带缓存的全局配置单例。
"""

from .config import (
    ModelConfig,
    IterationConfig,
    FilterConfig,
    PathConfig,
    Settings,
    get_settings,
    print_config,
)
from .template_config import TemplateConfig, get_template_config, reload_template_config

__all__ = [
    "ModelConfig",
    "IterationConfig",
    "FilterConfig",
    "PathConfig",
    "Settings",
    "TemplateConfig",
    "get_settings",
    "get_template_config",
    "print_config",
    "reload_template_config",
]
