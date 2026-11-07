#!/usr/bin/env python3
"""
B5 / B6 基线运行入口（步骤24 交付物）
=====================================
用法:
    python scripts/run_baseline.py --config B5 --target-file path/to/module.py --method func_name
    python scripts/run_baseline.py --config B6 --target-file path/to/module.py --method Class.method

- B5：仅执行反馈闭环（core/execution_loop.py）
- B6：仅变异反馈闭环（core/mutation_loop.py）

结果通过 core/recorder 落盘到 outputs/runs/{run_id}/，
并在 .done 中标记完成，重复执行时自动跳过（断点续跑）。
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

# 允许从项目根目录直接运行
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.config import get_settings
from config.profiles import get_profile
from core.mutation_loop import MutationLoop
from core.execution_loop import ExecutionLoop
from core.recorder import Recorder
from models.record import RunRecord, SampleRecord
from modules.complexity_calculator import ComplexityCalculator
from modules.llm_client import get_llm_client
from modules.mutation_tester import MutationTester
from modules.mutator import Mutator
from modules.prompt_builder import PromptBuilder
from utils.helpers import extract_code_block, safe_filename, timestamp
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 源码定位
# ============================================================
def extract_method_source(
    target_file: Path, method: str
) -> tuple[str, SampleRecord]:
    """
    从目标文件提取被测方法源码并构造 SampleRecord。

    参数:
        target_file: 被测 Python 文件
        method: 方法名，支持 "Class.method" 或 "method"

    返回:
        (方法源码, SampleRecord)
    """
    source = target_file.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source)
    parts = method.split(".", 1)
    wanted_class = parts[0] if len(parts) == 2 else None
    wanted_method = parts[-1]

    found = None
    class_name = None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != wanted_method:
            continue
        # 若指定了类名，必须匹配所在类
        if wanted_class:
            parent_classes = [
                c.name for c in ast.walk(tree)
                if isinstance(c, ast.ClassDef) and node in c.body
            ]
            if wanted_class not in parent_classes:
                continue
            class_name = wanted_class
        else:
            for c in ast.walk(tree):
                if isinstance(c, ast.ClassDef) and node in c.body:
                    class_name = c.name
                    break
        found = node
        break

    if found is None:
        raise ValueError(f"未在 {target_file} 中找到方法: {method}")

    start = min(
        [found.lineno] + [d.lineno for d in getattr(found, "decorator_list", [])]
    )
    end = getattr(found, "end_lineno", found.lineno)
    method_source = "\n".join(lines[start - 1:end])

    try:
        complexity = ComplexityCalculator(method_source).calculate()
        cc = complexity.cyclomatic_complexity
        level = complexity.complexity_level
        ftype = complexity.function_type
    except Exception:
        cc, level, ftype = 1, "简单", "其他"

    sample_id = safe_filename(f"{target_file.stem}::{class_name}.{found.name}" if class_name else f"{target_file.stem}::{found.name}")
    sample = SampleRecord(
        sample_id=sample_id,
        project=target_file.parent.name,
        commit="local",
        file=str(target_file.resolve()),
        class_name=class_name,
        method_name=found.name,
        loc=end - start + 1,
        cyclomatic_complexity=cc,
        complexity_level=level,
        function_type=ftype,
    )
    return method_source, sample


# ============================================================
# 2. 初始测试代码
# ============================================================
def load_or_generate_test_code(target_code: str, test_file: Path | None) -> str:
    """读取已有测试文件，或调用 LLM 生成初始测试代码"""
    if test_file is not None:
        return test_file.read_text(encoding="utf-8")

    prompt = PromptBuilder().build_base_prompt(target_code)
    response = get_llm_client().generate_text(prompt)
    code = extract_code_block(response.text)
    if not code.strip():
        raise RuntimeError("LLM 未返回可用测试代码")
    return code


# ============================================================
# 3. 主流程
# ============================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="B5/B6 基线运行入口")
    parser.add_argument("--config", choices=["B5", "B6"], required=True, help="实验配置")
    parser.add_argument("--target-file", required=True, help="被测 Python 文件")
    parser.add_argument("--method", required=True, help="被测方法名（支持 Class.method）")
    parser.add_argument("--seed", type=int, default=None, help="随机种子，默认取配置首个种子")
    parser.add_argument("--test-file", default=None, help="初始测试代码文件（不传则由 LLM 生成）")
    parser.add_argument("--run-id", default=None, help="自定义 run_id（默认 日期_配置名_种子）")
    parser.add_argument("--force", action="store_true", help="已完成时强制重跑")
    args = parser.parse_args()

    settings = get_settings()
    target_file = Path(args.target_file)
    if not target_file.exists():
        print(f"目标文件不存在: {target_file}")
        return 2

    seed = args.seed if args.seed is not None else settings.iteration.random_seeds[0]
    target_code, sample = extract_method_source(target_file, args.method)

    recorder = Recorder()
    run_id = args.run_id or recorder.build_run_id(
        args.config,
        seed,
        model_name=(
            settings.model.model_name
            if get_profile(args.config).source == "llm"
            else None
        ),
    )
    recorder.ensure_run(run_id)

    # 断点续跑判断
    if recorder.is_done(run_id, sample.sample_id, args.config) and not args.force:
        print(f"已完成，跳过（run_id={run_id}, sample={sample.sample_id}）。使用 --force 强制重跑。")
        return 0

    print(f"配置={args.config} run_id={run_id} sample={sample.sample_id}")
    print(f"复杂度={sample.cyclomatic_complexity}({sample.complexity_level}) LOC={sample.loc}")

    initial_test_code = load_or_generate_test_code(
        target_code, Path(args.test_file) if args.test_file else None
    )

    started_at = timestamp("%Y-%m-%dT%H:%M:%S")
    if args.config == "B5":
        loop = ExecutionLoop(
            target_code=target_code,
            sample=sample,
            config_name="B5",
            seed=seed,
            recorder=recorder,
            run_id=run_id,
        )
        result = loop.run(initial_test_code)

        # B5 只跑执行反馈，最终按需额外评估一次变异得分（仅用于报告）
        # 测试未全部通过时 MS 无意义（失败断言会杀死所有变异体），直接记 0
        try:
            from core.test_runner import TestRunner
            check = TestRunner().run_target_code(result["best_test_code"], target_code)
            if check.get("passed", False):
                summary = MutationTester().run(
                    target_code, result["best_test_code"],
                    Mutator().generate_mutants(target_code), seed=seed,
                )
                result["final_metrics"]["mutation_score"] = round(summary.mutation_score / 100.0, 4)
                result["final_metrics"]["mutation_score_percent"] = summary.mutation_score
            else:
                result["final_metrics"]["mutation_score_percent"] = 0.0
        except Exception as e:
            logger.warning("B5 变异得分评估失败: %s", e)
            result["final_metrics"]["mutation_score_percent"] = 0.0
    else:
        loop = MutationLoop(
            target_code=target_code,
            sample=sample,
            config_name="B6",
            seed=seed,
            recorder=recorder,
            run_id=run_id,
        )
        result = loop.run(initial_test_code)

    # 落盘 RunRecord + 完成标记
    rounds = recorder.load_round_records(run_id)
    run_record = RunRecord(
        run_id=run_id,
        sample=sample,
        config_name=args.config,
        rounds=rounds,
        final_metrics=result["final_metrics"],
        started_at=started_at,
        finished_at=timestamp("%Y-%m-%dT%H:%M:%S"),
        status=result["status"],
        model_name=(
            settings.model.model_name
            if get_profile(args.config).source == "llm"
            else ""
        ),
    )
    recorder.save_run_record(run_record)
    recorder.mark_done(run_id, sample.sample_id, args.config)

    # 打印指标
    fm = result["final_metrics"]
    print("\n===== 最终指标 =====")
    print(f"配置:         {args.config}")
    print(f"运行:         {run_id}")
    print(f"状态:         {result['status']}（{result['stopped_reason']}）")
    print(f"轮次:         {result['rounds']}")
    print(f"语句覆盖率:   {fm.get('statement_coverage', 0.0):.1%}")
    print(f"分支覆盖率:   {fm.get('branch_coverage', 0.0):.1%}")
    print(f"可执行率:     {fm.get('executable_rate', 0.0):.1%}")
    print(f"变异得分:     {fm.get('mutation_score_percent', 0.0):.1f}%")
    print(f"Token 消耗:   {result['token_usage']['total_tokens']}")
    print(f"Prompt 版本:  {result['prompt_version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
