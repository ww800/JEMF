import platform as _platform

# Windows 兜底：屏蔽 WMI 查询，避免 platform.system() 在 WMI 挂起时阻塞导入链。
if hasattr(_platform, "_wmi"):
    _platform._wmi = None
