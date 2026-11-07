"""
变异反馈闭环（步骤24，B6 基线）
=====================================
单通道闭环：变异体生成 → 变异测试 → 存活变异体反馈 → LLM 修复 → 再测试。

终止条件（步骤24）：
1. 轮次上限：IterationConfig.max_mutation_rounds（默认 3）
2. 杀死率达标：IterationConfig.kill_rate_threshold（默认 0.8）
3. 连续 1 轮无提升：IterationConfig.mutation_consecutive_no_improve_limit（默认 1）
4. 无有效断言集：不可执行 / 过滤失败用例后没有任何通过用例

有效断言集口径（论文 2.3 / 4.3，MuTAP 通行做法）：
- 不可执行（collection error、语法/导入错误、超时）→ 终止，记 invalid_tests；
- 可执行但部分断言失败 → 先用 AST 剔除失败测试函数，仅保留在原程序上通过的
  用例作为有效断言集，再计算 MS 与覆盖率。失败断言在原程序上同样失败，
  若不剔除会把所有变异体虚假"杀死"，使 MS 失真。

最优回退：保存历史最优测试代码与指标，最终返回最优版本。
每轮通过 core/recorder 写入 RoundRecord，作为 B6 基线。
"""

from __future__ import annotations

import ast
from typing import Any, Optional

from core.recorder import Recorder
from core.test_runner import TestRunner
from config.config import get_settings
from models.record import RoundRecord, SampleRecord
from models.result import MutationTestSummary
from modules.executor import CoverageAnalyzer
from modules.llm_client import BaseLLMClient, LLMResponse
from modules.mutation_feedback import MutationFeedbackGenerator
from modules.mutation_tester import MutationTester
from modules.mutator import Mutator
from modules.prompt_builder import PromptBuilder
from utils.helpers import extract_code_block, timestamp
from utils.logger import get_logger

logger = get_logger(__name__)


