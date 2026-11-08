"""
统一指标计算入口（步骤 33～42，阶段三）
=====================================
B1～B8 八组配置共用同一套指标函数，固定口径为：
- SC：语句覆盖率（0～1，CoverageAnalyzer）
- BC：分支覆盖率（0～1，CoverageAnalyzer）
- ER：可执行率 = 1 − 报错数 / 总用例数（0～1）
- MS：变异得分 = killed / 已执行变异体数（0～1）
- HR：幻觉率（0～1，由主流程用同一 HallucinationFilter 测量）
- TC：token 消耗（由 LLM 客户端按样本累计）

MS 的有效判定集口径与步骤 19/21 保持一致：
只有执行无报错且存在通过用例时，才在"剔除失败用例后的有效断言集"上运行变异测试；
否则 MS 记为 0，避免用失败用例把变异体全部误判为杀死。
"""

from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Collection, Optional

from config.config import get_settings
from core.test_runner import TestRunner
from models.result import CoverageAnalysisResult, MutationInfo, MutationTestSummary
from modules.executor import CoverageAnalyzer
from modules.mutation_tester import MutationTester
from modules.mutator import Mutator
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 评估结果容器
# ============================================================
@dataclass
class EvalOutcome:
    """一次完整评估的原始结果 + 统一口径指标"""

    result: dict[str, Any]
    metrics: dict[str, Any]
    coverage: Optional[CoverageAnalysisResult] = None
    mutation_summary: Optional[MutationTestSummary] = None
    alive_mutants: list[MutationInfo] = field(default_factory=list)
    killed_mutants: list[str] = field(default_factory=list)
    effective_test_code: str = ""
    valid_oracle: bool = False


