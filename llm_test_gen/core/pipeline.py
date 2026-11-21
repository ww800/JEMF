"""
主流程状态机（步骤 33～42，阶段三）
=====================================
把阶段一、二的模块串成论文实验主链路：

    初始生成 → 静态过滤 → 执行验证 → 错误诊断 → 路由
        → 精化（执行/变异） → 终态过滤 → 联合筛选 → 记录

设计要点：
1. 所有开关、Prompt 模式、轮次预算与评分权重均从 config/profiles.py 读取；
2. 每个环节写入 pipeline_state，每轮写入 RoundRecord，结束写入 RunRecord；
3. 断点续跑复用 Recorder，按 run_id + sample_id + config_name 判断 is_done；
4. 单样本异常只会把该样本记为 failed，不会中断整批实验；
5. B1～B8 共用同一个 MetricEvaluator，保证指标口径一致。
"""

from __future__ import annotations

import ast
import re
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

from config.config import get_settings
from config.profiles import ProfileConfig, get_profile
from core.metrics import EvalOutcome, MetricEvaluator, generate_mutants, valid_line_numbers
from core.recorder import Recorder
from core.router import Router, RoutingDecision
from core.stack_dump import clear_context, set_context
from models.context import FunctionContext
from models.record import RoundRecord, RunRecord, SampleRecord
from models.result import MutationInfo
from modules.branch_extractor import BranchExtractor
from modules.code_parser import CodeParser
from modules.complexity_calculator import ComplexityCalculator
from modules.error_parser import normalize_error_code
from modules.executor import ExecutionFeedbackGenerator
from modules.hallucination_filter import FilterResult, HallucinationFilter
from modules.llm_client import BaseLLMClient, get_llm_client
from modules.manual_test_loader import ManualTestLoader
from modules.mutation_feedback import MutationFeedbackGenerator
from modules.prompt_builder import PromptBuilder
from modules.pynguin_runner import PynguinRunner
from modules.selector import CandidateTest, JointSelector
from utils.helpers import extract_code_block, safe_filename, write_json
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 0. 流程状态常量
# ============================================================
STAGE_INIT = "initial_generation"
STAGE_FILTER = "static_filter"
STAGE_EXECUTE = "execution_validation"
STAGE_DIAGNOSE = "diagnosis"
STAGE_ROUTE = "routing"
STAGE_REFINE = "refinement"
STAGE_FINAL_FILTER = "final_filter"
STAGE_SELECT = "joint_selection"
STAGE_RECORD = "record"

ALL_STAGES = (
    STAGE_INIT,
    STAGE_FILTER,
    STAGE_EXECUTE,
    STAGE_DIAGNOSE,
    STAGE_ROUTE,
    STAGE_REFINE,
    STAGE_FINAL_FILTER,
    STAGE_SELECT,
    STAGE_RECORD,
)


# ============================================================
# 1. 返回结构
# ============================================================
class PipelineResult(BaseModel):
    """单样本单配置的流程结果"""

    run_id: str
    sample_id: str
    config_name: str
    status: str = Field(default="running", description="completed / failed / skipped")
    fail_reason: Optional[str] = None
    already_done: bool = Field(default=False, description="是否因断点续跑而跳过")
    rounds: int = Field(default=0, description="RoundRecord 数量")
    final_metrics: dict[str, Any] = Field(default_factory=dict)
    route_decisions: list[dict[str, Any]] = Field(default_factory=list)
    token_usage: dict[str, Any] = Field(default_factory=dict)
    prompt_mode: str = ""
    approx_sota: bool = False
    elapsed_seconds: float = 0.0
    stage_history: list[dict[str, Any]] = Field(default_factory=list)


