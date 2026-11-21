"""
双通道启发式路由（步骤 34，论文 2.3 节 R1～R4）
=====================================
输入一轮执行结果与变异体存活情况，输出路由决策：
- R1 硬错误优先：存在 SyntaxError / ImportError / AttributeError / NonExistentAPI
  → 执行反馈通道；
- R2 变异优先：测试全部通过且存在存活变异体 → 变异反馈通道；
- R3 冲突消解：执行信号与变异信号同时出现时进行裁决：
    1) 硬错误与 AssertionError 失败并存（且存在存活变异体）→ 默认硬错误优先；
    2) 失败全部为 AssertionError 且存活变异体位于已覆盖行 → 优先变异反馈；
    3) 失败全部为 AssertionError 但存活变异体不在已覆盖行 → 执行反馈优先；
- R4 终止/兜底（2026-11-18 修订）：
    1) 测试全部通过且无存活变异体 → 真收敛，终止精化（resolution=terminate）；
    2) 纯断言失败且无存活变异体 → 执行反馈修复测试（resolution=assertion_repair）；
    3) 其他失败明细（如 TypeError）→ 执行反馈修复（resolution=fallback_execution）；
    4) 测试未通过但无失败明细、无错误 → 无可执行信号，终止（resolution=no_signal）。

本模块是纯函数式逻辑，不调用 LLM、不读写文件、不依赖全局状态，
可直接用于单元测试与论文路由分布统计。
"""

from __future__ import annotations

import re
from typing import Any, Collection, Mapping, Optional, Sequence

from pydantic import BaseModel, Field

from models.result import MutationInfo
from modules.error_parser import SevenClassCode, normalize_error_code


# ============================================================
# 1. 路由规则常量
# ============================================================
# R1 的硬错误集合（论文 2.3 节明确列举的四类致命错误）
HARD_ERROR_CODES: frozenset[str] = frozenset({
    SevenClassCode.SYNTAX_ERROR.value,
    SevenClassCode.IMPORT_ERROR.value,
    SevenClassCode.ATTRIBUTE_ERROR.value,
    SevenClassCode.NON_EXISTENT_API.value,
})

ASSERTION_CODE: str = SevenClassCode.ASSERTION_ERROR.value

_ROUTE_EXECUTION = "execution"
_ROUTE_MUTATION = "mutation"
_ROUTE_NONE = "none"

_LINE_PATTERN = re.compile(r"第\s*(\d+)\s*行|line\s*(\d+)", re.IGNORECASE)


# ============================================================
# 2. 路由决策模型
# ============================================================
class RoutingDecision(BaseModel):
    """一次路由的完整决策（可直接写入日志 / RoundRecord / 论文统计表）"""

    route: str = Field(description="路由结果：execution / mutation / none")
    rule: str = Field(description="命中的规则编号：R1 / R2 / R3 / R4")
    resolution: str = Field(
        default="single_signal",
        description="R3 冲突消解方向：hard_error_first / mutation_preferred / execution_first / single_signal / terminate",
    )
    rationale: str = Field(default="", description="判定依据（写入记录供论文统计）")
    error_codes: list[str] = Field(default_factory=list, description="本轮全部失败的归一化错误码")
    hard_error_codes: list[str] = Field(default_factory=list, description="命中的硬错误码")
    assertion_only: bool = Field(default=False, description="失败是否全部为 AssertionError")
    tests_passed: bool = Field(default=False, description="测试是否全部通过")
    alive_mutants: int = Field(default=0, ge=0, description="可用存活变异体数")
    alive_on_covered_lines: bool = Field(
        default=False, description="是否存在位于已覆盖行的存活变异体"
    )