# ============================================================
# 2. 有效行口径（与 CoverageAnalyzer 完全一致）
# ============================================================
def valid_line_numbers(
    target_code: str,
    line_range: tuple[int, int] | None = None,
) -> set[int]:
    """
    返回被测代码的有效行号集合（剔除空行、注释行与纯三引号行）。

    与 CoverageAnalyzer._run_coverage_analysis 内部口径保持一致，
    保证 SC / 覆盖行集 / 联合筛选分母在八组配置中同口径。

    line_range 不为空时只返回该区间内的行号（含端点），
    用于 Pynguin 这类「整模块输入、单方法评估」的基线口径对齐。
    """
    all_lines: set[int] = set()
    for index, line in enumerate(target_code.strip().split("\n"), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # 模块级 import 为方法可执行而补入，不属于被测逻辑行，避免稀释 SC 分母
        if stripped.startswith(("import ", "from ")):
            continue
        if stripped in ('"""', "'''"):
            continue
        all_lines.add(index)
    if line_range is not None:
        lo, hi = line_range
        all_lines = {n for n in all_lines if lo <= n <= hi}
    return all_lines


# ============================================================
# 3. 有效断言集：剔除失败用例
# ============================================================
def _failed_test_names(result: dict[str, Any]) -> set[str]:
    """从 TestRunner 结果中提取失败用例名（去掉文件前缀与参数化后缀）"""
    names: set[str] = set()
    for failure in result.get("failures") or []:
        raw = str(failure.get("test_name", "") or "")
        name = raw.split("::")[-1]
        name = name.split("[", 1)[0]
        if name:
            names.add(name)
    return names


def filter_failed_tests(test_code: str, result: dict[str, Any]) -> str:
    """
    按行号区间剔除失败测试函数，保留 import / 辅助函数与通过用例。

    口径与步骤 19 的"有效断言集"一致：仅用真正通过的用例计算 MS，
    避免失败用例把所有变异体都误判为已杀死。
    """
    failed = _failed_test_names(result)
    if not failed:
        return test_code
    try:
        tree = ast.parse(test_code)
    except SyntaxError:
        return test_code

    lines = test_code.splitlines(keepends=True)
    excluded: set[int] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_") or node.name not in failed:
            continue
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        end = getattr(node, "end_lineno", start) or start
        excluded.update(range(start - 1, end))

    if not excluded:
        return test_code
    kept = "".join(line for idx, line in enumerate(lines) if idx not in excluded)
    return kept.strip()


# ============================================================
# 4. 指标计算器
# ============================================================
class MetricEvaluator:
    """
    统一指标计算器（八组配置共用）。

    MetricEvaluator 不负责 HR 与 TC：
    - HR 由主流程用同一个 HallucinationFilter 测量（B3/B4 按论文口径记 0）；
    - TC 由 LLM 客户端按样本累计，主流程写入。
    """

    def __init__(self, cache: Optional[dict[str, EvalOutcome]] = None) -> None:
        """
        参数:
            cache: 可选共享评估缓存（同一进程内多组配置复用时传入同一个 dict）。
                仅缓存"测试执行 + 覆盖率 + 变异测试"的完整结果，
                token_cost / hallucination_rate 在命中时按当前轮次重新写入，
                不影响八组配置的指标口径。默认 None 即关闭缓存。
        """
        self.settings = get_settings()
        self.runner = TestRunner()
        try:
            self.coverage = CoverageAnalyzer()
        except ImportError as exc:
            logger.warning("CoverageAnalyzer 不可用，SC/BC 记 0: %s", exc)
            self.coverage = None
        self.mutation = MutationTester()
        self.cache = cache

    def evaluate(
        self,
        target_code: str,
        test_code: str,
        mutants: Optional[list[MutationInfo]] = None,
        seed: Optional[int] = None,
        compute_mutation: bool = True,
        token_cost: int = 0,
        hallucination_rate: float = 0.0,
        covered_lines_override: Optional[Collection[int]] = None,
        line_range: Optional[tuple[int, int]] = None,
    ) -> EvalOutcome:
        """
        执行测试并计算统一指标。

        参数:
            target_code: 被测方法源码
            test_code: 测试代码
            mutants: 预生成的变异体列表（内部深拷贝，避免跨轮次污染）
            seed: 变异抽样种子
            compute_mutation: 是否运行变异测试（B3/B4 也需计算 MS）
            token_cost: 本轮 token 消耗
            hallucination_rate: 主流程测量的 HR
            covered_lines_override: 候选测试的已覆盖行集（联合筛选候选评估用）
            line_range: 只统计该行区间的覆盖与分支（整模块输入时对齐单方法口径）
        """
        # ---- 可选缓存：相同 target/test/种子/变异体池只评估一次 ----
        cache_key: Optional[str] = None
        if compute_mutation and self.cache is not None:
            cache_key = self._cache_key(
                target_code, test_code, mutants, seed, covered_lines_override, line_range
            )
            cached = self.cache.get(cache_key)
            if cached is not None:
                hit = EvalOutcome(
                    result=cached.result,
                    metrics=dict(cached.metrics),
                    coverage=cached.coverage,
                    mutation_summary=cached.mutation_summary,
                    alive_mutants=list(cached.alive_mutants),
                    killed_mutants=list(cached.killed_mutants),
                    effective_test_code=cached.effective_test_code,
                    valid_oracle=cached.valid_oracle,
                )
                hit.metrics["token_cost"] = int(token_cost)
                hit.metrics["hallucination_rate"] = float(hallucination_rate)
                return hit

        result = self.runner.run_target_code(test_code, target_code)
        total = int(result.get("total", 0) or 0)
        passed_count = int(result.get("passed_count", 0) or 0)
        failed_count = int(result.get("failed_count", 0) or 0)
        errors_count = int(result.get("errors_count", 0) or 0)

        effective_code = test_code
        valid_oracle = False
        if errors_count == 0 and passed_count > 0:
            valid_oracle = True
            if failed_count > 0:
                effective_code = filter_failed_tests(test_code, result)

        # ---- 覆盖率：优先用有效断言集；无有效断言时仍测量原测试代码 ----
        coverage_result: Optional[CoverageAnalysisResult] = None
        analysis_code = effective_code if valid_oracle else test_code
        if analysis_code.strip() and self.coverage is not None:
            try:
                coverage_result = self.coverage.analyze(target_code, analysis_code, line_range=line_range)
            except Exception as exc:  # noqa: BLE001 - 覆盖率失败不应中断整批实验
                logger.warning("覆盖率分析失败: %s", exc)

        all_valid = valid_line_numbers(target_code, line_range)
        uncovered: set[int] = set()
        if coverage_result is not None:
            uncovered = {int(line) for line in coverage_result.uncovered_lines}
        covered_lines = set(all_valid) - uncovered
        if covered_lines_override is not None:
            covered_lines = {int(line) for line in covered_lines_override}

        # ---- 变异测试：仅在有效判定集上运行 ----
        summary: Optional[MutationTestSummary] = None
        alive_mutants: list[MutationInfo] = []
        killed_ids: list[str] = []
        if compute_mutation and valid_oracle and effective_code.strip():
            pool = [m.model_copy(deep=True) for m in (mutants or [])]
            summary = self.mutation.run(
                target_code, effective_code, pool, seed=seed
            )
            alive_mutants = [
                m for m in summary.results
                if m.kill_status == "alive" and not m.is_equivalent
            ]
            killed_ids = [m.mutant_id for m in summary.results if m.kill_status == "killed"]

        mutation_score = float(summary.mutation_score) / 100.0 if summary else 0.0
        executable_rate = (total - errors_count) / total if total > 0 else 0.0

        metrics: dict[str, Any] = {
            "statement_coverage": float(coverage_result.line_coverage_rate) if coverage_result else 0.0,
            "branch_coverage": float(coverage_result.branch_coverage_rate) if coverage_result else 0.0,
            "executable_rate": float(executable_rate),
            "mutation_score": float(mutation_score),
            "hallucination_rate": float(hallucination_rate),
            "token_cost": int(token_cost),
            "total": total,
            "passed_count": passed_count,
            "failed_count": failed_count,
            "errors_count": errors_count,
            "xfailed_count": int(result.get("xfailed_count", 0) or 0),
            "passed": bool(result.get("passed", False)),
            "valid_oracle": valid_oracle,
            "killed_count": int(summary.killed_count) if summary else 0,
            "survived_count": int(summary.survived_count) if summary else 0,
            "error_mutants_count": int(summary.error_count) if summary else 0,
            "total_mutants": int(summary.total_mutants) if summary else len(mutants or []),
            "full_mutant_count": int(summary.full_mutant_count) if summary else len(mutants or []),
            "covered_lines": sorted(covered_lines),
            "uncovered_lines": sorted(uncovered),
            "total_coverable_lines": len(all_valid),
            "mutation_sampling_enabled": bool(summary.sampling_enabled) if summary else False,
        }

        outcome = EvalOutcome(
            result=result,
            metrics=metrics,
            coverage=coverage_result,
            mutation_summary=summary,
            alive_mutants=alive_mutants,
            killed_mutants=killed_ids,
            effective_test_code=effective_code,
            valid_oracle=valid_oracle,
        )
        if cache_key is not None and self.cache is not None:
            self.cache[cache_key] = outcome
        return outcome

    # --------------------------------------------------------
    # 缓存键：归一化代码 + 变异体签名，保证跨配置同口径复用
    # --------------------------------------------------------
    @staticmethod
    def _normalize_code(code: str) -> str:
        """折叠空白后再做键，避免仅格式差异导致重复评估"""
        return re.sub(r"\s+", " ", code or "").strip()

    def _cache_key(
        self,
        target_code: str,
        test_code: str,
        mutants: Optional[list[MutationInfo]],
        seed: Optional[int],
        covered_lines_override: Optional[Collection[int]],
        line_range: Optional[tuple[int, int]] = None,
    ) -> str:
        signature = ",".join(sorted(str(m.mutant_id) for m in (mutants or [])))
        override = ",".join(
            str(line) for line in sorted(set(covered_lines_override or []))
        )
        payload = "|".join(
            [
                self._normalize_code(target_code),
                self._normalize_code(test_code),
                str(seed),
                signature,
                override,
                f"{line_range}",
            ]
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    # --------------------------------------------------------
    # 便捷方法：为联合筛选候选测试计算覆盖行集与杀死的变异体集
    # --------------------------------------------------------
    def evaluate_candidate(
        self,
        target_code: str,
        candidate_code: str,
        mutants: Optional[list[MutationInfo]] = None,
        seed: Optional[int] = None,
        line_range: Optional[tuple[int, int]] = None,
    ) -> tuple[set[int], set[str]]:
        """返回候选测试的 (覆盖行集, 杀死变异体集)"""
        outcome = self.evaluate(
            target_code,
            candidate_code,
            mutants=mutants,
            seed=seed,
            compute_mutation=True,
            line_range=line_range,
        )
        return set(outcome.metrics["covered_lines"]), set(outcome.killed_mutants)


# ============================================================
# 5. 变异体生成便捷函数
# ============================================================
def generate_mutants(target_code: str) -> list[MutationInfo]:
    """生成被测方法的变异体；失败时返回空列表（不中断实验）"""
    try:
        return Mutator().generate_mutants(target_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("变异体生成失败，MS 记 0: %s", exc)
        return []


__all__ = [
    "EvalOutcome",
    "MetricEvaluator",
    "generate_mutants",
    "valid_line_numbers",
    "filter_failed_tests",
]
