#!/usr/bin/env python3
"""
并发上限探测器（每个平台/账号/网络的限流阈值都不同，实测优于写死）

思路
----
按阶梯逐档加压（默认 2→4→8→12→16→24），每档并发发一批「无害短请求」
（max_tokens=16、纯文本、不触发 WAF 载荷规则），统计 429 / 传输错误 / 延迟。
一旦某档失败率越界，就回退到上一个"干净档"，并留 20% 安全边际作为建议值。

注意
----
1. 本脚本探测的是「速率型限流」，不是 WAF 载荷拦截。载荷触发型拦截
   （如 sqlparse Token.match 样本）与并发无关，降并发无效，需改载荷本身。
2. 探测使用独立的 LLM client 实例，不读磁盘响应缓存（每次都真实请求）。
3. 结果写入 outputs/reports/concurrency_probe.json，run_batch.sh 会自动读取
   并设置 CONC（可通过 PROBE_FILE=none 禁用）。

用法
----
    python -m scripts.probe_concurrency                    # 标准探测（每档 40 请求）
    python -m scripts.probe_concurrency --per-level 15     # 快速探测
    python -m scripts.probe_concurrency --levels 2,4,8     # 自定义档位
    python -m scripts.probe_concurrency --first-level 4 --last-level 32
    python -m scripts.probe_concurrency --error-rate 0.10  # 自定义失败率阈值
    python -m scripts.probe_concurrency --dry-run          # 不写 JSON
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from config.config import get_settings
from modules.llm_client import OpenAICompatibleClient

PROBE_PROMPT = "Reply with the single word: OK"


@dataclass
class LevelResult:
    """单档并发的探测结果"""

    concurrency: int
    total: int
    ok: int
    rate_limited_429: int
    errors: int
    error_types: dict[str, int]
    avg_latency_s: float
    p95_latency_s: float
    error_rate: float
    clean: bool


def probe_one(client: OpenAICompatibleClient, idx: int) -> tuple[bool, str, float]:
    """发一个短请求，返回 (是否成功, 错误类型, 耗时秒)"""
    start = time.monotonic()
    try:
        resp = client.generate_text(prompt=PROBE_PROMPT, temperature=0.0, max_tokens=16)
        elapsed = time.monotonic() - start
        if resp.text.strip():
            return True, "", elapsed
        return False, "empty_response", elapsed
    except Exception as exc:  # noqa: BLE001
        elapsed = time.monotonic() - start
        msg = str(exc).lower()
        if "429" in msg or "rate limit" in msg or "限流" in msg:
            return False, "rate_limit_429", elapsed
        if "403" in msg or "forbidden" in msg:
            return False, "forbidden_403", elapsed
        if "timeout" in msg or "deadline" in msg:
            return False, "timeout", elapsed
        return False, type(exc).__name__, elapsed


def probe_level(level: int, count: int, timeout_s: int) -> LevelResult:
    """单档并发探测：每档新建独立 client，规避连接池默认上限干扰"""
    settings = get_settings()
    client = OpenAICompatibleClient(
        base_url=settings.model.base_url,
        api_key=settings.model.api_key,
        model_name=settings.model.model_name,
        temperature=0.0,
        max_tokens=16,
        timeout=min(timeout_s, 60),
        max_retries=0,  # 探测要如实记录失败，不做重试掩盖限流
    )
    # 探测必须每次都是真实网络请求：命中磁盘缓存会掩盖限流，使结果失真
    client._cache_enabled = False

    outcomes: list[tuple[bool, str, float]] = []
    with ThreadPoolExecutor(max_workers=level) as executor:
        futures = [executor.submit(probe_one, client, i) for i in range(count)]
        try:
            for future in as_completed(futures, timeout=timeout_s + 30):
                try:
                    outcomes.append(future.result())
                except Exception as exc:  # noqa: BLE001
                    outcomes.append((False, type(exc).__name__, 0.0))
        except TimeoutError:
            for future in futures:
                future.cancel()
            outcomes.append((False, "level_timeout", float(timeout_s + 30)))

    ok = sum(1 for success, _, _ in outcomes if success)
    error_types: dict[str, int] = {}
    for success, err, _ in outcomes:
        if not success and err:
            error_types[err] = error_types.get(err, 0) + 1
    latencies = sorted(lat for _, _, lat in outcomes if lat > 0)
    avg_latency = sum(latencies) / len(latencies) if latencies else 0.0
    p95 = latencies[int(len(latencies) * 0.95)] if latencies else 0.0
    error_rate = 1 - ok / max(1, len(outcomes))

    return LevelResult(
        concurrency=level,
        total=len(outcomes),
        ok=ok,
        rate_limited_429=error_types.get("rate_limit_429", 0),
        errors=len(outcomes) - ok,
        error_types=error_types,
        avg_latency_s=round(avg_latency, 2),
        p95_latency_s=round(p95, 2),
        error_rate=round(error_rate, 4),
        clean=False,  # 由 main 按阈值判定
    )


def recommend(results: list[LevelResult], max_clean: int, margin: float) -> int:
    """取最大干净档，留安全边际；若所有档都失败则保守返回 1"""
    if max_clean <= 1:
        return 1
    candidate = max(1, int(max_clean * (1 - margin)))
    # 建议值不能低于已验证干净的最低档
    clean_levels = [r.concurrency for r in results if r.clean]
    return max(candidate, min(clean_levels))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM 通道速率型并发上限探测")
    parser.add_argument("--per-level", type=int, default=40, help="每档请求数（默认 40）")
    parser.add_argument(
        "--levels", default=None,
        help="自定义档位，逗号分隔（如 2,4,8,12）；指定后忽略 --first/--last",
    )
    parser.add_argument("--first-level", type=int, default=2, help="起始并发（默认 2）")
    parser.add_argument("--last-level", type=int, default=24, help="最高并发（默认 24）")
    parser.add_argument(
        "--error-rate", type=float, default=0.05,
        help="单档失败率阈值，超过即判该档不干净（默认 0.05）",
    )
    parser.add_argument(
        "--429-only", action="store_true",
        help="只把 429 视为越界（默认任何错误都计入失败率）",
    )
    parser.add_argument(
        "--timeout", type=int, default=90, help="单请求超时秒数（默认 90）"
    )
    parser.add_argument(
        "--margin", type=float, default=0.20,
        help="最大干净档的安全边际（默认 0.20，即取 80%%）",
    )
    parser.add_argument(
        "--out",
        default="outputs/reports/concurrency_probe.json",
        help="结果 JSON 路径（默认 outputs/reports/concurrency_probe.json）",
    )
    parser.add_argument("--dry-run", action="store_true", help="不写 JSON")
    args = parser.parse_args(argv)

    if args.levels:
        levels = [int(x.strip()) for x in args.levels.split(",") if x.strip()]
    else:
        levels = []
        level = args.first_level
        while level <= args.last_level:
            levels.append(level)
            level = level * 2 if level >= 2 else level + 1
        if levels[-1] != args.last_level:
            levels.append(args.last_level)

    settings = get_settings()
    print(f"[probe] 端点: {settings.model.base_url}")
    print(f"[probe] 模型: {settings.model.model_name}")
    print(f"[probe] 档位: {levels}，每档 {args.per_level} 请求，失败率阈值 {args.error_rate}")
    print("[probe] 提示: 短文本探测只测速率限流，不测 WAF 载荷拦截\n")

    # 预检：先发一个请求确认通道可用。鉴权/代理未启动等问题必须显式报错，
    # 否则整批探测全失败会被误判成"并发上限=1"。
    warmup = probe_level(1, 1, args.timeout)
    if warmup.ok == 0:
        print(
            f"[probe] ❌ 通道预检失败（{warmup.error_types}）。"
            "请确认代理已启动且登录态有效（wb_llm_proxy/signin.js whoami），"
            "然后再跑探测。",
            file=sys.stderr,
        )
        return 2
    print(f"[probe] 通道预检通过（{warmup.avg_latency_s}s）\n")

    results: list[LevelResult] = []
    max_clean = 0
    clean_streak = 0
    for level in levels:
        print(f"[probe] 并发 {level}: 发 {args.per_level} 个请求 …", flush=True)
        result = probe_level(level, args.per_level, args.timeout)
        if getattr(args, "429_only", False):
            # argparse 把 --429-only 存为属性 "429_only"（数字开头，用 getattr 读取）
            bad = result.rate_limited_429
            result.error_rate = round(bad / max(1, result.total), 4)
        else:
            bad = result.errors
        result.clean = result.error_rate <= args.error_rate
        results.append(result)
        print(
            f"  成功 {result.ok}/{result.total} | 429={result.rate_limited_429} "
            f"| 错误={result.error_types or '无'} | 均延迟={result.avg_latency_s}s "
            f"P95={result.p95_latency_s}s | {'干净' if result.clean else '越界'}",
            flush=True,
        )
        if result.clean:
            max_clean = level
            clean_streak += 1
        else:
            clean_streak = 0
            # 连续两档失败才提前停，避免单次抖动误判
            if len(results) >= 2 and not results[-2].clean:
                print("[probe] 连续两档越界，提前停止加压")
                break

    suggested = recommend(results, max_clean, args.margin)
    print(f"\n[probe] 最大干净并发: {max_clean}")
    print(f"[probe] 建议并发（留 {int(args.margin * 100)}% 边际）: {suggested}")

    if not args.dry_run:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "endpoint": settings.model.base_url,
            "model": settings.model.model_name,
            "per_level": args.per_level,
            "error_rate_threshold": args.error_rate,
            "max_clean_concurrency": max_clean,
            "recommended_concurrency": suggested,
            "margin": args.margin,
            "levels": [asdict(r) for r in results],
            "notes": (
                "速率型限流探测；WAF 载荷拦截不在探测范围。"
                "run_batch.sh 会自动读取本文件的 recommended_concurrency 作为 CONC。"
            ),
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[probe] 结果已写入 {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
