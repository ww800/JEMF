"""
联合筛选模块（模块 6：步骤 30～32）
=====================================
按论文 2.5 节口径实现"覆盖—变异—规模"联合筛选。

目标函数（严格对应论文公式）：
    max_x  α·|∪cov(ti)xi|/|L| + (1−α)·|∪kill(ti)xi|/|M| − β·Σci·xi/Σci
    s.t.   Σci·xi ≤ B，xi ∈ {0,1}

其中：
- cov(ti) 为测试 ti 覆盖的行集，kill(ti) 为杀死的变异体集，ci 为 Token 成本；
- L / M 分别为可覆盖行总数与变异体总数；
- α 为覆盖率权重（默认 0.4），β 为成本惩罚系数（默认 0.1），B 为 Token 预算。

求解方式（步骤31）：
- 逐步边际收益贪心：每轮挑选 g_i / c̃_i 最大的候选加入集合；
- g_i 为选入后目标函数的增量（覆盖/杀伤均按并集增量计算，不重复计算重叠收益）；
- c̃_i = c_i / Σc 为归一化成本；
- 终止条件：预算耗尽 / 用例数达上限 / 全部候选已选 / 无正收益。

不采用"算总分排序砍低分"的阈值法，避免破坏覆盖与杀伤的互补性。

对外接口：
    JointSelector(config).select(candidates, total_coverable_lines=None, total_mutants=None)
    compare(before, after) -> SelectionComparison        # 步骤32 效果对比导出
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional

from pydantic import BaseModel, Field

from config.config import SelectionConfig, Settings, get_settings


# ============================================================
# 数据结构（步骤30：候选池）
# ============================================================
class CandidateTest(BaseModel):
    """候选测试：覆盖行集 / 杀死变异体集 / Token 成本"""

    test_id: str = Field(description="候选测试唯一标识")
    test_code: str = Field(default="", description="候选测试源码（可选，便于回溯）")
    covered_lines: set[int] = Field(default_factory=set, description="覆盖行集 cov(ti)")
    killed_mutants: set[str] = Field(default_factory=set, description="杀死变异体集 kill(ti)")
    token_cost: int = Field(default=0, ge=0, description="Token 成本 ci")


class GreedyStep(BaseModel):
    """贪心选择单步记录（供论文绘制收敛曲线）"""

    step: int = Field(description="选择步序，从 1 开始")
    test_id: str = Field(description="本步选中的候选测试")
    marginal_gain: float = Field(description="边际收益 g_i（目标函数增量）")
    normalized_cost: float = Field(description="归一化成本 c̃_i = c_i / Σc")
    efficiency: float = Field(description="边际收益效率 g_i / c̃_i")
    objective_value: float = Field(description="选入后目标函数累计值")
    coverage_rate: float = Field(description="选入后的覆盖率（|∪cov|/|L|）")
    kill_rate: float = Field(description="选入后的杀伤率（|∪kill|/|M|）")
    cumulative_cost: int = Field(description="累计 Token 成本")
    remaining_budget: int = Field(description="剩余预算")


class SelectionResult(BaseModel):
    """联合筛选结果"""

    selected_ids: list[str] = Field(default_factory=list, description="最终选中的候选测试 ID")
    selected_tests: list[CandidateTest] = Field(default_factory=list, description="最终选中的候选测试")
    steps: list[GreedyStep] = Field(default_factory=list, description="逐步选择依据")
    objective_value: float = Field(default=0.0, description="目标函数最终值")
    coverage_rate: float = Field(default=0.0, description="最终覆盖率（0～1）")
    kill_rate: float = Field(default=0.0, description="最终杀伤率（0～1）")
    total_cost: int = Field(default=0, description="最终测试集 Token 成本")
    total_tests: int = Field(default=0, description="最终用例数")
    candidate_count: int = Field(default=0, description="候选池规模")
    total_coverable_lines: int = Field(default=0, description="|L| 可覆盖行总数")
    total_mutants: int = Field(default=0, description="|M| 变异体总数")
    alpha: float = Field(default=0.4, description="本次使用的覆盖率权重 α")
    beta: float = Field(default=0.1, description="本次使用的成本惩罚系数 β")
    budget_tokens: int = Field(default=0, description="本次使用的 Token 预算 B")
    max_tests: int = Field(default=0, description="本次使用的用例数上限")
    termination: str = Field(default="", description="终止原因")

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 友好字典（供论文 4.5 节消融表直接引用）"""
        return self.model_dump()


