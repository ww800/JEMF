"""
执行反馈闭环（步骤18/19，B5 基线）
=====================================
单通道闭环：执行 → 解析错误码 → 构建修复提示 → LLM 修复 → 再执行。

三重终止条件（步骤18）：
1. 轮次上限：IterationConfig.max_exec_rounds（默认 5）
2. Token 预算：ModelConfig.max_token_budget（默认 8000，跨轮累计）
3. 连续无提升：IterationConfig.consecutive_no_improve_limit（默认 2 轮）

最优回退（步骤19）：每轮保存历史最优测试代码与指标，
最终返回最优版本而不是最后一轮版本。

每轮通过 core/recorder 写入 RoundRecord，支持实验落盘与断点续跑。
本模块只开执行反馈通道，不启用变异反馈，作为 B5 基线。
"""

from __future__ import annotations

from typing import Any, Optional

from core.recorder import Recorder
from core.test_runner import TestRunner
from config.config import get_settings
from models.record import RoundRecord, SampleRecord
from modules.executor import CoverageAnalyzer, ExecutionFeedbackGenerator
from modules.llm_client import BaseLLMClient, LLMResponse
from modules.prompt_builder import PromptBuilder
from utils.helpers import extract_code_block, timestamp
from utils.logger import get_logger

logger = get_logger(__name__)


