"""
变异反馈生成器（步骤20，模块4收尾）
=====================================
消费步骤19 MutationTester 的存活变异体，调用步骤13 FeedbackBuilder 的
build_mutation_prompt() / build_batch_mutation_prompt() 生成修复反馈。

支持三种输入格式：
1. MutationInfo 对象（步骤18 Mutator 直接产出）
2. dict 列表（步骤19 MutationTester.format_for_feedback 产出）
3. MutationTestSummary 对象（步骤19.run() 直接返回）

受变更8 enable_mutation_feedback 消融开关控制。

模块4（变异反馈模块）至此全部完成：
  步骤18 Mutator         → 变异体生成
  步骤19 MutationTester  → 注入执行 + 杀死判定 + MS计算
  步骤20 MutationFeedbackGenerator → 反馈生成 ← 本模块
"""

import logging
from typing import Any

from config.template_config import get_template_config
from models.result import MutationInfo
from modules.feedback_builder import FeedbackBuilder

logger = logging.getLogger(__name__)


class MutationFeedbackGenerator:
    """
    变异反馈生成器（步骤20）。

    使用示例：

    ```python
    from modules.mutation_feedback import MutationFeedbackGenerator

    # 方式1：完整闭环（生成→测试→反馈 一条龙）
    from modules.mutator import Mutator
    from modules.mutation_tester import MutationTester

    mutator = Mutator()
    mutants = mutator.generate_mutants(target_code)

    tester = MutationTester()
    summary = tester.run(target_code, test_code, mutants)

    gen = MutationFeedbackGenerator()
    batch_prompt = gen.generate_from_test_result(
        summary, target_code, test_code
    )
    # → "变异体 M005 (LCR) 存活：原始代码..."

    # 方式2：直接用 dict 列表（来自 format_for_feedback）
    survived_dicts = tester.format_for_feedback(summary)
    batch_prompt = gen.generate_batch(
        survived_dicts, target_code, test_code
    )

    # 方式3：单个 MutationInfo 对象
    single_prompt = gen.generate_single(
        summary.results[0], target_code, test_code
    )
    ```
    """

    def __init__(
        self,
        enable_mutation: bool | None = None,
        mode: str | None = None,
    ) -> None:
        """
        初始化变异反馈生成器。

        参数:
            enable_mutation: True=启用变异反馈, False=禁用(变更8消融开关),
                None=从 template_config.enable_mutation_feedback 读取（默认）
            mode: 反馈模式 "basic"（基础版精简）/"extended"（扩展版完整模板），
                None=从 template_config.mutation_feedback_mode 读取（默认 extended）
        """
        self.config = get_template_config()
        if enable_mutation is not None:
            self._enabled: bool = enable_mutation
        else:
            self._enabled = self.config.enable_mutation_feedback
        self._fb = FeedbackBuilder()
        # 步骤23：基础版/扩展版双模式（配置开关控制）
        self._mode: str = self._normalize_mode(mode or self.config.mutation_feedback_mode)

    @staticmethod
    def _normalize_mode(mode: str) -> str:
        """校验反馈模式，非法值回退 extended"""
        value = str(mode).strip().lower()
        return value if value in ("basic", "extended") else "extended"

    @property
    def feedback_mode(self) -> str:
        """当前反馈模式：basic / extended"""
        return self._mode

    # --------------------------------------------------------
    # 单变异体反馈
    # --------------------------------------------------------
    def generate_single(
        self,
        mutant: MutationInfo | dict,
        target_code: str,
        test_code: str,
        round_num: int = 1,
    ) -> str:
        """
        为单个存活变异体生成反馈提示词。

        参数:
            mutant: MutationInfo 对象 或 dict（来自步骤19 format_for_feedback）
            target_code: 被测源代码（FeedbackBuilder 需要上下文）
            test_code: 当前测试代码（FeedbackBuilder 需要上下文）
            round_num: 当前反馈轮次

        返回:
            str: 变异修复提示词文本
                若消融开关关闭，返回 ""
        """
        # === 变更8：消融开关关闭 ===
        if not self._enabled:
            logger.info("MutationFeedbackGenerator: enable_mutation_feedback=False，跳过（变更8）")
            return ""

        # === 统一转换为 MutationInfo ===
        if isinstance(mutant, dict):
            mutant = self._dict_to_mutant(mutant)
        elif not isinstance(mutant, MutationInfo):
            raise TypeError(
                f"mutant 必须是 MutationInfo 或 dict，收到 {type(mutant).__name__}"
            )

        try:
            if self._mode == "basic":
                return self._build_basic_single(mutant, target_code, test_code, round_num)
            return self._fb.build_mutation_prompt(
                test_code=test_code,
                target_code=target_code,
                mutation_info=mutant,
                round_num=round_num,
            )
        except RuntimeError as e:
            # FeedbackBuilder 内部开关也关了
            logger.warning("MutationFeedbackGenerator: FeedbackBuilder 开关关闭: %s", e)
            return ""

    # --------------------------------------------------------
    # 批量变异体反馈
    # --------------------------------------------------------
    def generate_batch(
        self,
        mutants: list[MutationInfo | dict],
        target_code: str,
        test_code: str,
        round_num: int = 1,
    ) -> str:
        """
        为多个存活变异体生成批量反馈提示词。

        参数:
            mutants: MutationInfo 对象列表 或 dict 列表
            target_code: 被测源代码
            test_code: 当前测试代码
            round_num: 当前反馈轮次

        返回:
            str: 批量变异修复提示词文本
                若消融开关关闭 或 输入为空，返回 ""
        """
        # === 变更8：消融开关关闭 ===
        if not self._enabled:
            logger.info("MutationFeedbackGenerator: enable_mutation_feedback=False，跳过（变更8）")
            return ""

        # === 统一转换 ===
        mutant_objects = self._normalize_mutants(mutants)
        if not mutant_objects:
            return ""

        try:
            if self._mode == "basic":
                return self._build_basic_batch(mutant_objects, target_code, test_code, round_num)
            return self._fb.build_batch_mutation_prompt(
                test_code=test_code,
                target_code=target_code,
                alive_mutants=mutant_objects,
                round_num=round_num,
            )
        except RuntimeError as e:
            logger.warning("MutationFeedbackGenerator: FeedbackBuilder 开关关闭: %s", e)
            return ""

    # --------------------------------------------------------
    # 直接从 MutationTestSummary 生成（一条龙接口）
    # --------------------------------------------------------
    def generate_from_test_result(
        self,
        mutation_summary: Any,
        target_code: str,
        test_code: str,
        round_num: int = 1,
    ) -> str:
        """
        直接消费步骤19 MutationTester.run() 返回的 MutationTestSummary，
        筛选出存活变异体后生成批量反馈。

        参数:
            mutation_summary: MutationTestSummary 对象（含 results 列表）
            target_code: 被测源代码
            test_code: 当前测试代码
            round_num: 当前反馈轮次

        返回:
            str: 批量变异修复提示词文本（若无可存活变异体则返回 ""）
        """
        # === 变更8 ===
        if not self._enabled:
            return ""

        # 兼容：MutationTestSummary 有 .results 属性；也兼容直接传 list
        if hasattr(mutation_summary, "results"):
            all_results = mutation_summary.results
        elif isinstance(mutation_summary, list):
            all_results = mutation_summary
        else:
            raise TypeError(
                "mutation_summary 必须是 MutationTestSummary 或 list[MutationInfo]"
            )

        # === 筛选存活变异体 ===
        # kill_status 值域："killed" / "alive" / "error"
        # 步骤19 MutationTester 设置的值
        survived: list[MutationInfo] = []
        for m in all_results:
            if isinstance(m, dict):
                if m.get("killed_status") == "alive":
                    survived.append(self._dict_to_mutant(m))
            elif isinstance(m, MutationInfo):
                if m.kill_status == "alive":
                    survived.append(m)

        if not survived:
            logger.info("MutationFeedbackGenerator: 无存活变异体，无需反馈")
            return ""

        # === 生成批量反馈（按当前模式分发：basic / extended） ===
        return self.generate_batch(
            survived, target_code, test_code, round_num=round_num
        )

    # --------------------------------------------------------
    # 步骤23：基础版（basic）精简反馈
    # --------------------------------------------------------
    def _build_basic_single(
        self,
        mutant: MutationInfo,
        target_code: str,
        test_code: str,
        round_num: int,
    ) -> str:
        """基础版单变异体反馈：只给变异差异 + 一条定向指令，不加三层模板。"""
        return (
            f"【变异反馈·基础版】第 {round_num} 轮\n"
            f"存活变异体：{mutant.mutant_id}（{mutant.operator}），位置：{mutant.location}\n"
            f"原始代码：{mutant.original_code}\n"
            f"变异代码：{mutant.mutated_code}\n\n"
            f"被测代码：\n```python\n{target_code}\n```\n\n"
            f"当前测试代码：\n```python\n{test_code}\n```\n\n"
            "请仅针对上述变异位置补充至少一个能区分原始行为与变异行为的 pytest 用例，"
            "只输出新增的测试代码。"
        )

    def _build_basic_batch(
        self,
        mutants: list[MutationInfo],
        target_code: str,
        test_code: str,
        round_num: int,
    ) -> str:
        """基础版批量反馈：列出全部存活变异体差异 + 一条综合指令。"""
        lines: list[str] = [f"【变异反馈·基础版】第 {round_num} 轮", f"存活变异体 {len(mutants)} 个："]
        for m in mutants:
            lines.append(
                f"- {m.mutant_id}（{m.operator}）位置 {m.location}："
                f"{m.original_code} → {m.mutated_code}"
            )
        lines.extend(
            [
                "",
                f"被测代码：\n```python\n{target_code}\n```",
                "",
                f"当前测试代码：\n```python\n{test_code}\n```",
                "",
                "请针对上述变异位置补充能杀死这些变异体的 pytest 用例，只输出新增的测试代码。",
            ]
        )
        return "\n".join(lines)

    # --------------------------------------------------------
    # 内部：输入格式统一化
    # --------------------------------------------------------
    def _normalize_mutants(
        self, mutants: list[MutationInfo | dict]
    ) -> list[MutationInfo]:
        """将 dict 列表 / 混合列表 统一转为 list[MutationInfo]"""
        result: list[MutationInfo] = []
        for m in mutants:
            if isinstance(m, dict):
                result.append(self._dict_to_mutant(m))
            elif isinstance(m, MutationInfo):
                result.append(m)
            else:
                logger.warning(
                    "MutationFeedbackGenerator: 跳过非 MutationInfo/dict 类型: %s",
                    type(m).__name__,
                )
        return result

    @staticmethod
    def _dict_to_mutant(d: dict) -> MutationInfo:
        """
        将步骤19 MutationTester.format_for_feedback() 返回的 dict
        转换为 MutationInfo 对象。

        字段名映射（dict → MutationInfo）：
            "mutant_id"     → mutant_id     (同)
            "operator"      → operator      (同)
            "location"      → location      (同)
            "original_code" → original_code (同)
            "mutated_code"  → mutated_code  (同)
            "killed_status" → kill_status   (dict 键名与模型字段不同)
            （无等价标记）  → is_equivalent = False
        """
        return MutationInfo(
            mutant_id=d.get("mutant_id", "M000"),
            operator=d.get("operator", "UNKNOWN"),
            location=d.get("location", ""),
            original_code=d.get("original_code", ""),
            mutated_code=d.get("mutated_code", ""),
            is_equivalent=False,  # 步骤19 format_for_feedback 不输出等价标记
            kill_status=d.get("killed_status", "alive"),
        )

    # --------------------------------------------------------
    # 运行时开关
    # --------------------------------------------------------
    def set_mode(self, enabled: bool) -> None:
        """运行时切换消融开关"""
        self._enabled = enabled
        logger.info(
            "MutationFeedbackGenerator 消融开关切换为: %s",
            "启用" if enabled else "禁用",
        )

    def set_feedback_mode(self, mode: str) -> None:
        """运行时切换反馈模式：basic / extended（步骤23）"""
        self._mode = self._normalize_mode(mode)
        logger.info("MutationFeedbackGenerator 反馈模式切换为: %s", self._mode)