class SelectionComparison(BaseModel):
    """筛选前后效果对比（步骤32）"""

    before_tests: int = Field(default=0, description="筛选前用例数")
    after_tests: int = Field(default=0, description="筛选后用例数")
    test_count_delta: int = Field(default=0, description="用例数变化（after − before）")
    test_count_change_rate: Optional[float] = Field(
        default=None, description="用例数相对变化率（after/before − 1）"
    )
    before_mutation_score: float = Field(default=0.0, description="筛选前 MS（0～1）")
    after_mutation_score: float = Field(default=0.0, description="筛选后 MS（0～1）")
    mutation_score_delta: float = Field(default=0.0, description="MS 变化（after − before）")
    before_coverage: float = Field(default=0.0, description="筛选前覆盖率（0～1）")
    after_coverage: float = Field(default=0.0, description="筛选后覆盖率（0～1）")
    coverage_delta: float = Field(default=0.0, description="覆盖率变化（after − before）")
    before_token_cost: int = Field(default=0, description="筛选前 Token 成本")
    after_token_cost: int = Field(default=0, description="筛选后 Token 成本")
    token_cost_delta: int = Field(default=0, description="Token 成本变化（after − before）")
    token_cost_change_rate: Optional[float] = Field(
        default=None, description="Token 成本相对变化率（after/before − 1）"
    )
    compression_rate: Optional[float] = Field(
        default=None, description="用例压缩率 = 1 − after_tests / before_tests（无数据时为 None）"
    )
    token_compression_rate: Optional[float] = Field(
        default=None, description="Token 压缩率 = 1 − after_token / before_token（无数据时为 None）"
    )

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 友好字典"""
        return self.model_dump()


# ============================================================
# 联合筛选器
# ============================================================
class JointSelector:
    """
    覆盖—变异—规模联合贪心筛选器。

    使用方式：
        selector = JointSelector(get_settings().selection)
        result = selector.select(candidates, total_coverable_lines=len(all_lines), total_mutants=M)

    参数:
        config: SelectionConfig 或 Settings（传入 Settings 时自动取 .selection）
        alpha / beta / budget_tokens / max_tests / kill_preserving: 显式覆盖配置（便于敏感性实验扫描与“有/无保杀伤”消融）

    说明：
        kill_preserving=True（默认）时 select() 分两阶段：阶段1 先以纯杀伤贪心覆盖候选池能杀死的
        全部变异体（不计覆盖、不计 β 惩罚），保证筛选不丢杀手；阶段2 再跑原贪心补覆盖。
        kill_preserving=False 时完全复现历史单阶段贪心行为。
    """

    def __init__(
        self,
        config: SelectionConfig | Settings | None = None,
        *,
        alpha: Optional[float] = None,
        beta: Optional[float] = None,
        budget_tokens: Optional[int] = None,
        max_tests: Optional[int] = None,
        kill_preserving: Optional[bool] = None,
    ) -> None:
        cfg: Any = config if config is not None else get_settings()
        if isinstance(cfg, Settings):
            cfg = cfg.selection
        if not isinstance(cfg, SelectionConfig):
            raise TypeError(f"config 必须是 SelectionConfig 或 Settings，实际为 {type(cfg)!r}")
        self.config: SelectionConfig = cfg
        self.enable_joint_selection: bool = cfg.enable_joint_selection
        self.alpha: float = float(cfg.alpha if alpha is None else alpha)
        self.beta: float = float(cfg.beta if beta is None else beta)
        self.budget_tokens: int = int(cfg.budget_tokens if budget_tokens is None else budget_tokens)
        self.max_tests: int = int(cfg.max_tests if max_tests is None else max_tests)
        self.kill_preserving: bool = bool(
            cfg.kill_preserving if kill_preserving is None else kill_preserving
        )

    # --------------------------------------------------------
    # 内部辅助：两阶段共用的单候选边际评估与步骤记录（保证指标口径一致）
    # --------------------------------------------------------
    def _eval_candidate(
        self,
        candidate: CandidateTest,
        current_cov: set[int],
        current_kill: set[str],
        L: int,
        M: int,
        normalized_costs: Mapping[str, float],
    ) -> dict[str, Any]:
        cost = max(0, int(candidate.token_cost))
        new_cov = len((current_cov | set(candidate.covered_lines)) - current_cov)
        new_kill = len((current_kill | set(candidate.killed_mutants)) - current_kill)
        cov_term = (new_cov / L) if L > 0 else 0.0
        kill_term = (new_kill / M) if M > 0 else 0.0
        normalized_cost = normalized_costs[candidate.test_id]
        gain = (
            self.alpha * cov_term
            + (1 - self.alpha) * kill_term
            - self.beta * normalized_cost
        )
        if normalized_cost > 0:
            efficiency = gain / normalized_cost
        else:
            efficiency = float("inf") if gain > 0 else float("-inf")
        return {
            "candidate": candidate,
            "cost": cost,
            "new_cov": new_cov,
            "new_kill": new_kill,
            "gain": gain,
            "normalized_cost": normalized_cost,
            "efficiency": efficiency,
        }

    def _record_step(
        self,
        result: SelectionResult,
        selected_len: int,
        meta: dict[str, Any],
        objective: float,
        current_cov: set[int],
        current_kill: set[str],
        used_cost: int,
        L: int,
        M: int,
    ) -> None:
        efficiency = meta["efficiency"]
        result.steps.append(GreedyStep(
            step=selected_len,
            test_id=meta["candidate"].test_id,
            marginal_gain=round(meta["gain"], 6),
            normalized_cost=round(meta["normalized_cost"], 6),
            efficiency=(
                round(efficiency, 6)
                if efficiency not in (float("inf"), float("-inf"))
                else (1e12 if efficiency == float("inf") else -1e12)
            ),
            objective_value=round(objective, 6),
            coverage_rate=round(len(current_cov) / L, 6) if L > 0 else 0.0,
            kill_rate=round(len(current_kill) / M, 6) if M > 0 else 0.0,
            cumulative_cost=used_cost,
            remaining_budget=self.budget_tokens - used_cost,
        ))

    # --------------------------------------------------------
    # 步骤31：贪心筛选
    # --------------------------------------------------------
    def select(
        self,
        candidates: Iterable[CandidateTest],
        total_coverable_lines: Optional[int] = None,
        total_mutants: Optional[int] = None,
    ) -> SelectionResult:
        """
        执行逐步边际收益贪心。

        参数:
            candidates: 候选测试池
            total_coverable_lines: |L|，不传时用候选覆盖行并集大小兜底
            total_mutants: |M|，不传时用候选杀死变异体并集大小兜底

        返回:
            SelectionResult（包含逐步选择依据与最终指标）
        """
        pool = list(candidates or [])
        pool_cover_union: set[int] = set()
        pool_kill_union: set[str] = set()
        for candidate in pool:
            pool_cover_union |= set(candidate.covered_lines)
            pool_kill_union |= set(candidate.killed_mutants)

        L = int(total_coverable_lines) if total_coverable_lines is not None else len(pool_cover_union)
        M = int(total_mutants) if total_mutants is not None else len(pool_kill_union)
        L = max(0, L)
        M = max(0, M)

        total_c = sum(max(0, int(c.token_cost)) for c in pool)
        normalized_costs = {
            c.test_id: (max(0, int(c.token_cost)) / total_c if total_c > 0 else 0.0)
            for c in pool
        }

        result = SelectionResult(
            candidate_count=len(pool),
            total_coverable_lines=L,
            total_mutants=M,
            alpha=self.alpha,
            beta=self.beta,
            budget_tokens=self.budget_tokens,
            max_tests=self.max_tests,
        )

        if not pool:
            result.termination = "empty_pool"
            return result
        if not self.enable_joint_selection:
            # 关闭筛选时整体放行（消融实验用）
            result.selected_tests = pool
            result.selected_ids = [c.test_id for c in pool]
            result.total_tests = len(pool)
            result.total_cost = total_c
            result.coverage_rate = (len(pool_cover_union) / L if L > 0 else 0.0)
            result.kill_rate = (len(pool_kill_union) / M if M > 0 else 0.0)
            result.objective_value = (
                self.alpha * result.coverage_rate
                + (1 - self.alpha) * result.kill_rate
                - (self.beta if total_c > 0 else 0.0)
            )
            result.termination = "selection_disabled"
            return result

        selected: list[CandidateTest] = []
        remaining = list(pool)
        current_cov: set[int] = set()
        current_kill: set[str] = set()
        used_cost = 0
        objective = 0.0

        # 保杀伤模式（默认开）：阶段1 先以纯杀伤贪心覆盖候选池能杀死的全部变异体，
        # 保证 kill_rate(选中) >= kill_rate(候选池)，筛选绝不丢杀手；
        # 阶段2 再跑原贪心（含成本惩罚 + gain<=0 停）补覆盖。
        # kill_preserving=False 时跳过阶段1，直接进阶段2 = 历史原行为（消融用）。
        target_kills = set(pool_kill_union)
        hard_stopped = False

        if self.kill_preserving and target_kills:
            # ---- 阶段1：必保杀伤（决策口径 = 新杀伤数 → 更低成本 → test_id；不计覆盖、不计 β 惩罚，不因 gain<=0 停）----
            while current_kill != target_kills and remaining:
                if self.max_tests > 0 and len(selected) >= self.max_tests:
                    result.termination = "max_tests_reached"
                    hard_stopped = True
                    break
                budget_left = self.budget_tokens - used_cost

                best_key: Optional[tuple] = None
                best_meta: Optional[dict[str, Any]] = None
                for candidate in remaining:
                    meta = self._eval_candidate(
                        candidate, current_cov, current_kill, L, M, normalized_costs
                    )
                    if meta["cost"] > budget_left:
                        continue
                    if meta["new_kill"] <= 0:
                        continue  # 阶段1 只挑还能补杀伤的候选
                    key = (meta["new_kill"], -meta["cost"], _ReverseStr(candidate.test_id))
                    if best_key is None or key > best_key:
                        best_key = key
                        best_meta = meta

                if best_meta is None:
                    # 没有可负担的新杀手（预算受限或剩余候选已无新杀伤）：结束阶段1，进入阶段2
                    break

                candidate = best_meta["candidate"]
                current_cov |= set(candidate.covered_lines)
                current_kill |= set(candidate.killed_mutants)
                used_cost += best_meta["cost"]
                objective += best_meta["gain"]
                selected.append(candidate)
                remaining.remove(candidate)
                self._record_step(
                    result, len(selected), best_meta, objective,
                    current_cov, current_kill, used_cost, L, M,
                )

        # ---- 阶段2 / 原贪心：补覆盖（kill_preserving 时接在阶段1之后；关闭时即全部选择逻辑）----
        if not hard_stopped:
            while remaining:
                if self.max_tests > 0 and len(selected) >= self.max_tests:
                    result.termination = "max_tests_reached"
                    break
                budget_left = self.budget_tokens - used_cost

                best_key = None
                best_meta = None
                feasible_exists = False
                for candidate in remaining:
                    meta = self._eval_candidate(
                        candidate, current_cov, current_kill, L, M, normalized_costs
                    )
                    if meta["cost"] > budget_left:
                        continue
                    feasible_exists = True
                    # 排序键：效率 → 绝对收益 → 更低成本 → 更小 test_id（与历史口径一致，保证确定性）
                    key = (meta["efficiency"], meta["gain"], -meta["cost"], _ReverseStr(candidate.test_id))
                    if best_key is None or key > best_key:
                        best_key = key
                        best_meta = meta

                if best_meta is None:
                    result.termination = "budget_exhausted" if not feasible_exists else "no_candidate"
                    break

                # 无正收益则停止（Greedy 单调性子集选择的常规终止）
                if best_meta["gain"] <= 0:
                    result.termination = "no_positive_gain"
                    break

                candidate = best_meta["candidate"]
                current_cov |= set(candidate.covered_lines)
                current_kill |= set(candidate.killed_mutants)
                used_cost += best_meta["cost"]
                objective += best_meta["gain"]
                selected.append(candidate)
                remaining.remove(candidate)
                self._record_step(
                    result, len(selected), best_meta, objective,
                    current_cov, current_kill, used_cost, L, M,
                )

        if not result.termination:
            result.termination = "all_selected" if not remaining else "budget_exhausted"

        result.selected_tests = selected
        result.selected_ids = [c.test_id for c in selected]
        result.total_tests = len(selected)
        result.total_cost = used_cost
        result.coverage_rate = round(len(current_cov) / L, 6) if L > 0 else 0.0
        result.kill_rate = round(len(current_kill) / M, 6) if M > 0 else 0.0
        result.objective_value = round(objective, 6)
        return result

    # --------------------------------------------------------
    # 步骤32：筛选效果对比导出
    # --------------------------------------------------------
    def compare(
        self,
        before: SelectionResult | Mapping[str, Any],
        after: SelectionResult | Mapping[str, Any],
    ) -> SelectionComparison:
        """实例方法形式的 compare（与模块级 compare 等价）"""
        return compare(before, after)


# ============================================================
# 确定性排序辅助：test_id 升序优先（max 元组中取反无法直接支持字符串，
# 因此用包装类把"字符串升序"转换为可比较的降序键）
# ============================================================
class _ReverseStr:
    """让 string 在 max 比较中实现升序优先（越小越优）的包装类型"""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: "_ReverseStr") -> bool:
        return self.value > other.value

    def __gt__(self, other: "_ReverseStr") -> bool:
        return self.value < other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ReverseStr) and self.value == other.value


# ============================================================
# 步骤32：模块级 compare（供论文 4.5 节消融表直接调用）
# ============================================================
def _extract_metrics(payload: SelectionResult | Mapping[str, Any]) -> dict[str, Any]:
    """把 SelectionResult / dict 统一提取为指标字典"""
    if isinstance(payload, SelectionResult):
        return payload.model_dump()
    if isinstance(payload, BaseModel):
        return payload.model_dump()
    return dict(payload or {})


def _first_present(data: Mapping[str, Any], keys: Iterable[str], default: Any) -> Any:
    """按候选键顺序取第一个存在的值"""
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def compare(
    before: SelectionResult | Mapping[str, Any],
    after: SelectionResult | Mapping[str, Any],
) -> SelectionComparison:
    """
    对比筛选前后的用例数、MS、覆盖率、Token 成本，并给出压缩率。

    参数:
        before: 筛选前指标（SelectionResult、其它 Pydantic 模型或 dict）
        after: 筛选后指标（同上）

    返回:
        SelectionComparison（可 model_dump() 为 JSON）
    """
    before_data = _extract_metrics(before)
    after_data = _extract_metrics(after)

    before_tests = int(_first_present(
        before_data, ("total_tests", "test_count"), len(before_data.get("selected_ids", []) or [])
    ))
    after_tests = int(_first_present(
        after_data, ("total_tests", "test_count"), len(after_data.get("selected_ids", []) or [])
    ))
    before_ms = float(_first_present(before_data, ("kill_rate", "mutation_score", "ms"), 0.0))
    after_ms = float(_first_present(after_data, ("kill_rate", "mutation_score", "ms"), 0.0))
    before_cov = float(_first_present(before_data, ("coverage_rate", "statement_coverage", "coverage"), 0.0))
    after_cov = float(_first_present(after_data, ("coverage_rate", "statement_coverage", "coverage"), 0.0))
    before_token = int(_first_present(before_data, ("total_cost", "token_cost"), 0))
    after_token = int(_first_present(after_data, ("total_cost", "token_cost"), 0))

    return SelectionComparison(
        before_tests=before_tests,
        after_tests=after_tests,
        test_count_delta=after_tests - before_tests,
        test_count_change_rate=(
            round(after_tests / before_tests - 1.0, 6) if before_tests > 0 else None
        ),
        before_mutation_score=before_ms,
        after_mutation_score=after_ms,
        mutation_score_delta=round(after_ms - before_ms, 6),
        before_coverage=before_cov,
        after_coverage=after_cov,
        coverage_delta=round(after_cov - before_cov, 6),
        before_token_cost=before_token,
        after_token_cost=after_token,
        token_cost_delta=after_token - before_token,
        token_cost_change_rate=(
            round(after_token / before_token - 1.0, 6) if before_token > 0 else None
        ),
        compression_rate=(
            round(1.0 - after_tests / before_tests, 6) if before_tests > 0 else None
        ),
        token_compression_rate=(
            round(1.0 - after_token / before_token, 6) if before_token > 0 else None
        ),
    )
