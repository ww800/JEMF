"""
统一实验编排入口（步骤 41，阶段三）
=====================================
命令行:
    python -m scripts.run_experiment --config B1..B8 --target-file x.py --method f --seed 42
    python -m scripts.run_experiment --config B8 --samples samples.csv --seeds 42,2024,2025 --force

同口径保证：
- 八组配置由 config/profiles.py 中同一份 profile 表驱动；
- 同评测集：配置 × 种子 × 同一 sample 列表的笛卡尔积；
- 同模型：整批实验只创建一个 LLM 客户端实例并复用；
- 同种子列表：所有配置共享 --seed / --seeds / 全局配置中的种子；
- 同指标：全部经由 core/pipeline.py 的 MetricEvaluator 计算。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from config.config import get_settings
from config.experiment import load_experiment_config
from config.profiles import get_profile, list_profiles
from core.pipeline import Pipeline
from core.recorder import Recorder
from core.stack_dump import (
    cancel_watchdog,
    capture_timeout_evidence,
    format_current_stacks,
    install_watchdog,
)
from models.record import SampleRecord
from modules.llm_client import BaseLLMClient, get_llm_client
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 命令行解析
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="B1～B8 统一实验编排入口（阶段三）",
    )
    parser.add_argument(
        "--config",
        required=True,
        help="配置名：B1 / B1,B2 / B1..B8 / all",
    )
    parser.add_argument("--target-file", help="单个被测文件路径")
    parser.add_argument("--method", help="被测方法名，支持 Class.method")
    parser.add_argument(
        "--samples",
        default=None,
        help="样本 CSV（列：file, method, project?, commit?）；"
        "缺省时回退到阶段五默认评测集 outputs/dataset/eval_set_120.csv",
    )
    # ---- 步骤 49：全量批量运行编排开关（均为可选，不改变既有默认行为） ----
    parser.add_argument(
        "--limit", type=int, default=None, help="只取筛选后前 N 个样本"
    )
    parser.add_argument(
        "--sample-ids", default=None,
        help="逗号分隔的 sample_id 精确清单（最高优先级，命中即忽略其余筛选）",
    )
    parser.add_argument(
        "--complexity", default=None,
        help="按复杂度层过滤：simple,medium,complex（可逗号组合）",
    )
    parser.add_argument(
        "--per-level", type=int, default=None,
        help="分层抽样：每个复杂度层各取 N 个（层内按项目轮转，顺序确定，可复现）",
    )
    parser.add_argument(
        "--projects", default=None,
        help="按项目过滤：逗号分隔的项目名，如 sqlparse,click",
    )
    parser.add_argument(
        "--include-backup", action="store_true",
        help="包含备用样本（默认只跑主选 is_backup=false）",
    )
    parser.add_argument("--seed", type=int, default=None, help="单一种子")
    parser.add_argument("--seeds", default=None, help="逗号分隔的种子列表，如 42,2024,2025")
    parser.add_argument("--force", action="store_true", help="忽略断点续跑标记")
    parser.add_argument("--dry-run", action="store_true", help="只打印任务清单，不执行")
    parser.add_argument("--output-csv", default=None, help="汇总 CSV 输出路径")
    parser.add_argument(
        "--llm-concurrency",
        type=int,
        default=4,
        help=(
            "外层 LLM 并发门控：同时最多多少个 run 各自独立调 LLM。"
            "默认 4（2026-11-18 bug #25：25 路会触发积分通道的腾讯云 WAF 403，"
            "历史成功批次均为 4 路；直连 Ark 可适度提高到 10～25）"
        ),
    )
    return parser


def parse_configs(raw: str) -> list[str]:
    """解析配置名：支持 B1..B8、逗号列表与 all"""
    text = str(raw).strip()
    if text.lower() == "all":
        return list_profiles()

    names: list[str] = []
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        if ".." in item:
            start, end = [seg.strip().upper() for seg in item.split("..", 1)]
            all_names = list_profiles()
            if start not in all_names or end not in all_names:
                raise ValueError(f"非法配置区间: {item}")
            begin, finish = all_names.index(start), all_names.index(end)
            if begin > finish:
                begin, finish = finish, begin
            names.extend(all_names[begin:finish + 1])
        else:
            profile = get_profile(item)
            names.append(profile.config_name)
    # 去重且保持顺序
    return list(dict.fromkeys(names))


def parse_seeds(args: argparse.Namespace) -> list[int]:
    """种子优先级：--seeds > --seed > 全局配置 random_seeds"""
    settings = get_settings()
    seeds: list[int] = []
    if args.seeds:
        seeds.extend(int(item.strip()) for item in args.seeds.split(",") if item.strip())
    if args.seed is not None:
        seeds.append(int(args.seed))
    if not seeds:
        seeds = [int(item) for item in settings.iteration.random_seeds]
    return list(dict.fromkeys(seeds))


# ============================================================
# 2. 样本加载
# ============================================================
class SampleTask:
    """一个待执行的样本任务"""

    def __init__(
        self,
        target_file: Path,
        method: str,
        project: str = "",
        commit: str = "",
        sample_id: Optional[str] = None,
        sample: Optional[SampleRecord] = None,
        target_code: str = "",
        class_name: Optional[str] = None,
        row_meta: Optional[dict] = None,
    ) -> None:
        self.target_file = target_file
        self.method = method
        self.project = project
        self.commit = commit
        self.sample_id = sample_id
        self.sample = sample
        self.target_code = target_code
        # 阶段五：eval_set CSV 行提供的类名与元数据（loc/cc/分层等）
        self.class_name = class_name
        self.row_meta = dict(row_meta or {})
        # Pynguin 需要整模块上下文；这两项只在该配置下使用
        self.module_code = ""
        self.method_range: tuple[int, int] | None = None


def _resolve_file(raw: str, base: Path) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    candidate = (base / path)
    if candidate.exists():
        return candidate
    cwd_candidate = Path.cwd() / path
    return cwd_candidate if cwd_candidate.exists() else candidate


def _resolve_sample_file(
    raw: str, base: Path, project: str, version: str
) -> Path:
    """
    解析样本文件路径。

    eval_set CSV 中的 file 是项目内相对路径（如 sqlparse/engine/grouping.py），
    既不在 CSV 同目录也不在当前目录，需要回退到 data/projects/<project>-<version>/。
    """
    path = _resolve_file(raw, base)
    if path.is_file():
        return path
    from config.dataset import get_dataset_config

    root = get_dataset_config().project_root
    roots: list[Path] = []
    if project:
        if version:
            roots.append(root / f"{project}-{version}")
        roots.extend(sorted(root.glob(f"{project}-*")))
    for project_root in roots:
        candidate = project_root / raw
        if candidate.is_file():
            return candidate
    return path


def _parse_csv_list(raw: Optional[str]) -> list[str]:
    """解析逗号分隔参数为去空格列表"""
    if not raw:
        return []
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def _truthy(text: object) -> bool:
    """CSV 字符串布尔解析（is_backup 列）"""
    return str(text or "").strip().lower() in ("true", "1", "yes", "on")


def _normalize_complexity_filter(raw_values: list[str]) -> set[str]:
    """把 simple/medium/complex 过滤值映射到评测集口径（简单/中等/复杂）"""
    from modules.dataset_builder import normalize_level

    return {normalize_level(value) for value in raw_values}


LEVEL_ORDER = ("简单", "中等", "复杂")


def stratified_per_level(tasks: list[SampleTask], n: int) -> list[SampleTask]:
    """
    每个复杂度层各取 n 个样本（层内按项目轮转，保证跨项目均衡）。

    为什么不用 --limit：--limit 是对筛选结果整体截断，传入多个复杂度时会全落在
    排序靠前的层上（例如全部取到简单样本），无法做分层。

    确定性：层内保持 CSV 原始顺序，项目名排序后轮转取，同一份 CSV 结果恒定，
    不受种子影响 —— 便于跨轮次、跨配置严格配对。
    """
    from modules.dataset_builder import normalize_level

    groups: dict[str, list[SampleTask]] = {level: [] for level in LEVEL_ORDER}
    for task in tasks:
        level = normalize_level(str(task.row_meta.get("complexity_level", "")))
        groups.setdefault(level, []).append(task)

    picked: list[SampleTask] = []
    for level in LEVEL_ORDER:
        bucket = groups.get(level) or []
        if not bucket:
            continue
        by_project: dict[str, list[SampleTask]] = {}
        for task in bucket:
            by_project.setdefault(task.project or "", []).append(task)
        # 队列按项目名排序，保证顺序稳定可复现
        queues = [list(items) for _, items in sorted(by_project.items())]
        chosen: list[SampleTask] = []
        while len(chosen) < n and any(queues):
            progressed = False
            for queue in queues:
                if not queue:
                    continue
                chosen.append(queue.pop(0))
                progressed = True
                if len(chosen) >= n:
                    break
            if not progressed:
                break
        picked.extend(chosen)
    return picked


def apply_sample_filters(
    tasks: list[SampleTask], args: argparse.Namespace
) -> list[SampleTask]:
    """
    步骤 49 编排筛选：--sample-ids > --include-backup/--complexity/--projects > --per-level > --limit。

    说明:
        - 默认只保留主选样本（is_backup=false），--include-backup 才放行备用；
        - --sample-ids 精确命中即返回（最高优先级，不再套用其他筛选）；
        - --per-level N 在每个复杂度层各取 N 个（层内项目轮转，结果确定）；
        - --limit 在全部筛选之后截取前 N 个（与 --per-level 同给时 limit 生效在最后）。
    """
    sample_ids = set(_parse_csv_list(getattr(args, "sample_ids", None)))
    if sample_ids:
        return [task for task in tasks if (task.sample_id or "") in sample_ids]

    if not getattr(args, "include_backup", False):
        tasks = [task for task in tasks if not task.row_meta.get("is_backup")]

    complexity_values = _parse_csv_list(getattr(args, "complexity", None))
    if complexity_values:
        from modules.dataset_builder import normalize_level

        wanted = _normalize_complexity_filter(complexity_values)
        tasks = [
            task
            for task in tasks
            if normalize_level(str(task.row_meta.get("complexity_level", ""))) in wanted
        ]

    projects = set(_parse_csv_list(getattr(args, "projects", None)))
    if projects:
        tasks = [task for task in tasks if task.project in projects]

    per_level = getattr(args, "per_level", None)
    if per_level:
        tasks = stratified_per_level(tasks, int(per_level))

    limit = getattr(args, "limit", None)
    if limit is not None:
        tasks = tasks[: int(limit)]
    return tasks


def _default_samples_csv() -> Path:
    """阶段五默认样本源：outputs/dataset/eval_set_120.csv"""
    return load_experiment_config().eval_csv


def load_tasks(args: argparse.Namespace) -> list[SampleTask]:
    """从单文件参数或 CSV 构建样本任务列表，并应用编排筛选开关"""
    samples_arg = args.samples
    if not samples_arg and not (args.target_file and args.method):
        # 步骤 49：既未给 --samples 也未给单文件参数时，回退到默认评测集
        samples_arg = str(_default_samples_csv())

    if samples_arg:
        csv_path = Path(samples_arg)
        if not csv_path.is_absolute() and not csv_path.exists():
            csv_path = Path.cwd() / csv_path
        if not csv_path.exists():
            raise FileNotFoundError(f"样本 CSV 不存在: {csv_path}")
        tasks: list[SampleTask] = []
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                raw_file = row.get("file") or row.get("target_file") or row.get("path")
                method = row.get("method") or row.get("method_name")
                if not raw_file or not method:
                    logger.warning("跳过缺少 file/method 的 CSV 行: %s", row)
                    continue
                project = (row.get("project") or "").strip()
                commit = (row.get("commit") or "").strip()
                version = (
                    (row.get("source_version") or "").strip()
                    or commit.split("+")[0].strip()
                )
                class_name = (row.get("class_name") or "").strip() or None
                tasks.append(
                    SampleTask(
                        target_file=_resolve_sample_file(
                            raw_file, csv_path.parent, project, version
                        ),
                        method=method.strip(),
                        project=project,
                        commit=commit,
                        sample_id=(row.get("sample_id") or "").strip() or None,
                        class_name=class_name,
                        row_meta={
                            "file": raw_file.strip(),
                            "class_name": class_name or "",
                            "loc": (row.get("loc") or "").strip(),
                            "cyclomatic_complexity": (
                                row.get("cyclomatic_complexity") or ""
                            ).strip(),
                            "complexity_level": (
                                row.get("complexity_level") or ""
                            ).strip(),
                            "function_type": (row.get("function_type") or "").strip(),
                            "is_backup": _truthy(row.get("is_backup")),
                        },
                    )
                )
        return apply_sample_filters(tasks, args)

    if not args.target_file or not args.method:
        raise ValueError("必须提供 --target-file 与 --method，或使用 --samples")
    return [SampleTask(target_file=_resolve_file(args.target_file, Path.cwd()), method=args.method)]


def materialize_task(task: SampleTask) -> None:
    """提取方法源码并补齐 SampleRecord（类方法用 class_name+method_name 定位）"""
    from scripts.run_baseline import extract_method_source, extract_module_source

    if not task.target_file.exists():
        raise FileNotFoundError(f"被测文件不存在: {task.target_file}")
    qualified = (
        f"{task.class_name}.{task.method}"
        if task.class_name and "." not in task.method
        else task.method
    )
    target_code, sample = extract_method_source(task.target_file, qualified)
    if task.project:
        sample.project = task.project
    if task.commit:
        sample.commit = task.commit
    if task.sample_id:
        sample.sample_id = task.sample_id
    # 阶段五：评测集 CSV 行的静态元数据优先于现算结果（与阶段四标注口径一致）
    meta = task.row_meta
    if meta:
        if meta.get("file"):
            sample.file = meta["file"]
        if meta.get("class_name"):
            sample.class_name = meta["class_name"]
        if meta.get("method_name"):
            sample.method_name = meta["method_name"]
        try:
            if meta.get("loc"):
                sample.loc = int(meta["loc"])
            if meta.get("cyclomatic_complexity"):
                sample.cyclomatic_complexity = int(meta["cyclomatic_complexity"])
        except (TypeError, ValueError):
            pass
        if meta.get("complexity_level"):
            sample.complexity_level = meta["complexity_level"]
        if meta.get("function_type"):
            sample.function_type = meta["function_type"]
    task.sample = sample
    task.target_code = target_code
    # B3 使用整模块源码；提前算好，避免每个配置重复解析
    task.module_code, task.method_range = extract_module_source(task.target_file, qualified)


# ============================================================
# 3. 执行与汇总
# ============================================================
SUMMARY_FIELDS = [
    "config", "seed", "model", "sample_id", "project", "method", "status",
    "SC", "BC", "ER", "MS", "HR", "TC", "rounds",
    "prompt_mode", "approx_sota", "elapsed_seconds", "fail_reason",
]


def _row_from_result(
    config_name: str,
    seed: int,
    task: SampleTask,
    result,
    status_override: Optional[str] = None,
) -> dict:
    metrics = result.final_metrics if result is not None else {}
    return {
        "config": config_name,
        "seed": seed,
        "model": (
            get_settings().model.model_name
            if get_profile(config_name).source == "llm"
            else ""
        ),
        "sample_id": task.sample.sample_id if task.sample else (task.sample_id or task.method),
        "project": task.sample.project if task.sample else task.project,
        "method": task.sample.method_name if task.sample else task.method,
        "status": status_override or (result.status if result is not None else "not_run"),
        "SC": round(float(metrics.get("statement_coverage", 0.0)), 4),
        "BC": round(float(metrics.get("branch_coverage", 0.0)), 4),
        "ER": round(float(metrics.get("executable_rate", 0.0)), 4),
        "MS": round(float(metrics.get("mutation_score", 0.0)), 4),
        "HR": round(float(metrics.get("hallucination_rate", 0.0)), 4),
        "TC": int(metrics.get("token_cost", 0)),
        "rounds": int(metrics.get("rounds", 0)),
        "prompt_mode": str(metrics.get("prompt_mode", "")),
        "approx_sota": bool(metrics.get("approx_sota", False)),
        "elapsed_seconds": round(float(getattr(result, "elapsed_seconds", 0.0)), 3),
        "fail_reason": (result.fail_reason if result is not None else "") or "",
    }


def _print_summary(rows: list[dict]) -> None:
    headers = ["config", "seed", "sample_id", "status", "SC", "BC", "ER", "MS", "HR", "TC", "rounds"]
    print("\n" + "=" * 110)
    print("实验汇总（每样本一行；SC/BC/ER/MS/HR 为 0～1，TC 为 token 数）")
    print("=" * 110)
    print(
        f"{headers[0]:<6} {headers[1]:<6} {headers[2]:<34} {headers[3]:<10} "
        f"{headers[4]:>6} {headers[5]:>6} {headers[6]:>6} {headers[7]:>6} "
        f"{headers[8]:>6} {headers[9]:>7} {headers[10]:>6}"
    )
    print("-" * 110)
    for row in rows:
        print(
            f"{row['config']:<6} {row['seed']:<6} {str(row['sample_id']):<34} {row['status']:<10} "
            f"{row['SC']:>6.4f} {row['BC']:>6.4f} {row['ER']:>6.4f} {row['MS']:>6.4f} "
            f"{row['HR']:>6.4f} {row['TC']:>7} {row['rounds']:>6}"
        )


def _csv_row_key(row: dict) -> tuple:
    """汇总 CSV 的样本主键：config + seed + sample_id（均转字符串以便跨读写对齐）。"""
    return (
        str(row.get("config", "")),
        str(row.get("seed", "")),
        str(row.get("sample_id", "")),
    )


def _write_summary_csv(rows: list[dict], output: Optional[str]) -> Path:
    """
    写入（累积合并）汇总 CSV。

    背景（2026-11-28）：run_batch.sh 多轮循环每轮都用同一个 --output-csv 调用本脚本，
    旧实现每轮 open("w") 覆盖，跑完只剩最后一轮视图（我们全量跑完时 CSV 只剩 B9/B10，
    论文数据被迫改从 samples/*.json 重建）。改为按样本主键累积合并：
    读回已存在的 CSV 行，与本次 rows 合并，主键相同的新行覆盖旧行，写回全部。
    这样断点续跑/多轮跑批不会再丢历史轮次数据。
    """
    settings = get_settings()
    if output:
        path = Path(output)
        if not path.is_absolute():
            path = settings.path.project_root / path
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = settings.path.reports_dir / f"experiment_summary_{stamp}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)

    # 去重合并：先载入已有行，再用本次结果按主键覆盖/追加
    merged: dict[tuple, dict] = {}
    if path.exists():
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                for old in csv.DictReader(handle):
                    merged[_csv_row_key(old)] = {
                        key: old.get(key, "") for key in SUMMARY_FIELDS
                    }
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取已有汇总 CSV 失败，将只写本轮数据 %s: %s", path, exc)
            merged = {}
    for row in rows:
        merged[_csv_row_key(row)] = {key: row.get(key, "") for key in SUMMARY_FIELDS}

    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        for key in sorted(merged):
            writer.writerow(merged[key])
    return path


def _create_llm(needed: bool) -> Optional[BaseLLMClient]:
    """整批实验只创建一个 LLM 客户端（同模型口径）"""
    if not needed:
        return None
    try:
        return get_llm_client()
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 客户端创建失败，LLM 配置将记为 failed: %s", exc)
        return None


# ============================================================
# 3.0 通道预检 + 传输层失败识别（2026-11-18 新增）
# ============================================================
# 事故背景：积分代理进程被宿主回收后，整批 150 个任务在 4 分钟内
# 全部以 "Connection error" 失败，而且每个都写了 .done ——
# 断点把「基础设施挂了」记成「任务跑完了」，续跑直接全跳过。
# 两道防线：
#   1) 开跑前做一次极小探测，不通就一个任务都不提交（不污染断点）；
#   2) 万一跑到中途断链，把这类失败的 .done 撤回，下一轮自动重试。
_TRANSPORT_ERROR_MARKERS = (
    "connection error",
    "connecterror",
    "apiconnection",
    "remoteprotocol",
    "connection refused",
    "connection reset",
    "connection aborted",
    "server disconnected",
    # 2026-11-18 bug #25：并发 25 路打积分通道触发腾讯云 WAF，
    # 返回 403 + HTML 拦截页，被当成普通生成失败写进 .done。
    # 这类失败同样是「基础设施拒绝」，不该占用断点，降并发后可重试。
    "permissiondeniederror",
    "waf拦截",
    "您的请求已中断",
    "error code: 403",
)


def _is_transport_failure(fail_reason: Optional[str]) -> bool:
    """判断失败是否属于传输层（代理/网络），这类失败不该占用断点。"""
    if not fail_reason:
        return False
    low = str(fail_reason).lower()
    return any(marker in low for marker in _TRANSPORT_ERROR_MARKERS)


def _probe_llm(llm_client: Optional[BaseLLMClient]) -> tuple[bool, str]:
    """开跑前的最小连通性探测（约 200 token）。"""
    if llm_client is None:
        return False, "LLM 客户端未创建（检查 .env 的 LLM_BASE_URL / LLM_MODEL_NAME）"
    try:
        resp = llm_client.generate_text(
            "只回复 ok", system_prompt="你是连通性探测客户端，只回复 ok", max_tokens=16
        )
        usage = getattr(resp, "token_usage", {}) or {}
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        return True, f"model={get_settings().model.model_name} tokens={tokens}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"



# ============================================================
# 3.1 步骤 49：运行 manifest 与失败归因落盘
# ============================================================
def write_run_manifest(
    run_id: str,
    config_name: str,
    seed: int,
    profile,
    tasks: list[SampleTask],
    args: argparse.Namespace,
    started_at: str,
) -> Path:
    """
    每次运行在 outputs/experiments/<run_id>/ 写 manifest.json：
    模型名、config、seed、样本数、筛选条件、开始时间。
    """
    settings = get_settings()
    exp_config = load_experiment_config()
    manifest = {
        "run_id": run_id,
        "config": config_name,
        "seed": seed,
        "model_name": settings.model.model_name if profile.source == "llm" else "",
        "source": profile.source,
        "sample_count": len(tasks),
        "sample_ids": [task.sample_id or task.method for task in tasks],
        "filters": {
            "limit": getattr(args, "limit", None),
            "sample_ids": _parse_csv_list(getattr(args, "sample_ids", None)),
            "complexity": _parse_csv_list(getattr(args, "complexity", None)),
            "projects": _parse_csv_list(getattr(args, "projects", None)),
            "per_level": getattr(args, "per_level", None),
            "include_backup": bool(getattr(args, "include_backup", False)),
            "samples_csv": args.samples or str(_default_samples_csv()),
        },
        "started_at": started_at,
    }
    run_dir = exp_config.experiments_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_run_failures(run_id: str, rows: list[dict]) -> Optional[Path]:
    """
    把本次运行中失败的样本按 fail_reason 分类落盘（不中断整体实验）。

    分类口径与 scripts/aggregate_results.py 的失败归因保持一致。
    """
    from scripts.aggregate_results import classify_fail_reason

    failed = [row for row in rows if row.get("status") == "failed"]
    if not failed:
        return None
    exp_config = load_experiment_config()
    run_dir = exp_config.experiments_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "failures.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["config", "seed", "sample_id", "fail_category", "fail_reason"],
        )
        writer.writeheader()
        for row in failed:
            reason = row.get("fail_reason", "")
            writer.writerow(
                {
                    "config": row.get("config", ""),
                    "seed": row.get("seed", ""),
                    "sample_id": row.get("sample_id", ""),
                    "fail_category": classify_fail_reason(reason),
                    "fail_reason": reason,
                }
            )
    return path


# ============================================================
# 4. 主流程
# ============================================================
def _preflight_check() -> None:
    """
    启动自检（fail-fast）：coverage / sqlite3 可用性检查。

    背景：云端 IDE 注入的 LD_LIBRARY_PATH 可能带旧版 libsqlite3，
    导致 coverage 运行时 _sqlite3 符号缺失，SC/BC 静默记 0。
    与其跑完几小时才发现指标全 0，不如启动时直接失败。
    """
    try:
        import coverage  # noqa: F401

        import sqlite3

        # 实际触发 _sqlite3 C 扩展加载（符号缺失在这一步暴露，仅 import 不够）
        conn = sqlite3.connect(":memory:")
        conn.execute("SELECT 1")
        conn.close()
    except Exception as exc:  # noqa: BLE001
        print(
            f"[启动自检失败] coverage/sqlite3 异常: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        print(
            "常见原因：环境注入了旧版 libsqlite3（云端 IDE 常见）。修复：\n"
            "  export LD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu:$LD_LIBRARY_PATH\n"
            "  （建议写入 ~/.bashrc 固化）",
            file=sys.stderr,
        )
        raise SystemExit(2)


def main(argv: Optional[Iterable[str]] = None) -> int:
    _preflight_check()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    settings = get_settings()

    try:
        config_names = parse_configs(args.config)
        seeds = parse_seeds(args)
        tasks = load_tasks(args)
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] {exc}", file=sys.stderr)
        return 2

    # 提取源码（dry-run 也做，以便展示真实 sample_id；不调用 LLM）
    for task in tasks:
        try:
            materialize_task(task)
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 样本加载失败 {task.target_file}::{task.method}: {exc}", file=sys.stderr)
            return 2

    recorder = Recorder(settings.path.runs_dir)
    needs_llm = any(get_profile(name).source == "llm" for name in config_names)
    llm_client = _create_llm(needs_llm and not args.dry_run)

    # ---- 通道预检：不通就不要开跑（避免把 150 个任务全记成失败）----
    if needs_llm and not args.dry_run:
        ok, detail = _probe_llm(llm_client)
        if not ok:
            print(
                "[错误] LLM 通道不可用，未提交任何任务（断点未被污染）。\n"
                f"       原因: {detail}\n"
                f"       检查代理服务是否已启动（地址与凭据见 .env 配置），"
                f"例如: curl -s $LLM_BASE_URL/v1/models -H \"Authorization: Bearer $LLM_API_KEY\"",
                file=sys.stderr,
            )
            return 3
        print(f"[通道预检] 通过 — {detail}")

    if args.dry_run:
        print("将执行的实验任务：")
        for config_name in config_names:
            profile = get_profile(config_name)
            for seed in seeds:
                run_id = recorder.build_run_id(
                    config_name,
                    seed,
                    model_name=(
                        settings.model.model_name if profile.source == "llm" else None
                    ),
                )
                for task in tasks:
                    done = recorder.is_done(run_id, task.sample.sample_id, config_name)
                    print(
                        f"[dry-run] config={config_name:<3} seed={seed:<6} "
                        f"sample={task.sample.sample_id:<36} "
                        f"source={profile.source:<8} prompt={profile.prompt_mode:<13} "
                        f"state={'done' if done else 'pending'}"
                    )
        return 0

    rows: list[dict] = []
    # ---- 静默挂起看门狗：周期性把主进程所有线程栈写盘 ----
    # 没有任何超时触发、进程就是不动了（as_completed 死锁/宿主冻结）时，
    # 事后仍能从 outputs/logs/watchdog_*.log 看出卡在哪个阶段。
    watchdog_path = install_watchdog()
    if watchdog_path:
        print(f"[看门狗] 周期性堆栈快照已启用: {watchdog_path}（JEMF_WATCHDOG_INTERVAL=0 可关）")
    # 扁平化并发：config × seed × task 全部提交到同一个池，
    # 配置层也并发（旧实现 as_completed 在 config 循环内，导致配置间串行，
    # --limit 1 冒烟时退化为纯串行）。线程数 = --llm-concurrency。
    concurrency = max(1, args.llm_concurrency)
    print(f"[并发门控] 启用 ThreadPoolExecutor，max_workers={concurrency}（config×seed×样本 全扁平）")

    def _run_one_task(
        config_name: str,
        seed: int,
        task: SampleTask,
        profile: ProfileConfig,
        recorder: Recorder,
        llm_client: Optional[BaseLLMClient],
        run_id: str,
        force: bool,
    ) -> dict:
        """线程 worker：跑一个 task，返回 row dict"""
        # B3（Pynguin）以整模块为输入，其余配置以单方法为输入
        use_module = profile.source == "pynguin"
        pipeline = Pipeline(
            target_code=(
                task.module_code or task.target_code
            ) if use_module else task.target_code,
            sample=task.sample,
            config_name=config_name,
            seed=seed,
            recorder=recorder,
            llm_client=llm_client,
            run_id=run_id,
            force=force,
            target_file=task.target_file,
            method_line_range=task.method_range if use_module else None,
        )
        result = pipeline.run()
        return _row_from_result(config_name, seed, task, result)

    # ---- 预构建所有 run 的 run_id / manifest / 归属表 ----
    pending_futures: dict = {}
    run_rows_by_id: dict[str, list[dict]] = {}
    run_ctx: dict[str, tuple[str, int, ProfileConfig]] = {}

    # ---- 提交任务 ----
    # 不用 `with ThreadPoolExecutor(...)`：`with` 退出会 join 所有 worker 线程，
    # 某个任务卡死时整批永久挂起（线程非 daemon，连解释器退出都会被 atexit join 卡住）。
    executor = ThreadPoolExecutor(max_workers=concurrency)
    for config_name in config_names:
        profile = get_profile(config_name)
        for seed in seeds:
            run_id = recorder.build_run_id(
                config_name,
                seed,
                model_name=(
                    settings.model.model_name if profile.source == "llm" else None
                ),
            )
            started_at = datetime.now().isoformat(timespec="seconds")
            write_run_manifest(run_id, config_name, seed, profile, tasks, args, started_at)
            run_rows_by_id.setdefault(run_id, [])
            run_ctx[run_id] = (config_name, seed, profile)

            for task in tasks:
                if not args.force and recorder.is_done(
                    run_id, task.sample.sample_id, config_name
                ):
                    logger.info(
                        "跳过已完成任务 %s / %s / %s", config_name, seed, task.sample.sample_id
                    )
                    run_rows_by_id[run_id].append(
                        _row_from_result(
                            config_name, seed, task, None, status_override="already_done"
                        )
                    )
                    continue

                future = executor.submit(
                    _run_one_task,
                    config_name, seed, task, profile, recorder, llm_client, run_id, args.force,
                )
                pending_futures[future] = (run_id, config_name, seed, task)

    # ---- 统一收集：所有配置/种子的任务并发完成 ----
    # 用 wait(timeout) 轮询而不是 as_completed：as_completed 在没有任何 future 完成时
    # 会无限阻塞，无法暴露"卡住"。这里带停滞检测：超过 JEMF_STALL_TIMEOUT（默认 30min）
    # 无任何任务完成 → 落盘全线程堆栈并退出，靠 .done 续跑（已完成的不重复烧额度）。
    pending = set(pending_futures)
    last_progress = time.monotonic()
    try:
        stall_limit = float(os.environ.get("JEMF_STALL_TIMEOUT", "1800"))
    except ValueError:
        stall_limit = 1800.0
    stalled = False
    while pending:
        done, pending = wait(pending, timeout=60, return_when=FIRST_COMPLETED)
        if not done:
            idle = time.monotonic() - last_progress
            if stall_limit > 0 and idle >= stall_limit:
                stalled = True
                running = [pending_futures[f] for f in pending]
                evidence = capture_timeout_evidence(
                    label="batch_stall",
                    command=["<run_experiment>", *sys.argv[1:]],
                    pid=None,
                    timeout=stall_limit,
                    elapsed=idle,
                    stdout_tail="\n".join(
                        f"{c} / {s} / {t.sample.sample_id}" for (_r, c, s, t) in running[:20]
                    ),
                    stderr_tail=f"停滞 {idle:.0f}s，未完成任务数 {len(pending)}",
                    child_stacks=format_current_stacks("批次停滞时的主进程堆栈"),
                )
                print(
                    f"\n[停滞] 已 {idle/60:.1f} 分钟无任务完成，判定挂起。\n"
                    f"       未完成: " + ", ".join(
                        f"{c}/{s}/{t.sample.sample_id}" for (_r, c, s, t) in running[:10]
                    ) +
                    f"\n       堆栈证据: {evidence}\n"
                    f"       已完成任务已写 .done，直接重跑同一命令即可续跑。",
                    file=sys.stderr,
                    flush=True,
                )
                break
            continue
        last_progress = time.monotonic()
        for future in done:
            run_id, config_name, seed, task = pending_futures[future]
            try:
                row = future.result()
                run_rows_by_id[run_id].append(row)
                # 传输层失败不占用断点：撤回 .done，下一轮续跑自动重试
                if row.get("status") == "failed" and _is_transport_failure(
                    row.get("fail_reason")
                ):
                    recorder.unmark_done(run_id, task.sample.sample_id, config_name)
                logger.info(
                    "任务完成 %s / %s / %s → status=%s",
                    config_name, seed, task.sample.sample_id,
                    row.get("status", "unknown"),
                )
            except Exception as exc:  # noqa: BLE001 - 单任务失败不中断整批
                logger.exception(
                    "任务异常 %s / %s / %s",
                    config_name, seed, task.sample.sample_id,
                )
                recorder.unmark_done(run_id, task.sample.sample_id, config_name)
                run_rows_by_id[run_id].append(
                    _row_from_result(
                        config_name, seed, task, None, status_override="failed"
                    ) | {"fail_reason": f"{type(exc).__name__}: {exc}"}
                )
    executor.shutdown(wait=not stalled, cancel_futures=stalled)
    if stalled:
        # 卡住的线程无法回收，且 atexit 会 join 它们 → 只能硬退出。
        # 已完成任务的 .done 已落盘，续跑幂等。
        for run_id, run_rows in run_rows_by_id.items():
            write_run_failures(run_id, run_rows)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(4)

    # ---- 按 run_id 落盘失败归因并汇总（保持原有产物结构）----
    for run_id, run_rows in run_rows_by_id.items():
        failure_path = write_run_failures(run_id, run_rows)
        if failure_path:
            logger.info("失败归因已落盘: %s", failure_path)
        rows.extend(run_rows)

    _print_summary(rows)
    csv_path = _write_summary_csv(rows, args.output_csv)
    print(f"\n汇总 CSV 已写入: {csv_path}")
    cancel_watchdog()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
