"""
阶段三全流程快速验证（步骤 42）
=====================================
完全离线、不调用真实 LLM：
- 用 FakeLLM 实现与 BaseLLMClient 一致的最小接口，返回确定性测试代码并记录 token；
- 用 5 个玩具被测方法 × B1～B8 跑通全流程；
- 断言八组不崩溃、产出 RoundRecord / RunRecord、B1/B2 仅 Prompt 不同、
  B8 轮次与通道多于 B1、B7 标记 approx_sota、断点续跑生效、指标合法；
- 单独验证 Router 的 R1/R2/R3/R4 与 R3 冲突消解两个方向。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, Optional

from config.profiles import PROFILES, get_profile
from core.metrics import generate_mutants
from core.pipeline import Pipeline
from core.recorder import Recorder
from core.router import Router
from models.record import SampleRecord
from models.result import MutationInfo
from modules.llm_client import BaseLLMClient, LLMResponse, TokenUsage


# ============================================================
# 1. 五个玩具被测方法
# ============================================================
TOY_TARGETS: dict[str, str] = {
    "add": (
        "def add(a, b):\n"
        "    if a < 0 and b < 0:\n"
        "        return -(abs(a) + abs(b))\n"
        "    return a + b\n"
    ),
    "divide": (
        "def divide(a, b):\n"
        "    if b == 0:\n"
        "        raise ValueError(\"除数不能为零\")\n"
        "    return a / b\n"
    ),
    "grade": (
        "def grade(score):\n"
        "    if score >= 90:\n"
        "        return \"A\"\n"
        "    if score >= 80:\n"
        "        return \"B\"\n"
        "    if score >= 60:\n"
        "        return \"C\"\n"
        "    return \"F\"\n"
    ),
    "is_even": (
        "def is_even(n):\n"
        "    if n % 2 == 0:\n"
        "        return True\n"
        "    return False\n"
    ),
    "clamp": (
        "def clamp(value, low, high):\n"
        "    if value < low:\n"
        "        return low\n"
        "    if value > high:\n"
        "        return high\n"
        "    return value\n"
    ),
}

# 初始生成：故意保留弱点（add 含失败断言 + H2 待补强；grade 含失败断言）
INITIAL_TESTS: dict[str, str] = {
    "add": (
        "import pytest\n\n"
        "def test_add_wrong():\n"
        "    assert add(2, 3) == 4\n\n"
        "def test_add_tautology():\n"
        "    add(2, 3)\n"
        "    assert True\n"
    ),
    "divide": (
        "import pytest\n\n"
        "def test_divide_normal():\n"
        "    assert divide(6, 2) == 3\n"
    ),
    "grade": (
        "import pytest\n\n"
        "def test_grade_high():\n"
        "    assert grade(95) == \"A\"\n\n"
        "def test_grade_low_expects_d():\n"
        "    assert grade(45) == \"D\"\n"
        "    assert grade(20) == \"F\"\n"
    ),
    "is_even": (
        "import pytest\n\n"
        "def test_is_even_two():\n"
        "    assert is_even(2) is True\n"
    ),
    "clamp": (
        "import pytest\n\n"
        "def test_clamp_inside():\n"
        "    assert clamp(5, 0, 10) == 5\n"
    ),
}

# 精化后：确定性增强版（每个玩具仅一个测试函数，降低离线验证耗时）
IMPROVED_TESTS: dict[str, str] = {
    "add": (
        "import pytest\n\n"
        "def test_add_all():\n"
        "    assert add(2, 3) == 5\n"
        "    assert add(-2, -3) == -5\n"
    ),
    "divide": (
        "import pytest\n\n"
        "def test_divide_all():\n"
        "    assert divide(6, 2) == 3\n"
        "    with pytest.raises(ValueError):\n"
        "        divide(1, 0)\n"
    ),
    "grade": (
        "import pytest\n\n"
        "def test_grade_all():\n"
        "    assert grade(95) == \"A\"\n"
        "    assert grade(85) == \"B\"\n"
        "    assert grade(65) == \"C\"\n"
        "    assert grade(30) == \"F\"\n"
    ),
    "is_even": (
        "import pytest\n\n"
        "def test_is_even_all():\n"
        "    assert is_even(2) is True\n"
        "    assert is_even(3) is False\n"
    ),
    "clamp": (
        "import pytest\n\n"
        "def test_clamp_all():\n"
        "    assert clamp(5, 0, 10) == 5\n"
        "    assert clamp(-1, 0, 10) == 0\n"
        "    assert clamp(11, 0, 10) == 10\n"
    ),
}


# ============================================================
# 2. FakeLLM：与 BaseLLMClient 一致的最小离线实现
# ============================================================
class FakeLLM(BaseLLMClient):
    """确定性离线 LLM：按 Prompt 类型返回初始/增强测试代码，并累计 token"""

    def __init__(
        self,
        initial: dict[str, str],
        improved: dict[str, str],
    ) -> None:
        self._initial = dict(initial)
        self._improved = dict(improved)
        self.prompts: list[str] = []
        self.responses: list[str] = []
        self.calls = 0
        self._sample_id: Optional[str] = None
        self._usage = TokenUsage()
        self._cumulative = TokenUsage()

    @property
    def model_name(self) -> str:
        return "fake-deterministic-offline"

    @property
    def base_url(self) -> str:
        return "fake://offline"

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        name = self._extract_function_name(prompt)
        if "变异体" in prompt:
            code = self._improved.get(name, next(iter(self._improved.values())))
        elif any(
            key in prompt
            for key in ("执行失败", "错误类型", "修复建议", "失败用例", "未能解析")
        ):
            code = self._improved.get(name, next(iter(self._improved.values())))
        else:
            code = self._initial.get(name, next(iter(self._initial.values())))

        prompt_tokens = max(1, len(prompt) // 4)
        completion_tokens = max(1, len(code) // 4)
        usage = TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        )
        self._usage = TokenUsage(
            prompt_tokens=self._usage.prompt_tokens + usage.prompt_tokens,
            completion_tokens=self._usage.completion_tokens + usage.completion_tokens,
            total_tokens=self._usage.total_tokens + usage.total_tokens,
        )
        self._cumulative = TokenUsage(
            prompt_tokens=self._cumulative.prompt_tokens + usage.prompt_tokens,
            completion_tokens=self._cumulative.completion_tokens + usage.completion_tokens,
            total_tokens=self._cumulative.total_tokens + usage.total_tokens,
        )
        self.prompts.append(prompt)
        self.responses.append(code)
        self.calls += 1
        return LLMResponse(text=code, token_usage=usage)

    def generate_stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ):
        response = self.generate_text(prompt, system_prompt, temperature, max_tokens)
        for index in range(0, len(response.text), 200):
            yield response.text[index:index + 200]

    def begin_sample(self, sample_id: str) -> None:
        self._sample_id = sample_id
        self._usage = TokenUsage()

    def end_sample(self) -> dict[str, int]:
        return {
            "sample_id": self._sample_id or "",
            "prompt_tokens": self._usage.prompt_tokens,
            "completion_tokens": self._usage.completion_tokens,
            "total_tokens": self._usage.total_tokens,
        }

    def get_sample_tokens(self) -> dict[str, int]:
        return {
            "prompt_tokens": self._usage.prompt_tokens,
            "completion_tokens": self._usage.completion_tokens,
            "total_tokens": self._usage.total_tokens,
        }

    def get_cumulative_usage(self) -> dict[str, int]:
        return {
            "prompt_tokens": self._cumulative.prompt_tokens,
            "completion_tokens": self._cumulative.completion_tokens,
            "total_tokens": self._cumulative.total_tokens,
        }

    @staticmethod
    def _extract_function_name(prompt: str) -> str:
        match = re.search(r"def\s+(\w+)\s*\(", prompt)
        if match:
            return match.group(1)
        return next(iter(TOY_TARGETS))


# ============================================================
# 3. 测试数据准备
# ============================================================
def make_sample(name: str, target_code: str) -> SampleRecord:
    lines = [line for line in target_code.splitlines() if line.strip()]
    return SampleRecord(
        sample_id=f"toy::{name}",
        project="toy",
        commit="offline",
        file=f"toy_{name}.py",
        method_name=name,
        loc=len(lines),
        cyclomatic_complexity=3,
        complexity_level="low",
        function_type="function",
    )


DATA: dict[str, Any] = {
    "configs": list(PROFILES.keys()),
    "seeds": [42],
    "results": {},
    "records": {},
    "run_dirs": {},
    "llm": {},
    "errors": [],
    "samples": {},
    "targets": TOY_TARGETS,
}


def prepare_runs(runs_dir: Path, force: bool = False) -> None:
    """
    用 5 个玩具 × B1～B8 跑一遍全流程（完全离线）。

    为控制离线验证耗时，这里做三项等价缩减（不改变各配置间的口径一致性）：
    1. 八组共用同一个评估缓存：相同 target/test/种子/变异体池只评估一次；
    2. 每个玩具注入同一个缩减变异体池（取全量首个变异体），八组完全相同；
    3. 仅在本验证中下调精化轮次上限，链路与生产 profile 完全一致。
    """
    recorder = Recorder(runs_dir)
    DATA["recorder"] = recorder
    samples = {name: make_sample(name, code) for name, code in TOY_TARGETS.items()}
    DATA["samples"] = samples

    evaluation_cache: dict[str, Any] = {}

    def _pick_mutants(name: str, code: str) -> list[MutationInfo]:
        """
        每个玩具取一个变异体注入八组配置（八组完全相同）。
        add 取首个（位于初始测试已覆盖行，触发 R3 变异优先）；
        grade 取首个位于第 4 行的变异体（初始有效断言集未覆盖该行，触发 R3 执行优先）。
        """
        all_mutants = generate_mutants(code)
        if name == "grade":
            for mutant in all_mutants:
                if "第4行" in mutant.location:
                    return [mutant]
        return all_mutants[:1]

    mutant_pools: dict[str, list[MutationInfo]] = {
        name: _pick_mutants(name, code) for name, code in TOY_TARGETS.items()
    }
    DATA["mutants"] = mutant_pools

    profile_overrides: dict[str, dict[str, Any]] = {
        "B5": {"max_exec_rounds": 2},
        "B6": {"max_mutation_rounds": 2},
        "B7": {"max_mutation_rounds": 2},
        "B8": {"max_total_rounds": 2},
    }

    for config_name in DATA["configs"]:
        profile = get_profile(config_name)
        if config_name in profile_overrides:
            profile = profile.model_copy(update=profile_overrides[config_name])
        fake = FakeLLM(INITIAL_TESTS, IMPROVED_TESTS)
        DATA["llm"][config_name] = fake
        seed = DATA["seeds"][0]
        run_id = recorder.build_run_id(config_name, seed)
        DATA["run_dirs"][config_name] = recorder.get_run_dir(run_id)
        results = []
        for name, target_code in TOY_TARGETS.items():
            sample = samples[name]
            try:
                pipeline = Pipeline(
                    target_code=target_code,
                    sample=sample,
                    config_name=config_name,
                    seed=seed,
                    recorder=recorder,
                    llm_client=fake,
                    run_id=run_id,
                    force=force,
                    profile=profile,
                    mutants=mutant_pools[name],
                    evaluation_cache=evaluation_cache,
                )
                result = pipeline.run()
                results.append((name, result))
            except Exception as exc:  # noqa: BLE001
                DATA["errors"].append(
                    f"{config_name}/{name}: {type(exc).__name__}: {exc}"
                )
                results.append((name, None))
        DATA["results"][config_name] = results
        DATA["records"][config_name] = recorder.load_round_records(run_id)


# ============================================================
# 4. 断言检查
# ============================================================
def _mutant(mutant_id: str, location: str) -> MutationInfo:
    return MutationInfo(
        mutant_id=mutant_id,
        operator="ROR",
        location=location,
        original_code="a >= b",
        mutated_code="a > b",
    )


def check_router_rules() -> str:
    """R1/R2/R3/R4 及 R3 冲突消解两个方向"""
    router = Router()

    r1 = router.route(
        {"passed": False, "failures": [
            {"test_name": "test_a", "error_type": "SyntaxError", "error_message": "invalid syntax"}
        ]},
        [],
        set(),
    )
    assert (r1.route, r1.rule) == ("execution", "R1"), f"R1 失败: {r1}"

    r2 = router.route(
        {"passed": True, "failures": []},
        [_mutant("M001", "第3行")],
        {3},
    )
    assert (r2.route, r2.rule) == ("mutation", "R2"), f"R2 失败: {r2}"

    # R3 方向一：硬错误与断言失败并存 + 存活变异体 → 默认硬错误优先
    r3_hard = router.route(
        {"passed": False, "failures": [
            {"test_name": "test_a", "error_type": "AssertionError", "error_message": "assert 1 == 2"},
            {"test_name": "test_b", "error_type": "AttributeError", "error_message": "has no attribute 'foo'"},
        ]},
        [_mutant("M002", "第5行")],
        {5},
    )
    assert (r3_hard.route, r3_hard.rule, r3_hard.resolution) == (
        "execution", "R3", "hard_error_first"
    ), f"R3 硬错误优先失败: {r3_hard}"

    # R3 方向二：失败全部 AssertionError + 存活变异体在已覆盖行 → 优先变异
    r3_mut = router.route(
        {"passed": False, "failures": [
            {"test_name": "test_a", "error_type": "AssertionError", "error_message": "assert 1 == 2"}
        ]},
        [_mutant("M003", "第5行")],
        {5},
    )
    assert (r3_mut.route, r3_mut.rule, r3_mut.resolution) == (
        "mutation", "R3", "mutation_preferred"
    ), f"R3 变异优先失败: {r3_mut}"

    # R3 方向三：纯断言失败但变异体不在已覆盖行 → 默认执行优先
    r3_exec = router.route(
        {"passed": False, "failures": [
            {"test_name": "test_a", "error_type": "AssertionError", "error_message": "assert 1 == 2"}
        ]},
        [_mutant("M004", "第9行")],
        {5},
    )
    assert (r3_exec.route, r3_exec.rule, r3_exec.resolution) == (
        "execution", "R3", "execution_first"
    ), f"R3 执行优先失败: {r3_exec}"

    r4_pass = router.route(
        {"passed": True, "failures": []}, [], set()
    )
    assert (r4_pass.route, r4_pass.rule) == ("none", "R4"), f"R4 通过分支失败: {r4_pass}"

    r4_other = router.route(
        {"passed": False, "failures": [
            {"test_name": "test_a", "error_type": "TypeError", "error_message": "unsupported operand"}
        ]},
        [_mutant("M005", "第2行")],
        {2},
    )
    # 2026-11-18 修订：可修复失败（TypeError）兜底走执行反馈，不再直接终止
    assert (r4_other.route, r4_other.rule, r4_other.resolution) == (
        "execution", "R4", "fallback_execution"
    ), f"R4 兜底执行分支失败: {r4_other}"

    r4_no_signal = router.route(
        {"passed": False, "failures": []}, [], set()
    )
    assert (r4_no_signal.route, r4_no_signal.rule, r4_no_signal.resolution) == (
        "none", "R4", "no_signal"
    ), f"R4 无信号分支失败: {r4_no_signal}"

    r4_assert_repair = router.route(
        {"passed": False, "failures": [
            {"test_name": "test_a", "error_type": "AssertionError", "error_message": "assert 1 == 2"}
        ]},
        [],
        set(),
    )
    assert (r4_assert_repair.route, r4_assert_repair.rule, r4_assert_repair.resolution) == (
        "execution", "R4", "assertion_repair"
    ), f"R4 断言修复分支失败: {r4_assert_repair}"

    return "R1/R2/R3(3 方向)/R4 全部通过"


def check_no_crash() -> str:
    assert not DATA["errors"], f"存在流程异常: {DATA['errors']}"
    for config_name in DATA["configs"]:
        results = DATA["results"].get(config_name, [])
        assert len(results) == len(TOY_TARGETS), f"{config_name} 结果数量不足"
        statuses = [result.status if result else "exception" for _, result in results]
        if config_name in ("B3", "B4"):
            assert all(status in ("skipped", "completed", "failed") for status in statuses), (
                f"{config_name} 状态异常: {statuses}"
            )
        else:
            assert all(status == "completed" for status in statuses), (
                f"{config_name} 未正常完成: {statuses}"
            )
    return "8 组配置均跑完且无异常中断"


def check_records() -> str:
    for config_name in DATA["configs"]:
        records = DATA["records"].get(config_name, [])
        assert records, f"{config_name} 未产出 RoundRecord"
        run_dir = DATA["run_dirs"][config_name]
        sample_files = list((run_dir / "samples").glob("*.json"))
        assert len(sample_files) == len(TOY_TARGETS), (
            f"{config_name} RunRecord 数量不足: {len(sample_files)}"
        )
        for sample_file in sample_files:
            payload = json.loads(sample_file.read_text(encoding="utf-8"))
            assert payload.get("config_name") == config_name
            assert payload.get("rounds"), f"{sample_file} 缺少 rounds"
    return "八组均产出 RoundRecord / RunRecord"


def check_b1_b2_prompt_only() -> str:
    b1_records = DATA["records"]["B1"]
    b2_records = DATA["records"]["B2"]
    assert len(b1_records) == len(b2_records), "B1/B2 执行轮次不同"

    b1_modes = {result.final_metrics.get("prompt_mode") for _, result in DATA["results"]["B1"]}
    b2_modes = {result.final_metrics.get("prompt_mode") for _, result in DATA["results"]["B2"]}
    assert b1_modes == {"zero_shot"}, f"B1 prompt_mode 异常: {b1_modes}"
    assert b2_modes == {"cot"}, f"B2 prompt_mode 异常: {b2_modes}"

    b1_prompts = DATA["llm"]["B1"].prompts
    b2_prompts = DATA["llm"]["B2"].prompts
    assert b1_prompts and b2_prompts, "B1/B2 未记录 Prompt"
    assert not any("思维链" in prompt for prompt in b1_prompts), "B1 不应包含 CoT 引导"
    assert any("思维链" in prompt for prompt in b2_prompts), "B2 缺少 CoT 引导"
    return "B1/B2 仅 Prompt 模式不同，执行轮次一致"


def check_b8_more_than_b1() -> str:
    b1_total = len(DATA["records"]["B1"])
    b8_records = DATA["records"]["B8"]
    b8_total = len(b8_records)
    assert b8_total >= b1_total + 5, f"B8 轮次不够多: B1={b1_total} B8={b8_total}"
    channels = {record.channel for record in b8_records}
    assert len(channels) >= 2, f"B8 通道不足: {channels}"
    assert {"execution", "mutation"} <= channels, f"B8 未覆盖双通道: {channels}"
    return f"B8 轮次={b8_total}（B1={b1_total}），通道={sorted(channels)}"


def check_h2_feedback_flow() -> str:
    header = get_profile("B8").h2_reinforce_header
    prompts = DATA["llm"]["B8"].prompts
    assert any("待补强" in prompt for prompt in prompts), "H2 待补强标记未回流到 B8 变异 Prompt"
    assert header, "B8 缺少 H2 回流标题配置"
    return "H2 待补强标记已回流到 B8 变异精化"


def check_b7_approx_sota() -> str:
    for name, result in DATA["results"]["B7"]:
        assert result is not None
        assert result.final_metrics.get("approx_sota") is True, f"B7/{name} 缺少 approx_sota"
        assert result.approx_sota is True
    run_dir = DATA["run_dirs"]["B7"]
    for sample_file in (run_dir / "samples").glob("*.json"):
        payload = json.loads(sample_file.read_text(encoding="utf-8"))
        assert payload.get("approx_sota") is True, f"{sample_file} RunRecord 缺少 approx_sota"
    prompts = DATA["llm"]["B7"].prompts
    assert any("MuTAP 式近似" in prompt for prompt in prompts), "B7 缺少 MuTAP 近似 Prompt"
    return "B7 approx_sota=True 且 Prompt 标注近似实现"


def check_resume() -> str:
    recorder: Recorder = DATA["recorder"]
    sample = DATA["samples"]["add"]
    seed = DATA["seeds"][0]
    run_id = recorder.build_run_id("B1", seed)
    assert recorder.is_done(run_id, sample.sample_id, "B1"), "B1 首次运行未标记完成"

    pipeline = Pipeline(
        target_code=TOY_TARGETS["add"],
        sample=sample,
        config_name="B1",
        seed=seed,
        recorder=recorder,
        llm_client=FakeLLM(INITIAL_TESTS, IMPROVED_TESTS),
        run_id=run_id,
    )
    result = pipeline.run()
    assert result.already_done is True, "断点续跑未识别已完成任务"
    assert result.rounds == 0, "断点续跑不应产生新轮次"
    return "同一任务第二次运行被识别为已完成"


def check_metric_ranges() -> str:
    checked = 0
    for config_name in DATA["configs"]:
        for name, result in DATA["results"][config_name]:
            assert result is not None, f"{config_name}/{name} 无结果"
            metrics = result.final_metrics
            for key in ("statement_coverage", "branch_coverage", "executable_rate",
                        "mutation_score", "hallucination_rate"):
                value = float(metrics.get(key, 0.0))
                assert 0.0 <= value <= 1.0, f"{config_name}/{name} {key}={value} 越界"
            assert int(metrics.get("token_cost", 0)) >= 0
            checked += 1
    return f"{checked} 条结果指标均落在 0～1"


# ============================================================
# 5. 主入口
# ============================================================
def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def run_check(name: str, func) -> None:
        try:
            detail = func()
            results.append((name, True, detail))
            print(f"[PASS] {name}: {detail}")
        except Exception as exc:  # noqa: BLE001
            results.append((name, False, f"{type(exc).__name__}: {exc}"))
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
            traceback.print_exc()

    with tempfile.TemporaryDirectory(prefix="verify_phase3_") as tmp:
        try:
            prepare_runs(Path(tmp))
            prepared = True
        except Exception as exc:  # noqa: BLE001
            prepared = False
            DATA["errors"].append(f"prepare: {type(exc).__name__}: {exc}")
            print(f"[FAIL] 全流程准备失败: {type(exc).__name__}: {exc}")
            traceback.print_exc()

        if prepared:
            run_check("路由规则 R1～R4", check_router_rules)
            run_check("八组流程不崩溃", check_no_crash)
            run_check("记录完整性", check_records)
            run_check("B1/B2 仅 Prompt 差异", check_b1_b2_prompt_only)
            run_check("B8 轮次/通道多于 B1", check_b8_more_than_b1)
            run_check("H2 标记回流", check_h2_feedback_flow)
            run_check("B7 approx_sota", check_b7_approx_sota)
            run_check("断点续跑", check_resume)
            run_check("指标合法区间", check_metric_ranges)
        else:
            run_check("路由规则 R1～R4", check_router_rules)

    passed = sum(1 for _, ok, _ in results if ok)
    failed = len(results) - passed
    print("\n" + "=" * 60)
    print(f"阶段三验证汇总: PASS={passed} FAIL={failed}")
    print("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
