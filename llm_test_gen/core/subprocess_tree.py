"""
子进程执行工具（零依赖）
=====================================
替代裸 ``subprocess.run(timeout=...)``：原生超时只会 kill 直接子进程，
若被调程序自己 fork 了 worker（Pynguin 用 multiprocessing、pytest-xdist 等），
worker 仍持有 stdout/stderr 句柄，造成两类永久阻塞：

1. 管道模式：``communicate()`` 等 EOF 永久阻塞（历史坑，已实测 28 分钟）；
2. 管道模式 + 超时分支：``communicate`` 的读取线程等不到 EOF 会一直持有
   TextIOWrapper 锁，超时分支里的 ``stream.close()`` 与其死锁
   （bug #20：B3/deepcopy 孤儿 worker 存活 1h+，整批 as_completed 永久挂起）。

本模块做法：
1. **stdout/stderr 重定向到临时文件**（不再用管道）：孤儿进程无论存活多久
   都不会阻塞本进程，超时后读文件即可拿到部分输出；
2. Windows 上用 Job Object（``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``）托管子进程，
   关闭 job 句柄即由内核一次性终止整棵进程树；POSIX 用 ``start_new_session`` + ``killpg``；
   Job 分配失败时降级为单进程 kill + 后台 taskkill 兜底（孤儿进程不再影响主流程）；
3. ``taskkill`` 在本机实测会卡 15s+，故只作最后兜底且不阻塞主流程。

只依赖标准库（core 层不得反向依赖 modules）。
"""

from __future__ import annotations

import locale
import os
import signal
import subprocess
import tempfile
import time
from typing import Any, Optional, Sequence

from core.stack_dump import capture_timeout_evidence, dump_external_stacks

_IS_WINDOWS = os.name == "nt"
# 进程树终止后等进程退出的宽限时间（秒）；正常情况毫秒级返回
_REAP_TIMEOUT = 5