class MutationLoop:
    """变异反馈闭环（B6 基线）。"""

    def __init__(
        self,
        target_code: str,
        sample: SampleRecord,
        config_name: str = "B6",
        seed: Optional[int] = None,
        recorder: Optional[Recorder] = None,
        llm_client: Optional[BaseLLMClient] = None,
        run_id: Optional[str] = None,
        feedback_mode: Optional[str] = None,
    ):
        """
        参数:
            target_code: 被测源码（方法级）
            sample: 被测样本元数据
            config_name: 实验配置名（B6）
            seed: 随机种子（同时用于变异体抽样）
            recorder: 实验记录器
            llm_client: LLM 客户端
            run_id: 运行标识，默认按「日期_配置名_种子」生成
            feedback_mode: 反馈模式 basic / extended，默认读配置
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
        self.mutator = Mutator()
        self.tester = MutationTester()
        self.feedback_gen = MutationFeedbackGenerator(mode=feedback_mode)
        self.prompt_version = PromptBuilder().get_prompt_version()

        # === 终止参数，全部来自配置 ===
        self.max_rounds = self.settings.iteration.max_mutation_rounds
        self.kill_rate_threshold = self.settings.iteration.kill_rate_threshold
        self.no_improve_limit = self.settings.iteration.mutation_consecutive_no_improve_limit

    # -----------------------------------------------------
    # 主流程
    # -----------------------------------------------------
    def run(self, initial_test_code: str) -> dict:
        """
        执行变异反馈闭环。

        参数:
            initial_test_code: 初始测试代码

        返回:
            dict: 含最优测试代码、最终指标、轮次、状态、Token 用量等
        """
        logger.info(
            "变异闭环开始 run=%s sample=%s max_rounds=%d kill_rate=%.2f prompt_version=%s",
            self.run_id, self.sample.sample_id, self.max_rounds,
            self.kill_rate_threshold, self.prompt_version,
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

        # 变异体只生成一次，各轮复用（抽样在 MutationTester 内按固定种子执行）
        mutants = self.mutator.generate_mutants(self.target_code)
        logger.info("生成变异体 %d 个", len(mutants))

        for round_index in range(1, self.max_rounds + 1):
            rounds_completed = round_index
            tokens_before = int(self.llm.get_sample_tokens().get("total_tokens", 0))

            summary, metrics = self._evaluate_mutation(current_test_code, mutants)
            score = self._score(metrics)

            if score > best_score:
                best_score = score
                best_test_code = current_test_code
                best_metrics = metrics
                no_improve_rounds = 0
                logger.info("第 %d 轮刷新最优指标: %s", round_index, metrics)
            else:
                no_improve_rounds += 1

            round_status = (
                "success" if metrics.get("valid_oracle", False) and summary.killed_count > 0
                else "failed"
            )

            # 无有效断言集：不可执行，或剔除失败用例后没有任何通过用例。
            # B6 只开变异通道，无法修复执行错误，直接终止并保留最优版本。
            if not metrics.get("valid_oracle", False) or metrics.get("executable_rate", 0.0) == 0:
                self._record_round(
                    round_index, current_test_code, metrics, 0,
                    "failed", "no_valid_oracle",
                )
                status = "invalid_tests"
                stopped_reason = "no_valid_oracle"
                logger.warning(
                    "无可用有效断言集（executable_rate=%s, passed=%s/%s），终止变异闭环",
                    metrics.get("executable_rate", 0.0),
                    metrics.get("passed_count", 0),
                    metrics.get("total", 0),
                )
                break

            # 无变异体：直接结束，不再调用 LLM
            if summary.total_mutants == 0:
                self._record_round(round_index, current_test_code, metrics, 0, "failed", None)
                status = "no_mutants"
                stopped_reason = "no_mutants"
                break

            # 杀死率达标（配置为 0~1，MutationTester 输出为百分数）
            if summary.mutation_score >= self.kill_rate_threshold * 100.0:
                self._record_round(round_index, current_test_code, metrics, 0, round_status, None)
                status = "completed"
                stopped_reason = "kill_rate_reached"
                logger.info("杀死率达标（%.2f%% >= %.2f%%），终止",
                            summary.mutation_score, self.kill_rate_threshold * 100)
                break

            # 无存活变异体也视为达标
            if summary.survived_count == 0:
                self._record_round(round_index, current_test_code, metrics, 0, round_status, None)
                status = "completed"
                stopped_reason = "no_survived_mutants"
                break

            # 连续 1 轮无提升终止：先记录本轮评估结果，不再发起修复请求
            if no_improve_rounds >= self.no_improve_limit and round_index >= 2:
                self._record_round(round_index, current_test_code, metrics, 0, "no_improve", None)
                status = "no_improve"
                stopped_reason = "no_improvement"
                logger.info("连续 %d 轮指标无提升，终止变异闭环", no_improve_rounds)
                break

            # === 存活变异体反馈 → LLM 修复 ===
            feedback_text = self.feedback_gen.generate_from_test_result(
                summary, self.target_code, current_test_code, round_num=round_index
            )
            if not feedback_text:
                self._record_round(round_index, current_test_code, metrics, 0, "failed", "no_feedback")
                status = "failed"
                stopped_reason = "no_feedback"
                break

            raw_path: Optional[str] = None
            try:
                response: LLMResponse = self.llm.generate_text(feedback_text)
                raw_path = str(self.recorder.save_raw(
                    self.run_id,
                    f"r{round_index:02d}_mutation_{timestamp()}",
                    response.text,
                ))
                new_test_code = extract_code_block(response.text)
            except Exception as e:
                logger.error("LLM 变异修复调用失败: %s", e)
                self._record_round(
                    round_index, current_test_code, metrics,
                    int(self.llm.get_sample_tokens().get("total_tokens", 0)) - tokens_before,
                    "failed", f"llm_error:{type(e).__name__}",
                )
                status = "failed"
                stopped_reason = "llm_error"
                break

            round_tokens = int(self.llm.get_sample_tokens().get("total_tokens", 0)) - tokens_before
            self._record_round(
                round_index, current_test_code, metrics,
                round_tokens, round_status, raw_path
            )
            current_test_code = new_test_code

        else:
            status = "max_rounds"
            stopped_reason = "max_rounds"

        # === 最优回退：重新评估最优版本 ===
        final_summary, final_metrics = self._evaluate_mutation(best_test_code, mutants)
        final_metrics["killed_count"] = final_summary.killed_count
        final_metrics["total_mutants"] = final_summary.total_mutants
        final_metrics["alive_count"] = final_summary.survived_count

        token_usage = self.llm.end_sample()
        logger.info(
            "变异闭环结束 run=%s status=%s rounds=%d final=%s tokens=%d",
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
            "feedback_mode": self.feedback_gen.feedback_mode,
            # 有效断言集附加信息（RoundRecord 无此字段，单独返回便于论文分析）
            "valid_oracle_ratio": final_metrics.get("valid_oracle_ratio", 0.0),
            "filtered_for_oracle": final_metrics.get("filtered_for_oracle", False),
        }

    # -----------------------------------------------------
    # 内部工具
    # -----------------------------------------------------
    def _evaluate_mutation(self, test_code: str, mutants: list) -> tuple[Any, dict]:
        """
        执行变异测试 + 覆盖率统计，返回 (summary, metrics)。

        MS 口径：只使用在原始程序上通过的用例构成有效断言集。
        若测试可执行但存在失败断言，先用 AST 剔除失败测试函数再跑变异测试，
        避免失败断言把所有变异体虚假杀死；若过滤后无任何通过用例，
        或测试本身不可执行，则判定 valid_oracle=False，MS 记 0。
        """
        executable_rate = 0.0
        statement_coverage = 0.0
        branch_coverage = 0.0
        tests_passed = False
        valid_oracle = False
        filtered_for_oracle = False
        valid_oracle_ratio = 0.0
        total = passed_count = failed_count = errors = 0
        filtered_code = test_code

        try:
            result = self.runner.run_target_code(test_code, self.target_code)
            total = int(result.get("total", 0) or 0)
            passed_count = int(result.get("passed_count", 0) or 0)
            failed_count = int(result.get("failed_count", 0) or 0)
            errors = int(result.get("errors_count", 0) or 0)
            executable_rate = ((total - errors) / total) if total > 0 else 0.0
            tests_passed = bool(result.get("passed", False))

            # 可执行但部分断言失败：剔除失败测试，保留有效断言集
            if failed_count > 0 and executable_rate > 0:
                filtered_code, filtered_for_oracle = self._filter_failed_tests(
                    test_code, result.get("failures", [])
                )

            valid_oracle = (
                passed_count > 0
                and executable_rate > 0
                and (failed_count == 0 or filtered_for_oracle)
            )
            valid_oracle_ratio = (passed_count / total) if total > 0 else 0.0
        except Exception as e:
            logger.warning("变异闭环测试执行统计失败: %s", e)

        if valid_oracle:
            summary = self.tester.run(self.target_code, filtered_code, mutants, seed=self.seed)
            effective_ms = summary.mutation_score
            try:
                cov = self.coverage.analyze(self.target_code, filtered_code)
                statement_coverage = float(cov.line_coverage_rate)
                branch_coverage = float(cov.branch_coverage_rate)
            except Exception as e:
                logger.warning("变异闭环覆盖率分析失败: %s: %s", type(e).__name__, e)
        else:
            # 无有效断言集时不执行变异测试，避免失败用例造成的虚假杀死
            summary = MutationTestSummary(
                total_mutants=0,
                killed_count=0,
                survived_count=0,
                error_count=0,
                mutation_score=0.0,
                results=[],
            )
            effective_ms = 0.0

        logger.info(
            "有效断言集: total=%d passed=%d failed=%d errors=%d filtered=%s valid=%s "
            "valid_oracle_ratio=%.2f MS=%.2f%%",
            total, passed_count, failed_count, errors, filtered_for_oracle,
            valid_oracle, valid_oracle_ratio, effective_ms,
        )

        metrics = {
            "statement_coverage": round(statement_coverage, 4),
            "branch_coverage": round(branch_coverage, 4),
            "executable_rate": round(max(0.0, min(1.0, executable_rate)), 4),
            # RoundRecord 统一使用 0~1 口径，展示时再转百分数
            "mutation_score": round(effective_ms / 100.0, 4),
            "mutation_score_percent": round(effective_ms, 2),
            "tests_passed": tests_passed,
            "total": total,
            "passed_count": passed_count,
            "failed_count": failed_count,
            "errors_count": errors,
            "valid_oracle": valid_oracle,
            "valid_oracle_ratio": round(valid_oracle_ratio, 4),
            "filtered_for_oracle": filtered_for_oracle,
        }
        return summary, metrics

    @staticmethod
    def _filter_failed_tests(test_code: str, failures: list) -> tuple[str, bool]:
        """
        用 AST 剔除失败的自定义测试函数，只保留在原程序上通过的有效断言集。

        参数:
            test_code: 原始测试代码
            failures: TestRunner 的失败详情列表（含 test_name，形如
                "test_xxx.py::test_case"）

        返回:
            (过滤后的测试代码, 是否成功完成过滤)
        """
        try:
            tree = ast.parse(test_code)
        except SyntaxError as e:
            logger.warning("测试代码无法解析，无法过滤失败用例: %s", e)
            return test_code, False

        failed_names: set[str] = set()
        for failure in failures:
            raw_name = str(failure.get("test_name", "") or "")
            if not raw_name:
                continue
            # pytest nodeid: path::test_name 或 path::Class::test_name
            last_part = raw_name.split("::")[-1]
            # 去除参数化后缀 test_x[param]
            failed_names.add(last_part.split("[", 1)[0].strip())

        if not failed_names:
            return test_code, False

        test_nodes = [
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        ]
        failed_nodes = [node for node in test_nodes if node.name in failed_names]
        if not failed_nodes:
            # 失败用例不是顶层 test_* 函数（如类方法），无法安全切分
            return test_code, False

        lines = test_code.splitlines(keepends=True)
        excluded_lines: set[int] = set()
        for node in failed_nodes:
            start = min(
                [node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])]
            )
            end = getattr(node, "end_lineno", node.lineno)
            excluded_lines.update(range(start - 1, end))

        filtered = "".join(
            line for idx, line in enumerate(lines) if idx not in excluded_lines
        )
        return filtered, True

    @staticmethod
    def _score(metrics: dict) -> float:
        """综合评分：MS 权重 0.7 + 覆盖率 0.2 + 可执行率 0.1"""
        return (
            metrics.get("mutation_score", 0.0) * 0.7
            + (metrics.get("statement_coverage", 0.0) + metrics.get("branch_coverage", 0.0)) / 2 * 0.2
            + metrics.get("executable_rate", 0.0) * 0.1
        )

    def _record_round(
        self,
        round_index: int,
        test_code: str,
        metrics: dict,
        token_cost: int,
        status: str,
        raw_path: Optional[str],
    ) -> None:
        """写入一条 RoundRecord（变异通道）"""
        record = RoundRecord(
            round_index=round_index,
            config_name=self.config_name,
            channel="mutation",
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
            fail_reason=None,
        )
        self.recorder.append_round(self.run_id, record)