# ============================================================
# 2. Pipeline
# ============================================================
class Pipeline:
    """实验主流程状态机（单样本执行单元）"""

    def __init__(
        self,
        target_code: str,
        sample: SampleRecord,
        config_name: str,
        seed: int = 42,
        recorder: Optional[Recorder] = None,
        llm_client: Optional[BaseLLMClient] = None,
        run_id: Optional[str] = None,
        force: bool = False,
        profile: Optional[ProfileConfig] = None,
        target_file: Optional[str | Path] = None,
        mutants: Optional[list[MutationInfo]] = None,
        evaluation_cache: Optional[dict[str, Any]] = None,
        method_line_range: Optional[tuple[int, int]] = None,
    ) -> None:
        """
        参数:
            target_code: 被测方法源码
            sample: 样本元数据
            config_name: 实验配置名 B1～B8
            seed: 随机种子（与变异抽样、运行目录绑定）
            recorder: 记录器（可注入，便于离线验证使用临时目录）
            llm_client: LLM 客户端（同一次实验中八组共用同一个实例）
            run_id: 运行标识；默认按 config_name + seed 生成
            force: 是否忽略断点已完成标记
            profile: 可注入的 profile（默认从 B1～B8 表读取）
            target_file: 被测文件路径（Pynguin 与人工测试定位用）
            mutants: 可选预生成变异体池（离线验证缩减规模用；默认按被测代码全量生成）
            evaluation_cache: 可选共享评估缓存（离线验证复用同一份指标结果）
            method_line_range: 目标方法行区间；整模块输入（B3）时用于收敛覆盖率与变异口径
        """
        self.settings = get_settings()
        self.profile = profile or get_profile(config_name)
        self.config_name = self.profile.config_name
        self.seed = int(seed)
        self.sample = sample
        self.target_code = target_code.strip()
        self.target_file = Path(target_file) if target_file else None
        self.force = bool(force)

        self.recorder = recorder or Recorder()
        self.run_id = run_id or self.recorder.build_run_id(
            self.config_name,
            self.seed,
            model_name=(
                self.settings.model.model_name if self.profile.source == "llm" else None
            ),
        )
        self.recorder.ensure_run(
            self.run_id,
            config_snapshot={
                "profile": self.profile.model_dump(),
                "model": self.settings.model.model_dump(),
            },
        )

        # 只有 LLM 来源才必须持有客户端；B3/B4 允许为 None
        self.llm = llm_client
        if self.llm is None and self.profile.source == "llm":
            self.llm = get_llm_client()

        # 统一指标计算器（八组共用；缓存默认关闭，不影响生产口径）
        self.evaluator = MetricEvaluator(cache=evaluation_cache)
        self.router = Router()
        self.prompt_builder = PromptBuilder()
        self.exec_feedback = ExecutionFeedbackGenerator()
        self.mutation_feedback = MutationFeedbackGenerator(
            mode=self.profile.mutation_feedback_mode
        )
        self.selector = JointSelector(self.settings.selection)

        # 过滤：干预过滤器与 HR 测量过滤器分离，保证 B1/B2 不被过滤但仍可测 HR
        self.intervention_filter = HallucinationFilter() if self.profile.enable_filter else None
        self.hr_filter = HallucinationFilter()

        # B3 / B4 外部来源
        self.pynguin_runner = PynguinRunner(
            output_dir=self.profile.pynguin_output_dir,
            timeout_seconds=self.profile.pynguin_timeout_seconds,
            search_time=self.profile.pynguin_search_time,
        )
        self.manual_loader = ManualTestLoader(self.profile.manual_tests_dir)

        # 目标上下文与变异体（一次生成，所有轮次复用，保证同口径）
        self.target_context = self._build_context()
        self.method_line_range = method_line_range
        if mutants is not None:
            self.mutants = list(mutants)
        else:
            self.mutants = generate_mutants(self.target_code)
            # 整模块输入（B3）时只保留目标方法行区间内的变异体，与单方法口径对齐
            if self.method_line_range is not None:
                lo, hi = self.method_line_range
                self.mutants = [
                    m for m in self.mutants if lo <= self._mutant_line(m) <= hi
                ]

        # 运行态
        self._rounds: list[RoundRecord] = []
        self._route_decisions: list[dict[str, Any]] = []
        self._stage_history: list[dict[str, Any]] = []
        self._pending_flagged: list[Any] = []
        self._flagged_ids: set[str] = set()
        self._carry_tokens = 0
        self._best_metrics: Optional[dict[str, Any]] = None
        self._best_outcome: Optional[EvalOutcome] = None
        self._best_code: str = ""
        self._best_score: float = -1.0
        self._has_tests = False
        self._budget_exhausted = False
        self._last_filter_result: Optional[FilterResult] = None
        self._filter_emptied = False
        # 过滤清空重生：暂存被硬剔除的原始代码与剔除原因（初始生成阶段）。
        # 重生只做一次，避免"生成—全剔—重生"无限空转；详见 _revive_after_empty_filter。
        self._empty_filter_source: str = ""
        self._empty_filter_reason: str = ""
        self._revive_attempted = False
        self._started_at = datetime.now().isoformat(timespec="seconds")
        self._last_fail_reason: Optional[str] = None

    # ========================================================
    # 2.1 对外主入口
    # ========================================================
    def run(self, initial_test_code: Optional[str] = None) -> PipelineResult:
        """
        跑完整流程并返回结构化结果。

        参数:
            initial_test_code: 可选的外部初始测试代码（便于复现与离线验证）
        """
        # ---- 断点续跑：按 run_id + sample_id + config_name 判断 ----
        if not self.force and self.recorder.is_done(
            self.run_id, self.sample.sample_id, self.config_name
        ):
            logger.info("断点续跑跳过已完成样本: %s / %s", self.sample.sample_id, self.config_name)
            return PipelineResult(
                run_id=self.run_id,
                sample_id=self.sample.sample_id,
                config_name=self.config_name,
                status="completed",
                already_done=True,
                prompt_mode=self.profile.prompt_mode,
                approx_sota=self.profile.approx_sota,
                stage_history=list(self._stage_history),
            )

        started = time.time()
        self._llm_begin()
        self._save_state(STAGE_INIT, status="running")
        # 绑定线程级诊断上下文：超时取证时能回答"这次超时属于哪个样本"
        set_context(
            sample_id=self.sample.sample_id,
            config=self.config_name,
            run_id=self.run_id,
        )

        try:
            result = self._run_body(initial_test_code)
        except Exception as exc:  # noqa: BLE001 - 单样本异常不得中断整批实验
            logger.exception("样本流程异常 %s / %s: %s", self.sample.sample_id, self.config_name, exc)
            result = self._build_failure_result(exc)
        finally:
            clear_context()

        result.token_usage = self._llm_end()
        result.elapsed_seconds = round(time.time() - started, 3)
        result.rounds = len(self._rounds)
        result.stage_history = list(self._stage_history)
        self._finalize(result)
        return result

    # ========================================================
    # 2.2 主链路
    # ========================================================
    def _run_body(self, initial_test_code: Optional[str]) -> PipelineResult:
        """初始生成 → 过滤 → 执行 → 路由 → 精化 → 终态过滤 → 筛选"""
        # ---- 步骤 33-1：初始生成 ----
        self._stage(STAGE_INIT)
        code, status, reason = self._prepare_initial(initial_test_code)
        if status != "ok":
            self._record_round(
                round_index=1,
                code="",
                metrics=self._zero_metrics(),
                channel=self.profile.channel_label,
                status=status,
                fail_reason=reason,
                decision=None,
                token_cost=0,
            )
            self._last_fail_reason = reason
            final = "skipped" if status == "skipped" else "failed"
            return PipelineResult(
                run_id=self.run_id,
                sample_id=self.sample.sample_id,
                config_name=self.config_name,
                status=final,
                fail_reason=reason,
                prompt_mode=self.profile.prompt_mode,
                approx_sota=self.profile.approx_sota,
            )

        # ---- 移除测试代码里对被测符号的重复定义（仅 LLM 生成场景） ----
        # 若测试文件中重新实现被测方法，会遮蔽真实被测实现：
        # 覆盖率与变异杀伤率都会落在副本上（变异体永远杀不死），指标失真。
        if self.profile.source == "llm":
            code = self._strip_target_redefinition(code)

        # ---- 步骤 33-2：静态过滤（仅 B8 等开启 filter 的配置） ----
        self._stage(STAGE_FILTER)
        code, filter_result = self._apply_filter(code, stage="initial")

        # ---- 过滤清空重生：初始生成被整组硬剔除（如语法错误）时，给一次
        #      带反馈的重新生成机会，避免全量实验因单笔 LLM 的格式笔误随机减员。
        #      重生走执行反馈通道口径（修复语法/导入类失败），计入轮次与 token。 ----
        if self._filter_emptied and not code.strip():
            code, filter_result = self._revive_after_empty_filter(code, filter_result)
            self._filter_emptied = not bool(code.strip())

        # ---- 步骤 33-3 / 33-4：执行验证 + 错误诊断 ----
        self._stage(STAGE_EXECUTE)
        outcome = self._evaluate(code)
        self._stage(STAGE_DIAGNOSE, extra={"error_codes": self._error_codes(outcome.result)})

        # ---- 步骤 33-5 / 33-6：路由 + 精化 ----
        self._stage(STAGE_ROUTE)
        if self.profile.mode == "none":
            metrics = self._metric_with_hr(outcome, self._measure_hallucination(code))
            status = "success" if outcome.metrics.get("passed") else "failed"
            reason = None if outcome.metrics.get("passed") else self._first_error_code(outcome)
            self._record_round(
                round_index=len(self._rounds) + 1,
                code=code,
                metrics=metrics,
                channel=self.profile.channel_label,
                status=status,
                fail_reason=reason,
                decision=None,
                token_cost=self._carry_tokens,
            )
            self._carry_tokens = 0
            self._consider_best(code, outcome, metrics)
            self._last_fail_reason = reason
        else:
            self._stage(STAGE_REFINE)
            self._run_refinement(code, outcome)

        # ---- 步骤 33-7：终态过滤 ----
        self._stage(STAGE_FINAL_FILTER)
        final_code = self._best_code or code
        if self.intervention_filter is not None and final_code.strip():
            filtered_code, _ = self._apply_filter(final_code, stage="final")
            if not filtered_code.strip():
                # 终态过滤硬剔除全部用例：无有效测试可报告（步骤 29 / 33-7）
                self._best_code = ""
                self._best_outcome = None
                self._best_metrics = self._zero_metrics()
                self._best_score = -1.0
                self._has_tests = False
            elif filtered_code != final_code:
                final_outcome = self._evaluate(filtered_code)
                metrics = self._metric_with_hr(
                    final_outcome, self._measure_hallucination(filtered_code)
                )
                self._best_code = filtered_code
                self._best_outcome = final_outcome
                self._best_metrics = metrics
                self._best_score = self._score(metrics)
                self._has_tests = self._has_tests or self._executed_tests(metrics) > 0

        # ---- 步骤 33-8：联合筛选 ----
        self._stage(STAGE_SELECT)
        if self.profile.enable_joint_selection and self._best_code.strip():
            self._run_joint_selection()

        # ---- 步骤 33-9：记录 ----
        self._stage(STAGE_RECORD)
        return self._build_completed_result()

    # ========================================================
    # 2.3 初始生成
    # ========================================================
    def _prepare_initial(self, initial_test_code: Optional[str]) -> tuple[str, str, Optional[str]]:
        """按来源生成/加载初始测试代码；返回 (code, status, fail_reason)"""
        if self.profile.source == "pynguin":
            project_root, qualname = self._pynguin_target()
            result = self.pynguin_runner.generate(
                self.target_code,
                module_name=qualname or self.sample.method_name,
                seed=self.seed,
                project_path=project_root,
                module_qualname=qualname,
            )
            if result.status == "success" and result.test_code.strip():
                # Pynguin 以模块为单位生成，这里只保留覆盖目标方法的用例
                selected = PynguinRunner.select_tests_for_method(
                    result.test_code, self.sample.method_name
                )
                if selected.strip():
                    return selected, "ok", None
                return "", "skipped", "pynguin_target_method_not_covered"
            return "", result.status, result.fail_reason

        if self.profile.source == "manual":
            result = self.manual_loader.load(
                project=self.sample.project or "default",
                method_name=self.sample.method_name,
                class_name=self.sample.class_name,
            )
            if result.status == "success":
                return result.test_code, "ok", None
            return "", result.status, result.fail_reason

        # ---- LLM 初始生成 ----
        if initial_test_code is not None and initial_test_code.strip():
            return initial_test_code, "ok", None
        if self.llm is None:
            return "", "failed", "llm_client_not_available"

        prompt = self._build_initial_prompt()
        try:
            self.recorder.save_raw(
                self.run_id,
                name=f"{self.sample.sample_id}_initial_prompt_{self.profile.prompt_mode}",
                content=prompt,
            )
            response = self.llm.generate_text(prompt)
            self._carry_tokens = self._used_tokens()
            self.recorder.save_raw(
                self.run_id,
                name=f"{self.sample.sample_id}_initial_response_{self.profile.prompt_mode}",
                content=response.text,
            )
            code = extract_code_block(response.text)
            if not code.strip():
                return "", "failed", "empty_llm_response"
            return code, "ok", None
        except Exception as exc:  # noqa: BLE001
            logger.warning("初始生成失败 %s: %s", self.sample.sample_id, exc)
            return "", "failed", f"llm_error: {type(exc).__name__}: {exc}"

    @staticmethod
    def _target_defined_names(target_code: str) -> set[str]:
        """被测源码中定义的顶层符号名（函数/类）；解析失败时返回空集"""
        try:
            tree = ast.parse(textwrap.dedent(target_code or "").strip())
        except SyntaxError:
            return set()
        names = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        if not names:
            names = {
                node.name
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        return names

    def _strip_target_redefinition(self, test_code: str) -> str:
        """
        移除测试代码中对被测符号的重复定义（LLM 常在测试文件里复制被测实现）。

        保留这些定义会让测试调用本地副本而非真实被测代码，导致覆盖率与 MS 失真。
        只删除与目标符号同名的顶层定义，不动测试函数与 import。
        """
        names = self._target_defined_names(self.target_code)
        if not names or not (test_code or "").strip():
            return test_code
        try:
            tree = ast.parse(test_code)
        except SyntaxError:
            return test_code

        lines = test_code.splitlines(keepends=True)
        excluded: set[int] = set()
        removed: set[str] = set()
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if node.name not in names:
                continue
            start = min(
                [node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])]
            )
            end = getattr(node, "end_lineno", None) or start
            excluded.update(range(start - 1, end))
            removed.add(node.name)

        if not excluded:
            return test_code
        logger.warning(
            "测试代码重复定义被测符号 %s，已移除该定义以保证调用真实实现",
            sorted(removed),
        )
        return "".join(line for idx, line in enumerate(lines) if idx not in excluded)

    def _build_initial_prompt(self) -> str:
        """按 profile.prompt_mode 构建初始 Prompt（B1/B2 唯一差异点）"""
        base = self.prompt_builder.build_base_prompt(self.target_code)
        if self.profile.prompt_mode == "cot" and self.profile.cot_guidance:
            return f"{base}\n\n{self.profile.cot_guidance}"
        return base

    # ========================================================
    # 2.4 精化循环（执行 / 变异 / 双通道）
    # ========================================================
    def _run_refinement(self, code: str, initial_outcome: EvalOutcome) -> None:
        """
        统一精化循环。

        轮内顺序：评估当前代码 → 路由/通道选择 → （可选）LLM 精化
                  → 过滤新代码 → 写 RoundRecord → 进入下一轮
        """
        mode = self.profile.mode
        max_rounds = self._max_rounds(mode)
        # 过滤清空重生会先占一个 round1（channel=execution）；精化轮次从其后顺延，
        # 避免两条 round1 撞号。未重生时偏移为 0，行为与修改前完全一致。
        round_offset = len(self._rounds)
        outcome = initial_outcome
        evaluated_code = code
        no_improve = 0
        refined_last = False

        for round_index in range(1 + round_offset, max_rounds + 1 + round_offset):
            if round_index > 1:
                evaluated_code = code
                outcome = self._evaluate(code)

            hr = self._measure_hallucination(code)
            metrics = self._metric_with_hr(outcome, hr)
            score = self._score(metrics)

            # ---- 多轮择优 ----
            if self._best_metrics is None or score > self._best_score + 1e-9:
                self._consider_best(code, outcome, metrics)
                no_improve = 0
            else:
                no_improve += 1

            self._has_tests = self._has_tests or self._executed_tests(metrics) > 0

            # ---- 满分提前终止（2026-11-18，patience 闸门的第一层）----
            # SC/BC/ER/MS 全为 1 时已无任何改进空间。旧逻辑仍按路由继续走，
            # 而 R4→execution 兜底（bug #23 修复）会让"指标满分但个别用例失败"
            # 的样本继续烧 LLM 轮次（实测 B8 单样本 40k token、指标零提升）。
            # 满分即收敛，直接终止，与路由决策无关。
            _weight_sum = sum((self.profile.score_weights or {}).values())
            if _weight_sum > 0 and score >= _weight_sum - 1e-9:
                logger.info(
                    "满分提前终止 %s / %s（score=%.4f 已达上限，不再精化）",
                    self.sample.sample_id, self.config_name, score,
                )
                _passed = bool(metrics.get("passed"))
                _reason = None if _passed else self._first_error_code(outcome)
                self._record_round(
                    round_index, code, metrics, "none",
                    "success" if _passed else "failed", _reason, None,
                    token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                self._last_fail_reason = _reason
                refined_last = False
                break

            # ---- 路由 / 通道决策 ----
            decision = self._make_decision(outcome)
            action, channel = self._select_action(mode, outcome, decision)

            # ---- R4 / 无精化：记录本轮并结束 ----
            if action == "none":
                status = "success" if metrics.get("passed") else "failed"
                reason = None if metrics.get("passed") else self._first_error_code(outcome)
                self._record_round(
                    round_index, code, metrics, channel, status, reason, decision,
                    token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                self._last_fail_reason = reason
                refined_last = False
                break

            # ---- 连续无提升终止（B7 固定轮次不启用） ----
            limit = self._no_improve_limit(mode)
            if limit is not None and round_index > 1 and no_improve >= limit:
                self._record_round(
                    round_index, code, metrics, channel, "no_improve", None, decision,
                    token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                refined_last = False
                break

            # ---- Token 预算 ----
            if self._budget_exhausted_now():
                self._budget_exhausted = True
                self._record_round(
                    round_index, code, metrics, channel, "budget_exhausted", None, decision,
                    token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                refined_last = False
                break

            # ---- 生成反馈 ----
            feedback = self._build_feedback(action, outcome, code, round_index)
            if not feedback.strip():
                self._record_round(
                    round_index, code, metrics, channel, "failed", "empty_feedback", decision,
                    token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                self._last_fail_reason = "empty_feedback"
                refined_last = False
                break

            if self.llm is None:
                self._record_round(
                    round_index, code, metrics, channel, "failed", "llm_client_not_available",
                    decision, token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                self._last_fail_reason = "llm_client_not_available"
                refined_last = False
                break

            # ---- 调用 LLM 精化 ----
            tokens_before = self._used_tokens()
            try:
                response, raw_path = self._call_llm(feedback, round_index, channel)
                delta = self._used_tokens() - tokens_before
            except Exception as exc:  # noqa: BLE001
                logger.warning("精化 LLM 调用失败 %s: %s", self.sample.sample_id, exc)
                self._record_round(
                    round_index, code, metrics, channel, "failed",
                    f"llm_error: {type(exc).__name__}: {exc}", decision,
                    token_cost=self._carry_tokens,
                )
                self._carry_tokens = 0
                self._last_fail_reason = f"llm_error: {type(exc).__name__}"
                refined_last = False
                break

            new_code = extract_code_block(response.text)
            if not new_code.strip():
                self._record_round(
                    round_index, code, metrics, channel, "failed", "empty_llm_response",
                    decision, token_cost=self._carry_tokens + delta, raw_response_path=raw_path,
                )
                self._carry_tokens = 0
                self._last_fail_reason = "empty_llm_response"
                refined_last = False
                break

            # 新代码经静态过滤（B8 每个精化轮都过一遍）
            # 变异反馈模板只要求输出"新增测试函数"，需与现有用例合并，
            # 否则会丢失已有 import 与测试（步骤 33-6 / 35）
            if self.profile.source == "llm":
                new_code = self._strip_target_redefinition(new_code)
            if channel == "mutation":
                new_code = f"{code.rstrip()}\n\n{new_code.strip()}\n"
                logger.info(
                    "变异反馈合并新增用例 %s/%s: %d -> %d 字符",
                    self.sample.sample_id,
                    self.config_name,
                    len(code),
                    len(new_code),
                )
            new_code, _ = self._apply_filter(new_code, stage=f"refine_r{round_index}")
            if not new_code.strip():
                # 精化轮被 H1/H4 硬过滤清空：绝不能把已有测试集置空，
                # 否则后续轮次在空代码上继续"精化"、最终指标归零（实测 B8 出现）。
                # 保留上一版测试集，本轮按无提升处理。
                logger.warning(
                    "%s 精化第%d轮过滤后无保留用例，保留上一版测试集",
                    self.sample.sample_id,
                    round_index,
                )
                new_code = code

            # 本轮动作成功，记录本轮（含本轮实际消耗的 token）
            self._record_round(
                round_index, code, metrics, channel, "success", None, decision,
                token_cost=self._carry_tokens + delta, raw_response_path=raw_path,
            )
            self._carry_tokens = 0
            code = new_code
            refined_last = True

        # ---- 循环结束后评估最后一版精化代码（不计入轮次，只更新最优解） ----
        if refined_last and code != evaluated_code:
            final_outcome = self._evaluate(code)
            final_metrics = self._metric_with_hr(
                final_outcome, self._measure_hallucination(code)
            )
            self._has_tests = self._has_tests or self._executed_tests(final_metrics) > 0
            if self._best_metrics is None or self._score(final_metrics) > self._best_score + 1e-9:
                self._consider_best(code, final_outcome, final_metrics)
            else:
                # 精化未带来提升：保留更优的上一版本
                logger.info("精化未提升，保留更优版本: %s / %s", self.sample.sample_id, self.config_name)

    # ========================================================
    # 2.5 通道决策
    # ========================================================
    def _make_decision(self, outcome: EvalOutcome) -> Optional[RoutingDecision]:
        """仅启用路由时生成 R1～R4 决策，并写入日志与统计"""
        if not self.profile.enable_routing:
            return None
        decision = self.router.route(
            outcome.result,
            outcome.alive_mutants,
            outcome.metrics.get("covered_lines", []),
        )
        self._route_decisions.append(decision.model_dump())
        logger.info(
            "路由决策 config=%s sample=%s rule=%s route=%s resolution=%s alive=%s passed=%s codes=%s",
            self.config_name, self.sample.sample_id, decision.rule, decision.route,
            decision.resolution, decision.alive_mutants, decision.tests_passed,
            decision.error_codes,
        )
        return decision

    def _select_action(
        self,
        mode: str,
        outcome: EvalOutcome,
        decision: Optional[RoutingDecision],
    ) -> tuple[str, str]:
        """把路由决策/消融模式转成 action 与 RoundRecord.channel"""
        if decision is not None:
            if decision.route == "none":
                return "none", "none"
            return decision.route, decision.route

        if mode == "execution":
            if outcome.metrics.get("passed"):
                return "none", "none"
            return "execution", "execution"

        if mode == "mutation":
            if not self._mutation_action_available(outcome):
                return "none", "none"
            return "mutation", "mutation"

        return "none", "none"

    def _mutation_action_available(self, outcome: EvalOutcome) -> bool:
        """变异通道是否仍值得继续：有效判定集 + 存活变异体 + 未达阈值"""
        if not outcome.valid_oracle:
            return False
        if int(outcome.metrics.get("total_mutants", 0)) <= 0:
            return False
        if not outcome.alive_mutants:
            return False
        if not self.profile.fixed_rounds:
            threshold = float(self.settings.iteration.kill_rate_threshold)
            if float(outcome.metrics.get("mutation_score", 0.0)) >= threshold:
                return False
        return True

    # ========================================================
    # 2.6 反馈构建
    # ========================================================
    def _build_feedback(
        self,
        action: str,
        outcome: EvalOutcome,
        code: str,
        round_index: int,
    ) -> str:
        if action == "execution":
            failures = list(outcome.result.get("failures") or [])
            if failures:
                results = self.exec_feedback.generate_batch(
                    failures, self.target_code, code, round_index
                )
                return "\n\n".join(
                    item.feedback_text for item in results if item.feedback_text
                )
            logger.info("未解析到失败用例，使用执行反馈兜底 Prompt")
            prompt = (
                f"{self.profile.execution_fallback_prompt}\n\n"
                f"{self.prompt_builder.build_code_section(self.target_code)}"
            )
            # 收集阶段错误（语法/导入）没有 failure 明细，附上 pytest 原文供模型定位
            excerpt = self._collection_error_excerpt(outcome.result)
            if excerpt:
                prompt = f"{prompt}\n\n[pytest 收集阶段错误原文]\n{excerpt}"
            return prompt

        if action == "mutation":
            if outcome.mutation_summary is None:
                return ""
            prompt = self.mutation_feedback.generate_from_test_result(
                outcome.mutation_summary,
                self.target_code,
                code,
                round_index,
            )
            # B7：MuTAP 式近似 Prompt 前置说明（固定轮次 + 只针对存活变异体）
            if self.profile.approx_sota and self.profile.b7_prompt_guidance:
                prompt = f"{self.profile.b7_prompt_guidance}\n\n{prompt}"
            # B8：H2 待补强标记真正回流到变异通道
            if (
                self.profile.h2_flag_feedback
                and self.profile.h2_reinforce_header
                and self._pending_flagged
            ):
                lines = [self.profile.h2_reinforce_header]
                for item in self._pending_flagged:
                    test_id = self._flagged_test_id(item)
                    rules = ",".join(str(rule) for rule in getattr(item, "rules", []))
                    reason = getattr(item, "reason", "")
                    lines.append(f"- {test_id}（规则: {rules or 'H2'}）：{reason}")
                prompt = f"{prompt}\n\n" + "\n".join(lines)
                logger.info("H2 待补强标记回流变异通道: %s 条", len(self._pending_flagged))
                self._pending_flagged = []
            return prompt

        return ""

    @staticmethod
    def _collection_error_excerpt(result: dict[str, Any], max_lines: int = 12) -> str:
        """从 pytest 原始输出中截取收集阶段错误片段（供执行反馈 Prompt）"""
        raw = "\n".join(
            str(result.get(key, "") or "") for key in ("raw_stderr", "raw_output")
        )
        keywords = (
            "error", "syntax", "invalid", "indent", "import",
            "modulenotfound", "no module named", "traceback",
        )
        picked = [
            line.rstrip()
            for line in raw.splitlines()
            if line.strip() and any(k in line.lower() for k in keywords)
        ]
        return "\n".join(picked[-max_lines:])

    def _call_llm(self, prompt: str, round_index: int, channel: str) -> tuple[Any, str]:
        """调用 LLM 并保存原始响应"""
        response = self.llm.generate_text(prompt)
        raw_path = self.recorder.save_raw(
            self.run_id,
            name=f"{self.sample.sample_id}_r{round_index}_{channel}_{self.profile.prompt_mode}",
            content=response.text,
        )
        return response, str(raw_path)

    # ========================================================
    # 2.7 静态过滤 / HR 测量
    # ========================================================
    def _apply_filter(self, code: str, stage: str) -> tuple[str, Optional[FilterResult]]:
        """应用幻觉过滤；H1/H4 硬剔除生效时不回退原始代码（步骤 29）"""
        if self.intervention_filter is None or self.target_context is None:
            return code, None
        try:
            result = self.intervention_filter.apply(
                self.target_context, code, self.target_code
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("幻觉过滤失败，保留原代码: %s", exc)
            return code, None

        self._last_filter_result = result
        self._remember_flagged(result)
        if result.kept_tests and result.kept_code.strip():
            kept = result.kept_code
        else:
            # 全部用例被硬剔除：保留空测试集，交由执行环节记为"无测试"失败，
            # 不得回退执行已被过滤器判定为幻觉的代码（步骤 29 H1/H4 硬剔除）
            kept = ""
            self._filter_emptied = True
            # 暂存原始代码与剔除原因，供初始生成阶段的一次重生使用。
            # 注意：这里存的是"被硬剔除的代码"，重生时不直接执行它，而是把剔除
            # 原因作为反馈喂给 LLM 重新生成，仍遵守 H1/H4 硬剔除口径。
            if stage == "initial":
                self._empty_filter_source = code
                reasons = [item.reason for item in result.removed if item.reason]
                self._empty_filter_reason = "；".join(reasons[:5]) or "全部用例被硬剔除"
            logger.warning(
                "%s 过滤后无保留用例（H1/H4 硬剔除生效），按无测试处理", stage
            )
        self._stage(f"{STAGE_FILTER}:{stage}", extra={
            "kept": len(result.kept_tests),
            "removed": len(result.removed),
            "flagged": len(result.flagged),
        })
        return kept, result

    def _revive_after_empty_filter(
        self,
        code: str,
        filter_result: Optional[FilterResult],
    ) -> tuple[str, Optional[FilterResult]]:
        """
        初始生成被过滤器整组硬剔除时的一次重生。

        背景：LLM 偶发单笔格式笔误（如 parametrize 列表里少一个引号）会导致整段
        测试 AST 解析失败，过滤器按 parse_error 把全部用例硬剔除。若直接判 failed，
        全量 120 样本会因这种随机笔误减员，与实验的可复现性目标冲突。

        口径约束（与论文一致）：
        - 不直接执行被剔除的代码（仍遵守 H1/H4 硬剔除）；
        - 重生走"执行反馈通道"口径：把剔除原因当作语法/导入类错误反馈给 LLM 修复，
          这正是论文"语法类失败路由至执行反馈通道"的设定；
        - 最多重生一次，计入轮次（channel=execution）与 token，受预算护栏约束。

        返回:
            (重生后的代码, 重生代码的过滤结果)；任一环节失败则返回 ("", 原结果)，
            交由后续流程按"无测试"处理。
        """
        if self._revive_attempted or self.profile.source != "llm" or self.llm is None:
            return code, filter_result
        if self._budget_exhausted_now():
            self._budget_exhausted = True
            return code, filter_result
        self._revive_attempted = True

        source = self._empty_filter_source.strip()
        if not source:
            return code, filter_result

        reason = self._empty_filter_reason or "全部用例被硬剔除"
        prompt = (
            f"{self.profile.execution_fallback_prompt}\n\n"
            f"{self.prompt_builder.build_code_section(self.target_code)}\n\n"
            "上一轮生成的测试代码被静态校验整组剔除，原因如下：\n"
            f"{reason}\n\n"
            "请修正上述问题后重新生成完整测试代码。特别注意：\n"
            "- 保证代码语法正确（字符串引号成对、括号匹配、缩进一致）；\n"
            "- 仅 import 被测方法实际依赖或标准库/已安装依赖中真实存在的符号；\n"
            "- 测试体必须调用被测方法，并对调用后的结果或状态做有效断言。\n\n"
            "上一轮被剔除的代码（供定位问题，勿直接照抄其中的错误）：\n"
            f"```python\n{source}\n```"
        )

        self._stage(f"{STAGE_FILTER}:revive", extra={"reason": reason[:200]})
        tokens_before = self._used_tokens()
        try:
            response, raw_path = self._call_llm(prompt, round_index=1, channel="execution")
            delta = self._used_tokens() - tokens_before
        except Exception as exc:  # noqa: BLE001
            logger.warning("过滤清空重生 LLM 调用失败 %s: %s", self.sample.sample_id, exc)
            self._record_round(
                round_index=1, code="", metrics=self._zero_metrics(),
                channel="execution", status="failed",
                fail_reason=f"revive_llm_error: {type(exc).__name__}", decision=None,
                token_cost=self._carry_tokens + max(0, self._used_tokens() - tokens_before),
            )
            self._carry_tokens = 0
            return "", filter_result

        new_code = extract_code_block(response.text)
        if not new_code.strip():
            self._record_round(
                round_index=1, code="", metrics=self._zero_metrics(),
                channel="execution", status="failed", fail_reason="revive_empty_response",
                decision=None, token_cost=self._carry_tokens + delta,
                raw_response_path=raw_path,
            )
            self._carry_tokens = 0
            return "", filter_result

        # 重生代码仍需通过同一套 H1/H4 硬过滤，不允许"跳过过滤直接放行"
        new_code = self._strip_target_redefinition(new_code)
        revived_code, revived_result = self._apply_filter(new_code, stage="revive")
        self._stage(f"{STAGE_FILTER}:revived", extra={
            "kept": len(revived_result.kept_tests) if revived_result else 0,
            "removed": len(revived_result.removed) if revived_result else 0,
        })
        self._record_round(
            round_index=1, code=revived_code, metrics=self._zero_metrics(),
            channel="execution",
            status="success" if revived_code.strip() else "failed",
            fail_reason=None if revived_code.strip() else "revive_filter_emptied",
            decision=None, token_cost=self._carry_tokens + delta,
            raw_response_path=raw_path,
        )
        self._carry_tokens = 0
        logger.info(
            "过滤清空重生 %s/%s: 原剔除=%s, 重生保留=%s 条",
            self.config_name, self.sample.sample_id,
            len(filter_result.removed) if filter_result else "?",
            len(revived_result.kept_tests) if revived_result else 0,
        )
        return revived_code, revived_result

    def _remember_flagged(self, result: Optional[FilterResult]) -> None:
        """累计 H2 待补强标记，供变异精化复用"""
        if result is None or not self.profile.h2_flag_feedback:
            return
        existing = {self._flagged_test_id(item) for item in self._pending_flagged}
        for item in result.flagged:
            test_id = self._flagged_test_id(item)
            self._flagged_ids.add(test_id)
            if test_id not in existing:
                self._pending_flagged.append(item)
                existing.add(test_id)

    @staticmethod
    def _flagged_test_id(item: Any) -> str:
        test = getattr(item, "test", None)
        return str(getattr(test, "test_id", test) or "")

    def _measure_hallucination(self, code: str) -> float:
        """用同一测量过滤器计算 HR；B3/B4 按论文口径记 0"""
        if not self.profile.measure_hallucination or not code.strip():
            return 0.0
        if self.target_context is None:
            return 0.0
        try:
            result = self.hr_filter.apply(self.target_context, code, self.target_code)
            return float(result.hallucination_rate)
        except Exception as exc:  # noqa: BLE001
            logger.warning("HR 测量失败: %s", exc)
            return 0.0

    # ========================================================
    # 2.8 联合筛选
    # ========================================================
    def _run_joint_selection(self) -> None:
        """按候选测试的覆盖—变异—成本做贪心联合筛选"""
        prefix, units = self._split_test_units(self._best_code)
        if not units:
            logger.info("联合筛选跳过：未解析到独立测试函数")
            return

        candidates: list[CandidateTest] = []
        for name, unit_code in units:
            single_code = self._compose_code(prefix, [unit_code])
            covered, killed = self.evaluator.evaluate_candidate(
                self.target_code,
                single_code,
                mutants=self.mutants,
                seed=self.seed,
                line_range=self.method_line_range,
            )
            candidates.append(
                CandidateTest(
                    test_id=name,
                    test_code=unit_code,
                    covered_lines=covered,
                    killed_mutants=killed,
                    token_cost=max(1, len(unit_code) // 4),
                )
            )

        selection = self.selector.select(
            candidates,
            total_coverable_lines=len(self._valid_lines()),
            total_mutants=len(self.mutants),
        )
        selected_map = {candidate.test_id: candidate for candidate in candidates}
        selected_units = [
            selected_map[test_id].test_code
            for test_id in selection.selected_ids
            if test_id in selected_map
        ]
        if not selected_units:
            logger.info("联合筛选未选中任何候选，保留筛选前测试集")
            return

        selected_code = self._compose_code(prefix, selected_units)
        final_outcome = self._evaluate(selected_code)
        final_metrics = self._metric_with_hr(
            final_outcome, self._measure_hallucination(selected_code)
        )
        final_score = self._score(final_metrics)

        # 采纳门：有效性不劣即采纳。
        # 原逻辑要求严格变好（> best + 1e-9），把「score 打平但用例大幅精简」
        # 的成果全部否决——实测 83 次筛选中 66 次（79.5%）打平却被拒，
        # 联合筛选因此形同空转。打平本身就是净收益：SC/BC/ER/MS 不变，
        # 用例数与 token 下降，正是 2.5 节承诺的「不牺牲有效性压缩成本」。
        # 两道保护：score 不得下降（避免贪心误选砍废有效测试集）、
        # HR 不得升高（守住幻觉过滤这一核心结论）。
        old_score = self._best_score
        old_metrics = self._best_metrics
        tie_eps = 1e-9
        if old_metrics is None:
            no_worse = True
        else:
            old_hr = float(old_metrics.get("hallucination_rate", 0.0))
            new_hr = float(final_metrics.get("hallucination_rate", 0.0))
            no_worse = (
                final_score >= old_score - tie_eps
                and new_hr <= old_hr + tie_eps
            )
        if no_worse:
            # 统一走 _consider_best：它同时维护 _has_tests，避免筛选轮成为唯一
            # 成功轮时 _has_tests 仍为 False，被收尾误判为 no_test_executed
            self._consider_best(selected_code, final_outcome, final_metrics)
            accepted = True
            if old_metrics is not None and abs(final_score - old_score) <= tie_eps:
                logger.info(
                    "联合筛选打平采纳（用例精简）: %s / %s (score=%.4f, before_units=%d, after_units=%d, hr=%.4f)",
                    self.config_name, self.sample.sample_id, final_score,
                    len(units), len(selected_units),
                    float(final_metrics.get("hallucination_rate", 0.0)),
                )
        else:
            accepted = False
            logger.info(
                "联合筛选未提升，保留筛选前测试集: %s / %s (before=%.4f, after=%.4f, before_hr=%.4f, after_hr=%.4f)",
                self.config_name, self.sample.sample_id, old_score, final_score,
                float(old_metrics.get("hallucination_rate", 0.0)),
                float(final_metrics.get("hallucination_rate", 0.0)),
            )

        self._record_round(
            round_index=len(self._rounds) + 1,
            code=selected_code,
            metrics=final_metrics,
            channel="selection",
            status="success",
            fail_reason=None,
            decision=None,
            token_cost=0,
        )
        logger.info(
            "联合筛选完成: 候选=%s 选中=%s 采纳=%s",
            len(candidates), len(selected_units), accepted,
        )

    @staticmethod
    def _split_test_units(code: str) -> tuple[str, list[tuple[str, str]]]:
        """把测试代码拆成 (前缀, [(测试名, 测试函数源码)])"""
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return code, []
        lines = code.splitlines(keepends=True)
        units: list[tuple[str, str]] = []
        excluded: set[int] = set()
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
            end = getattr(node, "end_lineno", start) or start
            body = "".join(lines[start - 1:end]).strip()
            units.append((node.name, body))
            excluded.update(range(start - 1, end))
        prefix = "".join(line for idx, line in enumerate(lines) if idx not in excluded).strip()
        return prefix, units

    @staticmethod
    def _compose_code(prefix: str, unit_codes: list[str]) -> str:
        """把前缀与选中的测试函数重新拼成可执行测试代码"""
        parts = [prefix.strip()] if prefix.strip() else []
        parts.extend(unit.strip() for unit in unit_codes if unit.strip())
        return "\n\n\n".join(parts) + "\n"

    # ========================================================
    # 2.9 评分 / 终止 / 记录
    # ========================================================
    @staticmethod
    def _executed_tests(metrics: dict[str, Any]) -> int:
        """实际执行用例数（passed + failed + xfailed）；收集阶段错误不计入"""
        return (
            int(metrics.get("passed_count", 0) or 0)
            + int(metrics.get("failed_count", 0) or 0)
            + int(metrics.get("xfailed_count", 0) or 0)
        )

    def _score(self, metrics: dict[str, Any]) -> float:
        weights = self.profile.score_weights or {}
        return float(
            weights.get("statement_coverage", 0.0) * float(metrics.get("statement_coverage", 0.0))
            + weights.get("branch_coverage", 0.0) * float(metrics.get("branch_coverage", 0.0))
            + weights.get("executable_rate", 0.0) * float(metrics.get("executable_rate", 0.0))
            + weights.get("mutation_score", 0.0) * float(metrics.get("mutation_score", 0.0))
        )

    def _max_rounds(self, mode: str) -> int:
        if mode == "dual":
            return int(
                self.profile.max_total_rounds
                or self.settings.iteration.max_exec_rounds
            )
        if mode == "execution":
            return int(
                self.profile.max_exec_rounds or self.settings.iteration.max_exec_rounds
            )
        if mode == "mutation":
            return int(
                self.profile.max_mutation_rounds or self.settings.iteration.max_mutation_rounds
            )
        return 1

    def _no_improve_limit(self, mode: str) -> Optional[int]:
        if self.profile.fixed_rounds:
            return None
        if self.profile.no_improve_limit is not None:
            return int(self.profile.no_improve_limit)
        if mode == "dual":
            return int(self.settings.iteration.consecutive_no_improve_limit)
        if mode == "mutation":
            return int(self.settings.iteration.mutation_consecutive_no_improve_limit)
        return int(self.settings.iteration.consecutive_no_improve_limit)

    def _budget_exhausted_now(self) -> bool:
        return self._used_tokens() >= int(self.settings.model.max_token_budget)

    def _consider_best(
        self,
        code: str,
        outcome: EvalOutcome,
        metrics: dict[str, Any],
    ) -> None:
        self._best_code = code
        self._best_outcome = outcome
        self._best_metrics = dict(metrics)
        self._best_score = self._score(metrics)
        self._has_tests = self._has_tests or self._executed_tests(metrics) > 0

    def _record_round(
        self,
        round_index: int,
        code: str,
        metrics: dict[str, Any],
        channel: str,
        status: str,
        fail_reason: Optional[str],
        decision: Optional[RoutingDecision],
        token_cost: int = 0,
        raw_response_path: Optional[str] = None,
    ) -> None:
        """写入 RoundRecord（含路由规则、Prompt 模式等可追溯字段）"""
        record = RoundRecord(
            round_index=max(1, int(round_index)),
            config_name=self.config_name,
            sample_id=self.sample.sample_id,
            channel=str(channel),
            test_code=code,
            statement_coverage=float(metrics.get("statement_coverage", 0.0)),
            branch_coverage=float(metrics.get("branch_coverage", 0.0)),
            executable_rate=float(metrics.get("executable_rate", 0.0)),
            mutation_score=float(metrics.get("mutation_score", 0.0)),
            hallucination_rate=float(metrics.get("hallucination_rate", 0.0)),
            token_cost=max(0, int(token_cost)),
            seed=self.seed,
            raw_response_path=raw_response_path,
            status=status,
            fail_reason=fail_reason,
            prompt_mode=self.profile.prompt_mode,
            route_rule=decision.rule if decision is not None else None,
            route_resolution=decision.resolution if decision is not None else None,
            route_rationale=decision.rationale if decision is not None else "",
        )
        self.recorder.append_round(self.run_id, record)
        self._rounds.append(record)
        self._save_state(STAGE_RECORD, status=status, extra={
            "round_index": record.round_index,
            "channel": channel,
            "route_rule": record.route_rule,
        })

    # ========================================================
    # 2.10 指标工具
    # ========================================================
    def _evaluate(self, code: str) -> EvalOutcome:
        return self.evaluator.evaluate(
            self.target_code,
            code,
            mutants=self.mutants,
            seed=self.seed,
            compute_mutation=True,
            line_range=self.method_line_range,
        )

    def _valid_lines(self) -> set[int]:
        """有效行集合；整模块输入时收敛到目标方法行区间"""
        return valid_line_numbers(self.target_code, self.method_line_range)

    @staticmethod
    def _mutant_line(mutant: MutationInfo) -> int:
        """从变异体 location（如 '第12行 if条件'）解析行号"""
        match = re.search(r"第(\d+)行", mutant.location or "")
        return int(match.group(1)) if match else -1

    def _pynguin_target(self) -> tuple[Optional[Path], str]:
        """
        推导 Pynguin 需要的（项目根, 模块限定名）。

        项目根 = 向上回溯到不再含 __init__.py 的目录，
        限定名 = 被测文件相对项目根的路径（去后缀、斜杠转点）。
        click 这类 src 布局会自然停在 src/ 下，无需特判。
        """
        if self.target_file is None:
            return None, ""
        target = self.target_file.resolve()
        project_root = target.parent
        while (project_root / "__init__.py").exists() and project_root.parent != project_root:
            project_root = project_root.parent
        try:
            rel = target.relative_to(project_root).with_suffix("")
        except ValueError:
            return None, ""
        return project_root, ".".join(rel.parts)

    def _metric_with_hr(self, outcome: EvalOutcome, hr: float) -> dict[str, Any]:
        metrics = dict(outcome.metrics)
        metrics["hallucination_rate"] = float(hr)
        return metrics

    def _first_error_code(self, outcome: EvalOutcome) -> Optional[str]:
        for failure in outcome.result.get("failures") or []:
            raw = f"{failure.get('error_type', '')} {failure.get('error_message', '')}"
            return normalize_error_code(raw.strip()).value
        if int(outcome.metrics.get("errors_count", 0)) > 0:
            return "collection_error"
        return None

    @staticmethod
    def _error_codes(result: dict[str, Any]) -> list[str]:
        codes: list[str] = []
        for failure in result.get("failures") or []:
            raw = f"{failure.get('error_type', '')} {failure.get('error_message', '')}"
            code = normalize_error_code(raw.strip()).value
            if code not in codes:
                codes.append(code)
        return codes

    def _zero_metrics(self) -> dict[str, Any]:
        return {
            "statement_coverage": 0.0,
            "branch_coverage": 0.0,
            "executable_rate": 0.0,
            "mutation_score": 0.0,
            "hallucination_rate": 0.0,
            "token_cost": 0,
            "total": 0,
            "passed_count": 0,
            "failed_count": 0,
            "errors_count": 0,
            "xfailed_count": 0,
            "passed": False,
            "valid_oracle": False,
            "killed_count": 0,
            "survived_count": 0,
            "error_mutants_count": 0,
            "total_mutants": 0,
            "full_mutant_count": len(self.mutants),
            "covered_lines": [],
            "uncovered_lines": sorted(self._valid_lines()),
            "total_coverable_lines": len(self._valid_lines()),
            "mutation_sampling_enabled": False,
        }

    # ========================================================
    # 2.11 结果收尾
    # ========================================================
    def _build_completed_result(self) -> PipelineResult:
        if not self._has_tests or self._best_metrics is None:
            status = "failed"
            if self._last_fail_reason:
                reason = self._last_fail_reason
            elif self._filter_emptied:
                reason = "hallucination_filter_removed_all_tests"
            else:
                reason = "no_test_executed"
        else:
            status = "completed"
            reason = None
        return PipelineResult(
            run_id=self.run_id,
            sample_id=self.sample.sample_id,
            config_name=self.config_name,
            status=status,
            fail_reason=reason,
            prompt_mode=self.profile.prompt_mode,
            approx_sota=self.profile.approx_sota,
        )

    def _build_failure_result(self, exc: Exception) -> PipelineResult:
        reason = f"{type(exc).__name__}: {exc}"
        self._record_round(
            round_index=len(self._rounds) + 1,
            code=self._best_code or "",
            metrics=self._best_metrics or self._zero_metrics(),
            channel="error",
            status="failed",
            fail_reason=reason,
            decision=None,
            token_cost=0,
        )
        self._last_fail_reason = reason
        return PipelineResult(
            run_id=self.run_id,
            sample_id=self.sample.sample_id,
            config_name=self.config_name,
            status="failed",
            fail_reason=reason,
            prompt_mode=self.profile.prompt_mode,
            approx_sota=self.profile.approx_sota,
        )

    def _finalize(self, result: PipelineResult) -> None:
        """补齐最终指标并写入 RunRecord / 状态文件 / 完成标记"""
        token_total = int(result.token_usage.get("total_tokens", 0) or 0)
        if self.profile.token_cost_zero:
            token_total = 0

        metrics = dict(self._best_metrics or self._zero_metrics())
        metrics.update(
            {
                "config_name": self.config_name,
                "display_name": self.profile.display_name,
                "mode": self.profile.mode,
                "prompt_mode": self.profile.prompt_mode,
                "approx_sota": self.profile.approx_sota,
                "primary_comparison": self.profile.primary_comparison,
                "source": self.profile.source,
                "seed": self.seed,
                "status": result.status,
                "fail_reason": result.fail_reason,
                "rounds": len(self._rounds),
                "token_cost": token_total,
                "h2_flagged_count": len(self._flagged_ids),
                "route_distribution": self._route_distribution(),
                "route_decisions": list(self._route_decisions),
                "channels": [record.channel for record in self._rounds],
                "execution_rounds": sum(
                    1 for record in self._rounds if record.channel == "execution"
                ),
                "mutation_rounds": sum(
                    1 for record in self._rounds if record.channel == "mutation"
                ),
                "budget_exhausted": self._budget_exhausted,
                "selection_applied": self.profile.enable_joint_selection,
                "metric_scope": "SC/BC/ER/MS/HR 均为 0～1",
                "full_mutant_count": len(self.mutants),
            }
        )
        result.final_metrics = metrics

        run = RunRecord(
            run_id=self.run_id,
            sample=self.sample,
            config_name=self.config_name,
            rounds=list(self._rounds),
            final_metrics=metrics,
            started_at=self._started_at,
            finished_at=datetime.now().isoformat(timespec="seconds"),
            status=result.status,
            approx_sota=self.profile.approx_sota,
            prompt_mode=self.profile.prompt_mode,
            model_name=(
                self.settings.model.model_name if self.profile.source == "llm" else ""
            ),
        )
        self.recorder.save_run_record(
            run, filename=f"samples/{safe_filename(self.sample.sample_id)}.json"
        )
        self.recorder.mark_done(self.run_id, self.sample.sample_id, self.config_name)
        self._stage(STAGE_RECORD, status=result.status)
        self._save_state("done", status=result.status)
        logger.info(
            "流程结束 run=%s sample=%s config=%s status=%s rounds=%s",
            self.run_id, self.sample.sample_id, self.config_name,
            result.status, len(self._rounds),
        )

    def _route_distribution(self) -> dict[str, int]:
        distribution: dict[str, int] = {}
        for decision in self._route_decisions:
            rule = str(decision.get("rule", "unknown"))
            distribution[rule] = distribution.get(rule, 0) + 1
        return distribution

    # ========================================================
    # 2.12 运行态持久化 / LLM 计数
    # ========================================================
    def _stage(self, name: str, status: str = "running", extra: Optional[dict] = None) -> None:
        entry = {
            "stage": name,
            "status": status,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        if extra:
            entry["extra"] = extra
        self._stage_history.append(entry)
        self._save_state(name, status=status, extra=extra)

    def _save_state(
        self,
        stage: str,
        status: str = "running",
        extra: Optional[dict] = None,
    ) -> None:
        """把每个环节的状态写入 states/<sample_id>.json，支持断点追溯"""
        try:
            states_dir = self.recorder.get_run_dir(self.run_id) / "states"
            states_dir.mkdir(parents=True, exist_ok=True)
            path = states_dir / f"{safe_filename(self.sample.sample_id)}.json"
            payload = {
                "run_id": self.run_id,
                "sample_id": self.sample.sample_id,
                "config_name": self.config_name,
                "seed": self.seed,
                "stage": stage,
                "status": status,
                "extra": extra or {},
                "rounds": len(self._rounds),
                "best_metrics": self._best_metrics,
                "best_code": self._best_code,
                "route_decisions": self._route_decisions,
                "pending_flagged": [
                    {"test_id": self._flagged_test_id(item)}
                    for item in self._pending_flagged
                ],
                "token_used": self._used_tokens(),
                "stage_history": self._stage_history,
                # 失败归因必须能按样本查（验收 G 条：任一失败都要有结构化 fail_reason）。
                # 此前只存在于内存/records.jsonl，而后者缺 sample_id，导致事后无法归属。
                "fail_reason": self._last_fail_reason if status in ("failed", "skipped") else None,
                "last_stage": self._stage_history[-1].get("stage") if self._stage_history else stage,
            }
            write_json(path, payload, indent=2)
        except Exception as exc:  # noqa: BLE001 - 状态保存失败不影响主流程
            logger.warning("流程状态保存失败: %s", exc)

    def _build_context(self) -> Optional[FunctionContext]:
        """构建幻觉过滤所需的函数上下文（解析失败时返回 None）"""
        try:
            context = CodeParser(self.target_code).parse()
            extraction = BranchExtractor(self.target_code).extract()
            context.branches = extraction.branches
            context.raises = extraction.raises
            ComplexityCalculator(self.target_code).fill_context(context)
            return context
        except Exception as exc:  # noqa: BLE001
            logger.warning("目标上下文构建失败，过滤/HR 记 0: %s", exc)
            return None

    def _llm_begin(self) -> None:
        if self.llm is not None:
            self.llm.begin_sample(self.sample.sample_id)

    def _llm_end(self) -> dict[str, Any]:
        if self.llm is None:
            return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        try:
            return dict(self.llm.end_sample())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Token 统计失败: %s", exc)
            return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _used_tokens(self) -> int:
        if self.llm is None:
            return 0
        try:
            return int(self.llm.get_sample_tokens().get("total_tokens", 0) or 0)
        except Exception:  # noqa: BLE001
            return 0


__all__ = [
    "Pipeline",
    "PipelineResult",
    "ALL_STAGES",
    "STAGE_INIT",
    "STAGE_FILTER",
    "STAGE_EXECUTE",
    "STAGE_DIAGNOSE",
    "STAGE_ROUTE",
    "STAGE_REFINE",
    "STAGE_FINAL_FILTER",
    "STAGE_SELECT",
    "STAGE_RECORD",
]