class ExecutionLoop:
    """执行反馈闭环（B5 基线）。"""

    def __init__(
        self,
        target_code: str,
        sample: SampleRecord,
        config_name: str = "B5",
        seed: Optional[int] = None,
        recorder: Optional[Recorder] = None,
        llm_client: Optional[BaseLLMClient] = None,
        run_id: Optional[str] = None,
    ):
        """
        参数:
            target_code: 被测源码（方法级）
            sample: 被测样本元数据
            config_name: 实验配置名（B5）
            seed: 随机种子，默认取 IterationConfig.random_seeds[0]
            recorder: 实验记录器，默认新建 Recorder()
            llm_client: LLM 客户端，默认 get_llm_client()
            run_id: 运行标识，默认按「日期_配置名_种子」生成
        """
        self.settings = get_settings()
        self.target_code = target_code.strip()
        self.sample = sample
        self.config_name = config_name
        self.seed = seed if seed is not None else self.settings.iteration.random_seeds[0]
        self.recorder = recorder or Recorder()
        self.run_id = run_id or self.recorder.build_run_id(config_name, self.seed)
        self.recorder.ensure_run(self.run_id)

        if llm_client is None:
            from modules.llm_client import get_llm_client
            llm_client = get_llm_client()
        self.llm = llm_client

        self.runner = TestRunner()
        self.coverage = CoverageAnalyzer()
        self.feedback_gen = ExecutionFeedbackGenerator()
        self.prompt_version = PromptBuilder().get_prompt_version()

        # === 三重终止参数，全部来自配置 ===
        self.max_rounds = self.settings.iteration.max_exec_rounds
        self.token_budget = self.settings.model.max_token_budget
        self.no_improve_limit = self.settings.iteration.consecutive_no_improve_limit

    # -----------------------------------------------------
    # 主流程
    # -----------------------------------------------------
    def run(self, initial_test_code: str) -> dict:
        """
        执行完整闭环。

        参数:
            initial_test_code: 初始测试代码

        返回:
            dict: {
                run_id, sample_id, config_name, best_test_code, best_metrics,
                final_metrics, rounds, status, stopped_reason, token_usage, prompt_version
            }
        """
        logger.info(
            "执行闭环开始 run=%s sample=%s max_rounds=%d token_budget=%d prompt_version=%s",
            self.run_id, self.sample.sample_id, self.max_rounds,
            self.token_budget, self.prompt_version,
        )
        self.llm.begin_sample(self.sample.sample_id)

        current_test_code = initial_test_code.strip()
        best_test_code = current_test_code
        best_metrics: dict[str, Any] = {}
        best_score = -1.0
        no_improve_rounds = 0
        rounds_completed = 0
        status = "running"
        stopped_reason = "max_rounds"

        for round_index in range(1, self.max_rounds + 1):
            rounds_completed = round_index

            # 预算检查：进入新一轮前若已超支，直接终止
            used_tokens = self._used_tokens()
            if used_tokens >= self.token_budget:
                status = "budget_exhausted"
                stopped_reason = "token_budget"
                logger.warning("Token 预算耗尽（%d/%d），终止闭环", used_tokens, self.token_budget)
                break

            tokens_before = used_tokens
            result, metrics = self._evaluate(current_test_code)
            score = self._score(metrics)

            # 最优回退：每轮保存历史最优版本
            if score > best_score:
                best_score = score
                best_test_code = current_test_code
                best_metrics = metrics
                no_improve_rounds = 0
                logger.info("第 %d 轮刷新最优指标: %s", round_index, metrics)
            else:
                no_improve_rounds += 1

            passed = bool(result.get("passed", False))
            fail_reason = self._first_error_code(result) if not passed else None
            round_status = "success" if passed else self._status_from_result(result)
            raw_path: Optional[str] = None

            # 已通过则无需再修复，记录本轮后结束
            if passed:
                self._record_round(
                    round_index, current_test_code, metrics, 0, round_status, None, raw_path
                )
                status = "completed"
                stopped_reason = "tests_passed"
                break

            # 连续无提升终止：先记录本轮评估结果，不再发起下一轮修复请求
            if no_improve_rounds >= self.no_improve_limit and round_index >= 2:
                self._record_round(
                    round_index, current_test_code, metrics, 0,
                    "no_improve", fail_reason, None
                )
                status = "no_improve"
                stopped_reason = "no_improvement"
                logger.info("连续 %d 轮指标无提升，终止闭环", no_improve_rounds)
                break

            # === 构建反馈 → LLM 修复 ===
            feedback_text = self._build_feedback(result, current_test_code, round_index)
            if not feedback_text:
                self._record_round(
                    round_index, current_test_code, metrics,
                    self._used_tokens() - tokens_before, "failed", "no_feedback", raw_path
                )
                status = "failed"
                stopped_reason = "no_feedback"
                break

            try:
                response: LLMResponse = self.llm.generate_text(feedback_text)
            except Exception as e:
                logger.error("LLM 修复调用失败: %s", e)
                self._record_round(
                    round_index, current_test_code, metrics,
                    self._used_tokens() - tokens_before, "failed",
                    f"llm_error:{type(e).__name__}", raw_path
                )
                status = "failed"
                stopped_reason = "llm_error"
                break

            raw_path = str(self.recorder.save_raw(
                self.run_id,
                f"r{round_index:02d}_execution_{timestamp()}",
                response.text,
            ))
            new_test_code = extract_code_block(response.text)
            round_tokens = self._used_tokens() - tokens_before

            self._record_round(
                round_index, current_test_code, metrics,
                round_tokens, round_status, fail_reason, raw_path
            )

            # 预算检查：本次修复调用后已超支，下一轮不再发起请求
            if self._used_tokens() >= self.token_budget:
                current_test_code = new_test_code
                status = "budget_exhausted"
                stopped_reason = "token_budget"
                logger.warning("Token 预算耗尽（%d/%d），终止闭环", self._used_tokens(), self.token_budget)
                break

            current_test_code = new_test_code

        else:
            # 正常跑满 max_rounds
            status = "max_rounds"
            stopped_reason = "max_rounds"

        # === 最优回退：重新评估最优版本，作为最终结果 ===
        _, final_metrics = self._evaluate(best_test_code)
        final_metrics["mutation_score"] = 0.0  # 执行通道不计算 MS，由调用方按需评估

        token_usage = self.llm.end_sample()
        logger.info(
            "执行闭环结束 run=%s status=%s rounds=%d final=%s tokens=%d",
            self.run_id, status, rounds_completed, final_metrics, token_usage["total_tokens"],
        )

        return {
            "run_id": self.run_id,
            "sample_id": self.sample.sample_id,
            "config_name": self.config_name,
            "best_test_code": best_test_code,
            "best_metrics": best_metrics,
            "final_metrics": final_metrics,
            "rounds": rounds_completed,
            "status": status,
            "stopped_reason": stopped_reason,
            "token_usage": token_usage,
            "prompt_version": self.prompt_version,
        }

    # -----------------------------------------------------
    # 内部工具
    # -----------------------------------------------------
    def _used_tokens(self) -> int:
        """当前样本已累计消耗的 token 总数（用于预算判断）"""
        return int(self.llm.get_sample_tokens().get("total_tokens", 0))

    def _evaluate(self, test_code: str) -> tuple[dict, dict]:
        """
        执行测试并计算指标。

        返回:
            (pytest 结果 dict, metrics dict)
        """
        result = self.runner.run_target_code(test_code, self.target_code)

        total = int(result.get("total", 0) or 0)
        errors = int(result.get("errors_count", 0) or 0)
        executable_rate = ((total - errors) / total) if total > 0 else 0.0

        statement_coverage = 0.0
        branch_coverage = 0.0
        try:
            cov = self.coverage.analyze(self.target_code, test_code)
            statement_coverage = float(cov.line_coverage_rate)
            branch_coverage = float(cov.branch_coverage_rate)
        except Exception as e:
            logger.warning("覆盖率分析失败: %s: %s", type(e).__name__, e)

        metrics = {
            "statement_coverage": round(statement_coverage, 4),
            "branch_coverage": round(branch_coverage, 4),
            "executable_rate": round(max(0.0, min(1.0, executable_rate)), 4),
            "mutation_score": 0.0,
            "passed": bool(result.get("passed", False)),
        }
        return result, metrics

    @staticmethod
    def _score(metrics: dict) -> float:
        """综合评分：语句/分支/可执行三项等权（仅用于最优回退与提升判断）"""
        return (
            metrics.get("statement_coverage", 0.0)
            + metrics.get("branch_coverage", 0.0)
            + metrics.get("executable_rate", 0.0)
        ) / 3.0

    def _build_feedback(self, result: dict, test_code: str, round_index: int) -> str:
        """根据执行结果构建修复提示（复用步骤15/16 链路）"""
        failures = result.get("failures") or []
        if failures:
            feedbacks = self.feedback_gen.generate_batch(
                failures, self.target_code, test_code, round_num=round_index
            )
            return "\n\n".join(f.feedback_text for f in feedbacks)

        # 收集阶段报错时 failures 为空，用输出文本兜底
        error_message = (
            result.get("raw_stderr") or result.get("raw_output") or "pytest 执行失败"
        )
        feedbacks = self.feedback_gen.generate_batch(
            [{
                "error_type": "Unknown",
                "error_message": error_message[:2000],
                "test_name": "collection",
                "traceback_snippet": error_message[-2000:],
            }],
            self.target_code,
            test_code,
            round_num=round_index,
        )
        return "\n\n".join(f.feedback_text for f in feedbacks) if feedbacks else ""

    def _record_round(
        self,
        round_index: int,
        test_code: str,
        metrics: dict,
        token_cost: int,
        status: str,
        fail_reason: Optional[str],
        raw_path: Optional[str],
    ) -> None:
        """写入一条 RoundRecord（执行通道）"""
        record = RoundRecord(
            round_index=round_index,
            config_name=self.config_name,
            channel="execution",
            test_code=test_code,
            statement_coverage=metrics.get("statement_coverage", 0.0),
            branch_coverage=metrics.get("branch_coverage", 0.0),
            executable_rate=metrics.get("executable_rate", 0.0),
            mutation_score=metrics.get("mutation_score", 0.0),
            hallucination_rate=0.0,
            token_cost=max(0, int(token_cost)),
            seed=self.seed,
            raw_response_path=raw_path,
            status=status,
            fail_reason=fail_reason,
        )
        self.recorder.append_round(self.run_id, record)

    @staticmethod
    def _first_error_code(result: dict) -> Optional[str]:
        """提取第一条失败的错误码（供 fail_reason 使用）"""
        failures = result.get("failures") or []
        if not failures:
            return "E999"
        try:
            from modules.error_parser import ErrorParser
            parsed = ErrorParser.parse(failures[0])
            return parsed.error_code
        except Exception:
            return None

    @staticmethod
    def _status_from_result(result: dict) -> str:
        """根据 pytest 返回码判定轮次状态"""
        code = int(result.get("return_code", -1) or 0)
        stderr = str(result.get("raw_stderr", ""))
        if code == -1 or "超时" in stderr or "timeout" in stderr.lower():
            return "timeout"
        return "failed"
