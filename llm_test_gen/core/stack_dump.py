"""
超时取证工具（零第三方强依赖）
=====================================
2026-11-18 新增：对应验收标准 G.3「卡住必须知道卡在哪一行代码/哪个外部调用」。

问题：只有 ``TimeoutExpired`` 一个布尔事实，无法回答"卡在哪个调用栈"。
11-17 晚上的 B3 全灭是靠人工 py-spy 才拿到 ``dill.save_module_dict`` 堆栈，
7×24 无人值守时不成立，必须自动化。

本模块提供三层取证：

1. **子进程堆栈**：超时瞬间、**杀进程之前**用 py-spy ``dump --nonblocking``
   抓取子进程及其后代（pynguin 的 multiprocessing worker、pytest-xdist worker）
   的全部线程栈。这是最关键的证据——它直接指向第三方库内部卡点。
2. **主进程堆栈**：超时瞬间把当前进程所有线程的 Python 栈落盘，
   回答"是哪条链路在等它"（哪个阶段、哪个调用方）。
3. **静默挂起看门狗**：``install_watchdog()`` 用
   ``faulthandler.dump_traceback_later(repeat=True)`` 周期性把主进程栈写日志，
   用于"没有任何超时触发、进程就是不动了"的场景（as_completed 死锁、宿主冻结）。

证据落盘：``outputs/logs/timeouts/<ts>_<label>_<pid>.txt``（人读）+
``outputs/logs/timeouts/index.jsonl``（机读，一行一次超时，便于批量 grep 统计）。
可用 ``JEMF_TIMEOUT_EVIDENCE_DIR`` 覆盖目录。

依赖策略：py-spy / psutil 都按可选处理，缺失时降级（仍产出主进程栈 + 部分输出 +
完整命令行），绝不在取证路径上抛异常——取证失败不能把「超时」变成「崩溃」。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_EVIDENCE_DIR_ENV = "JEMF_TIMEOUT_EVIDENCE_DIR"
_PY_SPY_BIN_ENV = "JEMF_PY_SPY"
# py-spy 抓栈自身的耗时上限：超时路径上不能因为取证再挂一次
_PY_SPY_TIMEOUT = 15
# 单个子进程最多抓几个后代的栈（防止进程树爆炸时取证自己卡死）
_MAX_DESCENDANTS = 6
# 输出尾部保留长度
_TAIL_CHARS = 4000

_local = threading.local()
_watchdog_file = None  # 保持文件句柄引用，faulthandler 需要它存活


# ---------------------------------------------------------------------------
# 线程级上下文：让取证记录知道"这次超时属于哪个样本/配置"
# ---------------------------------------------------------------------------
def set_context(**fields: Any) -> None:
    """给当前线程绑定诊断上下文（run_experiment 是"一样本一线程"，故线程内准确）。"""
    _local.context = {k: v for k, v in fields.items() if v is not None}


def clear_context() -> None:
    _local.context = {}


def get_context() -> dict[str, Any]:
    return dict(getattr(_local, "context", {}) or {})


# ---------------------------------------------------------------------------
# 目录 / 工具定位
# ---------------------------------------------------------------------------
def evidence_dir() -> Path:
    """证据目录；默认 <项目根>/outputs/logs/timeouts（可用环境变量覆盖）。"""
    raw = os.environ.get(_EVIDENCE_DIR_ENV)
    if raw:
        path = Path(raw)
    else:
        # core/stack_dump.py -> 项目根
        path = Path(__file__).resolve().parent.parent / "outputs" / "logs" / "timeouts"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def _py_spy_executable() -> Optional[str]:
    """定位 py-spy：环境变量 > PATH > 当前解释器同目录（venv/Scripts/py-spy.exe）。"""
    override = os.environ.get(_PY_SPY_BIN_ENV)
    if override and Path(override).exists():
        return override
    found = shutil.which("py-spy")
    if found:
        return found
    exe_dir = Path(sys.executable).resolve().parent
    for name in ("py-spy.exe", "py-spy"):
        candidate = exe_dir / name
        if candidate.exists():
            return str(candidate)
    return None


# ---------------------------------------------------------------------------
# 1. 主进程堆栈
# ---------------------------------------------------------------------------
def format_current_stacks(header: str = "") -> str:
    """当前进程所有线程的 Python 栈（纯标准库，永不失败）。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    parts = [f"# {header or '主进程堆栈'}", f"# 时间: {stamp}  pid={os.getpid()}"]
    here = __file__
    try:
        frames = sys._current_frames()
        names = {t.ident: t.name for t in threading.enumerate()}
        parts.append(f"# 线程数: {len(frames)}")
        current = threading.get_ident()
        for ident, frame in frames.items():
            mark = " <== 取证线程" if ident == current else ""
            parts.append(f"\n--- Thread {names.get(ident, ident)} (id={ident}){mark} ---")
            chunks = list(traceback.format_stack(frame))
            # 去掉取证函数自身的帧，让"谁在等它"一眼可见（末帧是本模块即噪音）
            while chunks and here in chunks[-1]:
                chunks.pop()
            parts.extend("".join(chunks).rstrip().splitlines())
    except Exception as exc:  # noqa: BLE001 - 取证不得抛异常
        parts.append(f"# 主进程栈获取失败: {type(exc).__name__}: {exc}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 2. 子进程堆栈（py-spy）
# ---------------------------------------------------------------------------
def _descendants(pid: int) -> list[int]:
    try:
        import psutil  # 可选依赖

        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        return [c.pid for c in children][:_MAX_DESCENDANTS]
    except Exception:  # noqa: BLE001 - psutil 缺失/进程已退出
        return []


def dump_external_stacks(pid: int, *, include_descendants: bool = True) -> str:
    """
    抓外部进程（含后代）的原生/Python 堆栈。

    返回文本（失败时返回以 ``#`` 开头的说明行，不抛异常）。
    """
    exe = _py_spy_executable()
    if not exe:
        return (
            "# 未找到 py-spy，无法抓子进程堆栈"
            "（可 pip install py-spy，或用 JEMF_PY_SPY 指定路径）"
        )

    targets: list[tuple[int, str]] = [(pid, "主进程")]
    if include_descendants:
        for child_pid in _descendants(pid):
            targets.append((child_pid, "后代进程"))

    blocks: list[str] = []
    for target_pid, kind in targets:
        # --nonblocking：目标卡在系统调用里时不要跟着一起卡死
        cmd = [exe, "dump", "--pid", str(target_pid), "--nonblocking"]
        last_err = ""
        for attempt in range(2):  # 抓失败重试一次：Windows 上偶发 ReadProcessMemory 部分读
            if attempt:
                time.sleep(0.4)
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=_PY_SPY_TIMEOUT,
                )
                out = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
                err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                blocks.append(f"\n===== py-spy dump {kind} pid={target_pid} rc={proc.returncode}"
                              f"{'（重试后）' if attempt else ''} =====")
                if out:
                    blocks.append(out)
                if err:
                    last_err = err[:2000]
                    blocks.append(f"[py-spy stderr] {last_err}")
                if proc.returncode == 0 and out:
                    break
            except subprocess.TimeoutExpired:
                blocks.append(
                    f"\n===== py-spy dump {kind} pid={target_pid} 超时({_PY_SPY_TIMEOUT}s) ====="
                )
                break
            except Exception as exc:  # noqa: BLE001
                blocks.append(
                    f"\n===== py-spy dump {kind} pid={target_pid} 失败: "
                    f"{type(exc).__name__}: {exc} ====="
                )
                break
    return "\n".join(blocks).strip()


