#!/usr/bin/env python3
"""
上服务器前的环境自检（不消耗 LLM 额度）。

用法：
    python deploy/preflight.py            # 基础自检
    python deploy/preflight.py --llm      # 额外做一次真实 LLM 调用（消耗少量积分/费用）

退出码 0 = 全部通过，可开跑；1 = 有阻塞项。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAILS: list[str] = []
WARNS: list[str] = []


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def fail(msg: str) -> None:
    print(f"  [FAIL] {msg}")
    FAILS.append(msg)


def warn(msg: str) -> None:
    print(f"  [WARN] {msg}")
    WARNS.append(msg)


def check_python() -> None:
    print("\n[1] Python 与依赖")
    v = sys.version_info
    if v >= (3, 10):
        ok(f"Python {v.major}.{v.minor}.{v.micro}")
    else:
        fail(f"Python {v.major}.{v.minor} 过低，Pynguin 0.48 要求 3.10+")
    for mod in ("pytest", "coverage", "openai", "pydantic", "dotenv"):
        try:
            __import__(mod)
            ok(f"依赖 {mod} 已安装")
        except ImportError:
            fail(f"依赖 {mod} 缺失（pip install -r requirements.txt）")
    try:
        __import__("pynguin")
        ok("pynguin 已安装（B3 需要）")
    except ImportError:
        warn("pynguin 未安装，B3 配置会全部失败；不跑 B3 可忽略")


def check_dataset() -> None:
    print("\n[2] 数据集")
    for rel in ("outputs/dataset/eval_set_120.csv",):
        p = ROOT / rel
        if p.exists():
            n = max(0, len(p.read_text(encoding="utf-8-sig").splitlines()) - 1)
            ok(f"{rel} 存在（{n} 行）")
        else:
            fail(f"{rel} 缺失")
    projects = ROOT / "data/projects"
    if projects.is_dir() and any(projects.iterdir()):
        n = len([d for d in projects.iterdir() if d.is_dir()])
        ok(f"data/projects 下 {n} 个第三方项目")
    else:
        fail("data/projects 为空，需先运行数据集构建脚本下载被测项目")
    manual = ROOT / "data/manual_tests"
    if manual.is_dir():
        ok("data/manual_tests 存在（B4 人工基线）")
    else:
        warn("data/manual_tests 缺失，B4 会全部 skipped（不影响其余 9 个配置）")


def check_llm(llm_url: str, do_call: bool) -> None:
    print("\n[3] LLM 通道")
    models_url = llm_url.rstrip("/") + "/models"
    try:
        with urllib.request.urlopen(models_url, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        n = len(data.get("data", []))
        ok(f"{models_url} 可达，{n} 个模型")
    except Exception as exc:  # noqa: BLE001
        fail(f"{models_url} 不可达：{exc}（检查转换服务是否启动 / 地址是否正确）")
        return
    if not do_call:
        return
    payload = json.dumps(
        {
            "model": "minimax-m3.1-flash",
            "messages": [{"role": "user", "content": "回复OK"}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        llm_url.rstrip("/") + "/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["choices"][0]["message"]["content"]
        ok(f"真实调用成功，返回：{text[:30]!r}")
    except Exception as exc:  # noqa: BLE001
        fail(f"真实调用失败：{exc}")


def check_runtime() -> None:
    print("\n[4] 运行环境")
    total, used, free = shutil.disk_usage(ROOT)
    free_gb = free / 1024**3
    if free_gb >= 5:
        ok(f"磁盘剩余 {free_gb:.1f} GB")
    else:
        fail(f"磁盘剩余仅 {free_gb:.1f} GB，建议清理 outputs/ 后再跑")
    try:
        out = subprocess.run(
            [sys.executable, "-c", "import platform;print(platform.system())"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        ok(f"操作系统 {out}")
    except Exception as exc:  # noqa: BLE001
        warn(f"平台检测异常：{exc}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="额外做一次真实 LLM 调用")
    ap.add_argument("--llm-url", default="http://127.0.0.1:8756/v1")
    args = ap.parse_args()

    print("=" * 60)
    print("LLM 测试生成实验 · 上服务器前自检")
    print(f"根目录: {ROOT}")
    print("=" * 60)
    check_python()
    check_dataset()
    check_llm(args.llm_url, args.llm)
    check_runtime()

    print("\n" + "=" * 60)
    if FAILS:
        print(f"结论：未通过（{len(FAILS)} 项阻塞，{len(WARNS)} 项警告）")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print(f"结论：通过（{len(WARNS)} 项警告，可开跑）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