# ============================================================
# 3. 路由实现
# ============================================================
class Router:
    """R1～R4 双通道启发式路由器（无状态、纯函数）"""

    @staticmethod
    def route(
        test_result: Mapping[str, Any],
        alive_mutants: Sequence[MutationInfo | Mapping[str, Any]] = (),
        covered_lines: Optional[Collection[int]] = None,
    ) -> RoutingDecision:
        """
        执行一轮路由判定。

        参数:
            test_result: TestRunner.run_target_code() 返回的结果字典
                （使用 passed / failures 字段）
            alive_mutants: 本轮存活变异体（MutationInfo 或 dict 列表）
            covered_lines: 本轮有效测试覆盖的行号集合；None 时视为空集

        返回:
            RoutingDecision：route / rule / resolution / rationale / 统计字段
        """
        failures = list(test_result.get("failures") or [])
        passed = bool(test_result.get("passed", False))
        errors_count = int(test_result.get("errors_count", 0) or 0)

        error_codes: list[str] = []
        for failure in failures:
            error_type = str(failure.get("error_type", "") or "")
            error_message = str(failure.get("error_message", "") or "")
            code = normalize_error_code(f"{error_type} {error_message}".strip())
            error_codes.append(code.value)

        unique_codes = list(dict.fromkeys(error_codes))
        hard_codes = [code for code in unique_codes if code in HARD_ERROR_CODES]
        assertion_only = bool(failures) and all(code == ASSERTION_CODE for code in error_codes)
        assertion_present = any(code == ASSERTION_CODE for code in error_codes)
        alive_count = len(alive_mutants)
        cover_set = {int(line) for line in (covered_lines or set())}
        alive_on_covered = Router._any_alive_on_covered(alive_mutants, cover_set)

        common = dict(
            error_codes=unique_codes,
            hard_error_codes=hard_codes,
            assertion_only=assertion_only,
            tests_passed=passed,
            alive_mutants=alive_count,
            alive_on_covered_lines=alive_on_covered,
        )

        # ---- R1：pytest 收集阶段错误（无失败明细）按硬错误处理 ----
        # 测试代码语法错误 / 导入错误会让 pytest 在收集阶段直接报 error，
        # 此时 failures 为空、errors_count>0；按步骤 34「R1 硬错误优先」
        # 进入执行反馈通道，由模型修复测试代码本身。
        if errors_count > 0 and not failures:
            return RoutingDecision(
                route=_ROUTE_EXECUTION,
                rule="R1",
                resolution="single_signal",
                rationale=(
                    f"pytest 收集阶段出现 {errors_count} 个错误且无失败明细，"
                    "判定为测试代码硬错误（语法/导入等），按 R1 优先执行反馈"
                ),
                error_codes=["collection_error"],
                hard_error_codes=["collection_error"],
                assertion_only=False,
                tests_passed=False,
                alive_mutants=alive_count,
                alive_on_covered_lines=alive_on_covered,
            )

        # ---- R1 / R3：存在硬错误 ----
        if hard_codes:
            # 硬错误 + 断言失败 + 存活变异体：执行与变异两类信号并存 → R3 裁决
            if alive_count > 0 and assertion_present:
                return RoutingDecision(
                    route=_ROUTE_EXECUTION,
                    rule="R3",
                    resolution="hard_error_first",
                    rationale=(
                        f"硬错误 {hard_codes} 与 AssertionError 失败并存，"
                        f"且存在 {alive_count} 个存活变异体；按 R3 默认硬错误优先执行反馈"
                    ),
                    **common,
                )
            return RoutingDecision(
                route=_ROUTE_EXECUTION,
                rule="R1",
                resolution="single_signal",
                rationale=f"检测到硬错误 {hard_codes}，按 R1 优先执行反馈",
                **common,
            )

        # ---- R2：测试全部通过 + 存活变异体 ----
        if passed:
            if alive_count > 0:
                return RoutingDecision(
                    route=_ROUTE_MUTATION,
                    rule="R2",
                    resolution="single_signal",
                    rationale=(
                        f"测试全部通过且存在 {alive_count} 个存活变异体，按 R2 进入变异反馈"
                    ),
                    **common,
                )
            return RoutingDecision(
                route=_ROUTE_NONE,
                rule="R4",
                resolution="terminate",
                rationale="测试全部通过且无存活变异体，按 R4 终止精化",
                **common,
            )

        # ---- R3：失败全部为 AssertionError + 存活变异体 ----
        if assertion_only:
            if alive_count > 0:
                if alive_on_covered:
                    return RoutingDecision(
                        route=_ROUTE_MUTATION,
                        rule="R3",
                        resolution="mutation_preferred",
                        rationale=(
                            "失败全部为 AssertionError 且存活变异体位于已覆盖行，"
                            "按 R3 冲突消解优先变异反馈"
                        ),
                        **common,
                    )
                return RoutingDecision(
                    route=_ROUTE_EXECUTION,
                    rule="R3",
                    resolution="execution_first",
                    rationale=(
                        "失败全部为 AssertionError，但存活变异体不在已覆盖行，"
                        "按 R3 默认执行反馈优先"
                    ),
                    **common,
                )
            return RoutingDecision(
                route=_ROUTE_EXECUTION,
                rule="R4",
                resolution="assertion_repair",
                rationale=(
                    "失败全部为 AssertionError 且无存活变异体（变异判定不可用），"
                    "按 R4 兜底走执行反馈修复测试"
                ),
                **common,
            )

        # ---- R4 兜底：非硬错误、非纯断言的失败（如 TypeError）----
        # 2026-11-18 修订：旧版直接 terminate，实测 71 个 R4 轮次里 63 个 failed——
        # 这些失败（典型 TypeError）执行反馈完全可以修复（B5 在同样本上 SC 0.03→0.76），
        # 终止等于把可修的样本白白放弃。改为路由执行反馈；只有完全无信号时才终止。
        if failures:
            return RoutingDecision(
                route=_ROUTE_EXECUTION,
                rule="R4",
                resolution="fallback_execution",
                rationale=(
                    f"错误码 {unique_codes} 不含硬错误且非纯断言失败，"
                    "存在可修复的失败明细，按 R4 兜底走执行反馈"
                ),
                **common,
            )

        # ---- R4 终止：测试未通过但无任何失败明细/错误（无可执行信号）----
        return RoutingDecision(
            route=_ROUTE_NONE,
            rule="R4",
            resolution="no_signal",
            rationale=(
                f"测试未通过但无失败明细与错误（错误码 {unique_codes} 为空），"
                "无可执行信号，按 R4 终止精化"
            ),
            **common,
        )

    # --------------------------------------------------------
    # 辅助：存活变异体是否位于已覆盖行
    # --------------------------------------------------------
    @staticmethod
    def _any_alive_on_covered(
        alive_mutants: Sequence[MutationInfo | Mapping[str, Any]],
        covered_lines: set[int],
    ) -> bool:
        """判断是否存在位于已覆盖行的存活变异体（location 形如 '第12行 ...'）"""
        if not covered_lines:
            return False
        for mutant in alive_mutants:
            line = Router.mutant_line(mutant)
            if line is not None and line in covered_lines:
                return True
        return False

    @staticmethod
    def mutant_line(mutant: MutationInfo | Mapping[str, Any]) -> Optional[int]:
        """从变异体的 location 描述中解析行号；无法解析时返回 None"""
        location = (
            mutant.get("location", "") if isinstance(mutant, Mapping) else getattr(mutant, "location", "")
        )
        match = _LINE_PATTERN.search(str(location))
        if not match:
            return None
        value = match.group(1) or match.group(2)
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


__all__ = [
    "HARD_ERROR_CODES",
    "ASSERTION_CODE",
    "RoutingDecision",
    "Router",
]