# ---------------------------------------------------------------------------
# Windows Job Object：内核级"关闭即杀整棵树"
# ---------------------------------------------------------------------------
class _WinJob:
    """把一个子进程放进 kill-on-close 作业对象。创建失败时降级为 None。"""

    _kernel32 = None
    _initialized = False
    _ok = False

    @classmethod
    def _init(cls) -> None:
        if cls._initialized:
            return
        cls._initialized = True
        if not _IS_WINDOWS:
            return
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_ulonglong),
                    ("WriteOperationCount", ctypes.c_ulonglong),
                    ("OtherOperationCount", ctypes.c_ulonglong),
                    ("ReadTransferCount", ctypes.c_ulonglong),
                    ("WriteTransferCount", ctypes.c_ulonglong),
                    ("OtherTransferCount", ctypes.c_ulonglong),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            cls._ctypes = ctypes
            cls._JOBOBJECT_EXTENDED_LIMIT_INFORMATION = JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            cls._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            cls._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            cls._ok = True
        except Exception:  # noqa: BLE001
            cls._ok = False

    def __init__(self) -> None:
        self.handle = None
        type(self)._init()
        if not type(self)._ok:
            return
        ctypes = type(self)._ctypes
        k32 = type(self)._kernel32
        try:
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = type(self)._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(
                handle,
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                k32.CloseHandle(handle)
                return
            self.handle = handle
        except Exception:  # noqa: BLE001
            self.handle = None

    def assign(self, pid: int) -> bool:
        if not self.handle:
            return False
        ctypes = type(self)._ctypes
        k32 = type(self)._kernel32
        try:
            # 0x0200 = PROCESS_SET_QUOTA | 0x0400 = PROCESS_TERMINATE → 0x0200|0x0400
            proc_handle = k32.OpenProcess(0x0200 | 0x0400 | 0x1000, False, pid)
            if not proc_handle:
                return False
            try:
                return bool(k32.AssignProcessToJobObject(self.handle, proc_handle))
            finally:
                k32.CloseHandle(proc_handle)
        except Exception:  # noqa: BLE001
            return False

    def kill_all(self) -> None:
        """关闭句柄即触发内核终止作业内全部进程（含已派生的 worker）。"""
        if not self.handle:
            return
        try:
            type(self)._kernel32.CloseHandle(self.handle)
        except Exception:  # noqa: BLE001
            pass
        self.handle = None


def _kill_tree(proc: subprocess.Popen, job: Optional[_WinJob] = None) -> None:
    """终止子进程及其所有后代进程。"""
    # 先关 job（Windows 内核级整树终止，毫秒级）
    if job is not None:
        job.kill_all()
    if proc.poll() is not None:
        return
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass
    if _IS_WINDOWS:
        # taskkill 在本机可能卡十几秒：仅在 kill 未生效时后台兜底，不阻塞
        if proc.poll() is None:
            try:
                subprocess.Popen(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:  # noqa: BLE001
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            pass


def run_capture(
    command: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: float = 120,
    env: Optional[dict] = None,
    text: bool = True,
    label: str = "subprocess",
    capture_evidence: bool = True,
) -> subprocess.CompletedProcess:
    """
    运行命令并捕获输出，超时后杀整棵进程树。

    输出走临时文件而非管道：即使进程树里有孤儿 worker 仍握着输出句柄，
    本函数也不会被 EOF 死锁（bug #20）。返回与 ``subprocess.run`` 兼容的
    CompletedProcess；超时仍抛 ``subprocess.TimeoutExpired``（带已产出的
    部分输出），调用方原有 except 分支无需改动。

    ``label`` 用于超时取证（``coverage`` / ``pynguin`` / ``pytest`` / ``mutation``）。
    ``capture_evidence=False`` 时只做常规超时处理——用于"超时是正常语义"的
    调用点（如单个变异体超时按杀死计），避免每轮抓栈拖慢吞吐。
    """
    started = time.monotonic()
    if _IS_WINDOWS:
        popen_kwargs: dict = {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP,  # type: ignore[attr-defined]
        }
    else:
        popen_kwargs = {"start_new_session": True}

    out_file = tempfile.TemporaryFile()
    err_file = tempfile.TemporaryFile()
    proc = subprocess.Popen(
        list(command),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=out_file,
        stderr=err_file,
        env=env,
        **popen_kwargs,
    )

    job: Optional[_WinJob] = None
    if _IS_WINDOWS:
        job = _WinJob()
        if not job.assign(proc.pid):
            # 作业分配失败（如进程已加入其它作业）：降级为单进程 kill
            if job.handle:
                try:
                    type(job)._kernel32.CloseHandle(job.handle)
                except Exception:  # noqa: BLE001
                    pass
                job.handle = None

    def _drain() -> tuple[bytes, bytes]:
        """从头读出两个临时文件里已落盘的输出（部分输出也算数）。"""
        try:
            out_file.seek(0)
            err_file.seek(0)
            return out_file.read(), err_file.read()
        except Exception:  # noqa: BLE001
            return b"", b""

    def _close_files() -> None:
        for handle in (out_file, err_file):
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - started
        # ---- 先取证，再杀树：进程一旦被杀，堆栈就再也抓不到了 ----
        evidence_path: Optional[Any] = None
        child_stacks = ""
        if capture_evidence:
            try:
                out_partial, err_partial = _drain()
                child_stacks = dump_external_stacks(proc.pid)
                evidence_path = capture_timeout_evidence(
                    label=label,
                    command=list(command),
                    pid=proc.pid,
                    timeout=timeout,
                    elapsed=elapsed,
                    cwd=cwd,
                    stdout_tail=out_partial,
                    stderr_tail=err_partial,
                    child_stacks=child_stacks,
                )
            except Exception:  # noqa: BLE001 - 取证失败不得把超时变成崩溃
                evidence_path = None
        _kill_tree(proc, job)
        job = None
        try:
            proc.wait(timeout=_REAP_TIMEOUT)
        except Exception:  # noqa: BLE001
            pass
        out_data, err_data = _drain()
        _close_files()
        # 与正常结束路径保持一致：text=True 时把部分输出解码为 str，
        # 否则保持 bytes。_drain() 读的是二进制临时文件，恒返回 bytes，
        # 超时分支原先用 str 直接拼接会抛 "can't concat str to bytes"，
        # 掩盖真正的 TimeoutExpired（B3 Pynguin 超时实测触发）。
        if text:
            encoding = locale.getpreferredencoding(False)
            out_data = out_data.decode(encoding, errors="replace")
            err_data = err_data.decode(encoding, errors="replace")

        # 把"卡在哪"的线索塞进 TimeoutExpired：调用方的 except 分支即使只打印
        # exception 也能看到证据路径与子进程栈尾部，不用再去翻日志目录。
        trailer = (
            "\n[stack_dump] 子进程卡在（py-spy 节选）:\n"
            + (child_stacks[-2000:] if child_stacks else "(未抓取)")
            + f"\n[stack_dump] 完整证据: {evidence_path}"
        )
        if text:
            new_stderr: Any = (err_data or "") + trailer
        else:
            new_stderr = (err_data or b"") + trailer.encode("utf-8", errors="replace")
        exc = subprocess.TimeoutExpired(
            list(command), timeout, output=out_data, stderr=new_stderr
        )
        # 结构化挂载：调用方可直接把 evidence_path 写进 fail_reason / state
        exc.evidence_path = str(evidence_path) if evidence_path else None  # type: ignore[attr-defined]
        exc.child_stacks = child_stacks  # type: ignore[attr-defined]
        exc.elapsed_seconds = round(elapsed, 2)  # type: ignore[attr-defined]
        raise exc from None

    finally:
        # 正常结束时也要关闭 job，避免句柄泄漏与"进程退出后残留 worker"
        if job is not None and job.handle:
            try:
                type(job)._kernel32.CloseHandle(job.handle)
            except Exception:  # noqa: BLE001
                pass
            job.handle = None

    out_data, err_data = _drain()
    _close_files()
    if text:
        encoding = locale.getpreferredencoding(False)
        out_data = out_data.decode(encoding, errors="replace")
        err_data = err_data.decode(encoding, errors="replace")

    return subprocess.CompletedProcess(
        args=list(command),
        returncode=proc.returncode,
        stdout=out_data,
        stderr=err_data,
    )
