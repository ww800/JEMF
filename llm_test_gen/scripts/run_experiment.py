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
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from config.config import get_settings
from config.profiles import get_profile, list_profiles
from core.pipeline import Pipeline
from core.recorder import Recorder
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
    parser.add_argument("--samples", help="样本 CSV（列：file, method, project?, commit?）")
    parser.add_argument("--seed", type=int, default=None, help="单一种子")
    parser.add_argument("--seeds", default=None, help="逗号分隔的种子列表，如 42,2024,2025")
    parser.add_argument("--force", action="store_true", help="忽略断点续跑标记")
    parser.add_argument("--dry-run", action="store_true", help="只打印任务清单，不执行")
    parser.add_argument("--output-csv", default=None, help="汇总 CSV 输出路径")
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
    ) -> None:
        self.target_file = target_file
        self.method = method
        self.project = project
        self.commit = commit
        self.sample_id = sample_id
        self.sample = sample
        self.target_code = target_code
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


def load_tasks(args: argparse.Namespace) -> list[SampleTask]:
    """从单文件参数或 CSV 构建样本任务列表"""
    if args.samples:
        csv_path = Path(args.samples)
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
                tasks.append(
                    SampleTask(
                        target_file=_resolve_file(raw_file, csv_path.parent),
                        method=method.strip(),
                        project=(row.get("project") or "").strip(),
                        commit=(row.get("commit") or "").strip(),
                        sample_id=(row.get("sample_id") or "").strip() or None,
                    )
                )
        return tasks

    if not args.target_file or not args.method:
        raise ValueError("必须提供 --target-file 与 --method，或使用 --samples")
    return [SampleTask(target_file=_resolve_file(args.target_file, Path.cwd()), method=args.method)]


def materialize_task(task: SampleTask) -> None:
    """提取方法源码并补齐 SampleRecord"""
    from scripts.run_baseline import extract_method_source, extract_module_source

    if not task.target_file.exists():
        raise FileNotFoundError(f"被测文件不存在: {task.target_file}")
    target_code, sample = extract_method_source(task.target_file, task.method)
    if task.project:
        sample.project = task.project
    if task.commit:
        sample.commit = task.commit
    if task.sample_id:
        sample.sample_id = task.sample_id
    task.sample = sample
    task.target_code = target_code
    # B3 使用整模块源码；提前算好，避免每个配置重复解析
    task.module_code, task.method_range = extract_module_source(task.target_file, task.method)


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


def _write_summary_csv(rows: list[dict], output: Optional[str]) -> Path:
    settings = get_settings()
    if output:
        path = Path(output)
        if not path.is_absolute():
            path = settings.path.project_root / path
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = settings.path.reports_dir / f"experiment_summary_{stamp}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in SUMMARY_FIELDS})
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
# 4. 主流程
# ============================================================
def main(argv: Optional[Iterable[str]] = None) -> int:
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
                if not args.force and recorder.is_done(
                    run_id, task.sample.sample_id, config_name
                ):
                    logger.info(
                        "跳过已完成任务 %s / %s / %s", config_name, seed, task.sample.sample_id
                    )
                    rows.append(
                        _row_from_result(
                            config_name, seed, task, None, status_override="already_done"
                        )
                    )
                    continue

                try:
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
                        force=args.force,
                        target_file=task.target_file,
                        method_line_range=task.method_range if use_module else None,
                    )
                    result = pipeline.run()
                    rows.append(_row_from_result(config_name, seed, task, result))
                except Exception as exc:  # noqa: BLE001 - 单任务失败不中断整批
                    logger.exception("任务异常 %s / %s / %s", config_name, seed, task.sample.sample_id)
                    rows.append(
                        _row_from_result(
                            config_name, seed, task, None, status_override="failed"
                        ) | {"fail_reason": f"{type(exc).__name__}: {exc}"}
                    )

    _print_summary(rows)
    csv_path = _write_summary_csv(rows, args.output_csv)
    print(f"\n汇总 CSV 已写入: {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