# ---------------------------------------------------------------------------
# 3. 统一取证入口
# ---------------------------------------------------------------------------
def _tail(text: Any, chars: int = _TAIL_CHARS) -> str:
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    text = str(text)
    if len(text) <= chars:
        return text
    return f"...(截断 {len(text) - chars} 字符)...\n" + text[-chars:]


def capture_timeout_evidence(
    *,
    label: str,
    command: Any,
    pid: Optional[int],
    timeout: Optional[float],
    elapsed: Optional[float] = None,
    cwd: Optional[str] = None,
    stdout_tail: Any = None,
    stderr_tail: Any = None,
    child_stacks: Optional[str] = None,
) -> Optional[Path]:
    """
    超时瞬间落盘一份证据包。**必须在杀进程树之前调用**（否则栈就没了）。

    返回证据文件路径；取证本身失败时返回 None（绝不抛异常）。
    """
    try:
        stamp = datetime.now()
        label_slug = (label or "timeout").replace(os.sep, "_").replace(":", "_")[:40]
        name = f"{stamp.strftime('%Y%m%d_%H%M%S')}_{label_slug}_{pid or 0}.txt"
        path = evidence_dir() / name

        ctx = get_context()
        stacks = child_stacks if child_stacks is not None else (
            dump_external_stacks(pid) if pid else "# 无 pid，跳过子进程抓栈"
        )

        lines = [
            "# ============================================================",
            "# 超时证据包（stack_dump）",
            "# ============================================================",
            f"时间          : {stamp.isoformat(timespec='seconds')}",
            f"标签          : {label}",
            f"样本上下文    : {json.dumps(ctx, ensure_ascii=False)}" if ctx else "样本上下文    : (无)",
            f"超时预算      : {timeout}s",
            f"实际耗时      : {round(elapsed, 1) if elapsed is not None else '?'}s",
            f"子进程 pid    : {pid}",
            f"工作目录      : {cwd}",
            f"命令行        : {json.dumps(command if isinstance(command, (list, tuple)) else [str(command)], ensure_ascii=False)}",
            "",
            format_current_stacks("主进程堆栈（谁在等这个子进程）"),
            "",
            "# ============================================================",
            "# 子进程堆栈（py-spy，卡点通常在这里）",
            "# ============================================================",
            stacks or "(空)",
            "",
            "# ============================================================",
            "# 子进程已产出的输出尾部",
            "# ============================================================",
            "--- stdout ---",
            _tail(stdout_tail) or "(空)",
            "--- stderr ---",
            _tail(stderr_tail) or "(空)",
            "",
        ]
        path.write_text("\n".join(lines), encoding="utf-8")

        # 机读索引：一行一次超时，便于事后统计"哪类卡点最多"
        record = {
            "ts": stamp.isoformat(timespec="seconds"),
            "label": label,
            "pid": pid,
            "timeout_s": timeout,
            "elapsed_s": round(elapsed, 1) if elapsed is not None else None,
            "evidence": path.name,
            "context": ctx,
            "command": list(command) if isinstance(command, (list, tuple)) else [str(command)],
        }
        with (evidence_dir() / "index.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return path
    except Exception:  # noqa: BLE001 - 取证失败不得影响超时处理
        return None


# ---------------------------------------------------------------------------
# 4. 静默挂起看门狗（无超时触发也能留下栈）
# ---------------------------------------------------------------------------
def install_watchdog(interval_seconds: Optional[float] = None) -> Optional[Path]:
    """
    周期性把主进程所有线程栈写入日志文件（repeat=True）。

    场景：进程既没有抛超时、也没有退出，就是不动了（as_completed 死锁、
    宿主冻结、C 扩展阻塞）。有了这个文件，事后能直接看出卡在哪个阶段。

    ``JEMF_WATCHDOG_INTERVAL=0`` 可关闭；默认 300s。
    """
    global _watchdog_file

    if interval_seconds is None:
        try:
            interval_seconds = float(os.environ.get("JEMF_WATCHDOG_INTERVAL", "300"))
        except ValueError:
            interval_seconds = 300.0
    if interval_seconds <= 0:
        return None
    if _watchdog_file is not None:
        return Path(_watchdog_file.name)

    try:
        import faulthandler

        logs = Path(__file__).resolve().parent.parent / "outputs" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / f"watchdog_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.getpid()}.log"
        fh = path.open("a", encoding="utf-8", buffering=1)
        fh.write(
            f"# 看门狗启动 {datetime.now().isoformat(timespec='seconds')} "
            f"pid={os.getpid()} 间隔={interval_seconds}s\n"
        )
        faulthandler.dump_traceback_later(
            interval_seconds, repeat=True, file=fh, exit=False
        )
        _watchdog_file = fh
        return path
    except Exception:  # noqa: BLE001
        return None


def cancel_watchdog() -> None:
    global _watchdog_file
    try:
        import faulthandler

        faulthandler.cancel_dump_traceback_later()
    except Exception:  # noqa: BLE001
        pass
    try:
        if _watchdog_file is not None:
            _watchdog_file.close()
    except Exception:  # noqa: BLE001
        pass
    _watchdog_file = None


__all__ = [
    "cancel_watchdog",
    "capture_timeout_evidence",
    "clear_context",
    "dump_external_stacks",
    "evidence_dir",
    "format_current_stacks",
    "get_context",
    "install_watchdog",
    "set_context",
]
