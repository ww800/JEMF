#!/usr/bin/env python3
"""
模块 5（幻觉过滤）+ 模块 6（联合筛选）离线验收脚本
=====================================================
覆盖实验步骤 25～32，全部离线执行（不调用 LLM、不依赖网络、不运行 pytest）。

运行方式：
    cd llm_test_gen
    python -m scripts.verify_modules_5_6

退出码：全部通过为 0；任一失败为非 0。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.config import FilterConfig, SelectionConfig, get_settings
from models.context import FunctionContext
from modules.branch_extractor import BranchExtractor
from modules.code_parser import CodeParser
from modules.hallucination_filter import (
    RULE1,
    RULE2,
    RULE3,
    RULE4,
    RULE5,
    RULE6,
    HallucinationFilter,
)
from modules.selector import CandidateTest, JointSelector, compare

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    """执行单项检查并记录结果"""
    try:
        detail = fn() or ""
        RESULTS.append((name, True, detail))
        print(f"[PASS] {name} {detail}")
    except Exception as exc:  # noqa: BLE001 - 验收脚本需要捕获全部失败
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} {type(exc).__name__}: {exc}")


# ============================================================
# 公共构造
# ============================================================
TARGET_ADD = "def add(a, b):\n    return a + b\n"

TARGET_DIVIDE = '''
def divide(a, b):
    if b == 0:
        raise ValueError("b must not be zero")
    return a / b
'''


def build_context(source: str) -> FunctionContext:
    """构造填满步骤9+步骤10信息的 FunctionContext"""
    ctx = CodeParser(source).parse()
    ctx.raises = BranchExtractor(source).extract().raises
    return ctx


def run_filter(
    target_source: str,
    test_code: str,
    config: FilterConfig | None = None,
):
    """便捷执行一次过滤"""
    filt = HallucinationFilter(config or FilterConfig())
    return filt.apply(build_context(target_source), test_code, target_code=target_source)


def removed_rules(result) -> dict[str, list[str]]:
    """把剔除记录整理为 test_id -> rules"""
    return {item.test.test_id: item.rules for item in result.removed}


def flagged_rules(result) -> dict[str, list[str]]:
    """把待补强记录整理为 test_id -> rules"""
    return {item.test.test_id: item.rules for item in result.flagged}


# ============================================================
# 1. 规则1：调用不存在的函数 → H1
# ============================================================
def case_rule1_unknown_symbol() -> str:
    code = '''
def test_unknown_symbol():
    assert fake_function(add(1, 2)) == 3
'''
    result = run_filter(TARGET_ADD, code)
    assert result.stats.rule1_identifier_existence == 1, result.stats
    assert result.stats.h1_family == 1, "H1 家族应合计为 1"
    rules = removed_rules(result)
    assert rules.get("test_unknown_symbol") == [RULE1], rules

    # 规则1 独立开关：关闭后同一样本不再判 H1
    disabled = run_filter(TARGET_ADD, code, FilterConfig(rule1_enabled=False))
    assert "test_unknown_symbol" in [t.test_id for t in disabled.kept_tests]
    assert disabled.stats.rule1_identifier_existence == 0
    return "(未知函数判 H1；规则1 开关可独立关闭)"


# ============================================================
# 2. 规则1 保守性：getattr 动态访问不判幻觉
# ============================================================
def case_rule1_getattr_conservative() -> str:
    code = '''
def test_dynamic_attribute():
    name = "sqrt"
    method = getattr(__import__("math"), name)
    assert method(4) == 2
    assert add(1, 2) == 3
'''
    result = run_filter(TARGET_ADD, code)
    assert not result.removed, f"动态访问不应被剔除: {result.removed}"
    assert not result.flagged, f"正常断言不应被标记: {result.flagged}"
    assert "test_dynamic_attribute" in [t.test_id for t in result.kept_tests]
    return "(getattr/__import__ 动态访问降级为未知，不计入幻觉)"


# ============================================================
# 3. 规则2：恒真/空断言 → H2 待补强且未删除
# ============================================================
def case_rule2_trivial_assertions() -> str:
    code = '''
def test_true():
    add(1, 2)
    assert True

def test_equal():
    assert add(1, 2) == 3
    assert 1 == 1

def test_empty():
    add(1, 2)
'''
    result = run_filter(TARGET_ADD, code)
    flagged = flagged_rules(result)
    assert flagged.get("test_true") == [RULE2], flagged
    assert flagged.get("test_equal") == [RULE2], flagged
    assert flagged.get("test_empty") == [RULE2], flagged
    assert result.stats.rule2_assertion_validity == 3
    # H2 不硬剔除：全部保留
    assert not result.removed, f"H2 不应删除用例: {result.removed}"
    assert len(result.kept_tests) == 3
    assert result.stats.flagged_count == 3
    return "(恒真断言/空断言均判 H2 待补强，保留未删除)"


# ============================================================
# 4. 规则2 反例：正常断言不误杀
# ============================================================
def case_rule2_valid_assertion() -> str:
    code = '''
def test_valid():
    assert add(2, 3) == 5
'''
    result = run_filter(TARGET_ADD, code)
    assert not result.removed and not result.flagged
    assert [t.test_id for t in result.kept_tests] == ["test_valid"]
    assert result.stats.rule2_assertion_validity == 0
    return "(assert add(2,3) == 5 正常，不误杀)"


# ============================================================
# 5. 规则3：仅字面量不同 → 哈希相同，合并保留首条
# ============================================================
def case_rule3_duplicate() -> str:
    code = '''
def test_add_a():
    assert add(2, 3) == 5

def test_add_b():
    assert add(4, 5) == 9
'''
    result = run_filter(TARGET_ADD, code)
    rules = removed_rules(result)
    assert rules.get("test_add_b") == [RULE3], rules
    assert "test_add_b" not in rules or RULE1 not in rules["test_add_b"], "重复用例不应误判 H1"
    assert [t.test_id for t in result.kept_tests] == ["test_add_a"]
    assert result.stats.rule3_case_redundancy == 1
    assert "test_add_a" in result.kept_code
    assert "test_add_b" not in result.kept_code
    return "(归一化哈希相同 → 合并保留首条，其余标记 H3)"


# ============================================================
# 6. 规则5：异常类型错配
# ============================================================
def case_rule5_exception_mismatch() -> str:
    code = '''
import pytest

def test_wrong_exception():
    with pytest.raises(TypeError):
        divide(1, 0)
'''
    result = run_filter(TARGET_DIVIDE, code)
    flagged = flagged_rules(result)
    assert flagged.get("test_wrong_exception") == [RULE5], flagged
    assert result.stats.rule5_exception_mismatch == 1
    assert result.stats.rule2_assertion_validity == 0, "pytest.raises 不应被判为空断言"
    assert "test_wrong_exception" in [t.test_id for t in result.kept_tests]
    return "(被测代码抛 ValueError，测试期望 TypeError → 规则5 打标)"


# ============================================================
# 7. 规则4：导入被测代码未声明的第三方包
# ============================================================
def case_rule4_illegal_import() -> str:
    code = '''
import totally_unknown_lib_xyz

def test_illegal_import():
    assert add(1, 2) == 3
'''
    result = run_filter(TARGET_ADD, code)
    rules = removed_rules(result)
    assert rules.get("test_illegal_import") == [RULE4], rules
    assert result.stats.rule4_illegal_import == 1
    assert result.stats.h1_family == 1
    return "(未安装/非标准库/未被测依赖的 import → 规则4 H1 硬剔除)"


# ============================================================
# 8. 规则6：硬编码不存在的文件路径
# ============================================================
def case_rule6_fictional_resource() -> str:
    code = '''
def test_missing_file():
    path = "/tmp/llm_test_gen_definitely_missing_20261107.csv"
    assert add(len(path), 1) > 0

def test_local_url():
    url = "http://localhost:8080/api"
    assert add(len(url), 1) > 0
'''
    result = run_filter(TARGET_ADD, code)
    rules = removed_rules(result)
    assert rules.get("test_missing_file") == [RULE6], rules
    assert result.stats.rule6_fictional_resource == 1, "localhost URL 应放行"
    assert "test_local_url" in [t.test_id for t in result.kept_tests]
    return "(不存在的硬编码路径判规则6；localhost URL 按策略放行)"


# ============================================================
# 9. H4：测试体完全不调用被测方法
# ============================================================
def case_h4_unreachable() -> str:
    code = '''
def test_unreachable():
    assert 1 + 1 == 2
'''
    result = run_filter(TARGET_ADD, code)
    rules = removed_rules(result)
    assert rules.get("test_unreachable") == ["H4"], rules
    assert result.stats.h4_unreachable == 1
    return "(测试体未调用被测方法 → H4 硬剔除)"


# ============================================================
# 10. 编排顺序：同时命中 H1 与 H3 必须按 H1 硬剔除
# ============================================================
def case_apply_order() -> str:
    code = '''
def test_h1_dup_a():
    assert fake_symbol(add(1, 2)) == 1

def test_h1_dup_b():
    assert fake_symbol(add(2, 3)) == 2
'''
    result = run_filter(TARGET_ADD, code)
    rules = removed_rules(result)
    assert rules.get("test_h1_dup_a") == [RULE1], rules
    assert rules.get("test_h1_dup_b") == [RULE1], rules
    assert result.stats.rule3_case_redundancy == 0, "H1 先执行，重复测试不应进入 H3 阶段"
    assert result.apply_order == ["H1", "H4", "H3", "H2"]
    return "(H1 → H4 → H3 → H2 顺序生效：H1 命中即剔除，不进入 H3)"


# ============================================================
# 11. 统计：六类规则计数与 hallucination_rate
# ============================================================
def case_stats() -> str:
    code = '''
import pytest

def test_ok():
    assert divide(4, 2) == 2.0

def test_duplicate():
    assert divide(6, 2) == 3.0

def test_bad_symbol():
    assert fake_fn(divide(1, 2)) == 1

def test_trivial():
    divide(1, 2)
    assert True

def test_unreachable():
    assert 1 + 1 == 2

def test_wrong_exception():
    with pytest.raises(TypeError):
        divide(1, 0)
'''
    result = run_filter(TARGET_DIVIDE, code)
    stats = result.stats
    assert stats.total_tests == 6, stats.total_tests
    assert stats.rule1_identifier_existence == 1
    assert stats.rule2_assertion_validity == 1
    assert stats.rule3_case_redundancy == 1
    assert stats.rule4_illegal_import == 0
    assert stats.rule5_exception_mismatch == 1
    assert stats.rule6_fictional_resource == 0
    assert stats.h1_family == 1
    assert stats.h2_family == 2
    assert stats.h4_unreachable == 1
    assert stats.kept_count == 3
    assert stats.removed_count == 3
    assert stats.flagged_count == 2
    assert stats.hallucinated_tests == 5
    assert stats.hallucination_rate == round(5 / 6, 6), stats.hallucination_rate
    assert result.hallucination_rate == stats.hallucination_rate

    expected_ratio = round(1 / 6, 6)
    assert stats.rule_ratios[RULE1] == expected_ratio, stats.rule_ratios

    expected_savings = round(1 - stats.cost_after / stats.cost_before, 6)
    assert result.savings_rate == expected_savings, (result.savings_rate, expected_savings)

    # 无数据时节约率为 None 而不是 0
    empty = HallucinationFilter(FilterConfig()).apply(build_context(TARGET_ADD), "")
    assert empty.savings_rate is None, "空输入时 savings_rate 应为 None"
    return "(六类计数、H1/H2 家族、HR、ρ 与空数据 None 口径一致)"


# ============================================================
# 12. 贪心：边际收益最大原则
# ============================================================
def _case12_candidates() -> list[CandidateTest]:
    return [
        CandidateTest(test_id="t1", covered_lines={1, 2}, killed_mutants={"m1"}, token_cost=100),
        CandidateTest(test_id="t2", covered_lines={1}, killed_mutants={"m2", "m3"}, token_cost=100),
        CandidateTest(test_id="t3", covered_lines={3, 4}, killed_mutants={"m1"}, token_cost=100),
        CandidateTest(test_id="t4", covered_lines={4}, killed_mutants={"m2"}, token_cost=100),
    ]


def case_greedy_marginal_gain() -> str:
    selector = JointSelector(alpha=0.4, beta=0.1, budget_tokens=8000, max_tests=30)
    result = selector.select(_case12_candidates(), total_coverable_lines=4, total_mutants=3)
    assert result.selected_ids == ["t2", "t3", "t1"], result.selected_ids
    assert "t4" not in result.selected_ids, "t4 被 t2 覆盖/杀伤支配，不应被选"
    assert len(result.steps) == 3
    assert result.steps[0].test_id == "t2"
    assert result.coverage_rate == 1.0 and result.kill_rate == 1.0
    assert result.objective_value > 0
    # 每步记录完整：g_i / c̃_i / 覆盖率 / 杀伤率
    for step in result.steps:
        assert step.normalized_cost > 0
        assert step.efficiency > 0
        assert step.objective_value > 0
    json.loads(result.model_dump_json())
    return "(逐步 g_i/c̃_i 贪心：顺序 t2→t3→t1，t4 因重叠收益被跳过)"


# ============================================================
# 13. 预算约束
# ============================================================
def case_budget_constraint() -> str:
    candidates = [
        CandidateTest(test_id="c1", covered_lines={1, 2}, killed_mutants={"m1"}, token_cost=100),
        CandidateTest(test_id="c2", covered_lines={3}, killed_mutants={"m2"}, token_cost=50),
        CandidateTest(test_id="c3", covered_lines={4}, killed_mutants={"m3"}, token_cost=100),
    ]
    selector = JointSelector(alpha=0.4, beta=0.1, budget_tokens=150, max_tests=30)
    result = selector.select(candidates, total_coverable_lines=4, total_mutants=3)
    assert result.selected_ids == ["c2", "c1"], result.selected_ids
    assert result.total_cost == 150
    assert result.total_cost <= 150, "不得超出预算"
    assert result.termination == "budget_exhausted"

    # 预算为 0 且候选都有成本：安全返回空集
    zero = JointSelector(budget_tokens=0).select(candidates, total_coverable_lines=4, total_mutants=3)
    assert zero.selected_ids == [] and zero.total_cost == 0
    assert zero.termination == "budget_exhausted"
    return "(预算 150 时选 c2+c1 恰好用满；预算 0 安全返回空集)"


# ============================================================
# 14. max_tests 约束与空候选池
# ============================================================
def case_limits_and_empty() -> str:
    selector = JointSelector(alpha=0.4, beta=0.1, budget_tokens=8000, max_tests=1)
    result = selector.select(_case12_candidates(), total_coverable_lines=4, total_mutants=3)
    assert result.selected_ids == ["t2"], result.selected_ids
    assert result.termination == "max_tests_reached"

    empty = selector.select([], total_coverable_lines=0, total_mutants=0)
    assert empty.selected_ids == [] and empty.termination == "empty_pool"

    # 全部成本为 0：不应除零崩溃，且按收益继续选择
    free = [
        CandidateTest(test_id="f1", covered_lines={1, 2}, killed_mutants={"m1"}, token_cost=0),
        CandidateTest(test_id="f2", covered_lines={3, 4}, killed_mutants={"m2"}, token_cost=0),
    ]
    free_result = JointSelector(budget_tokens=0, max_tests=30).select(
        free, total_coverable_lines=4, total_mutants=2
    )
    assert not free_result.selected_ids or free_result.total_cost == 0
    assert free_result.termination in {"all_selected", "no_positive_gain", "max_tests_reached"}
    return "(max_tests=1 只选 1 条；空池返回 empty_pool；全零成本不崩溃)"


# ============================================================
# 15. α 变化 → 选择结果变化
# ============================================================
def case_alpha_sensitivity() -> str:
    candidates = [
        CandidateTest(test_id="t_cov", covered_lines={1, 2}, killed_mutants=set(), token_cost=10),
        CandidateTest(test_id="t_kill", covered_lines=set(), killed_mutants={"m1", "m2", "m3"}, token_cost=10),
    ]
    cov_first = JointSelector(alpha=1.0, beta=0.1, budget_tokens=8000).select(
        candidates, total_coverable_lines=2, total_mutants=3
    )
    kill_first = JointSelector(alpha=0.0, beta=0.1, budget_tokens=8000).select(
        candidates, total_coverable_lines=2, total_mutants=3
    )
    assert cov_first.selected_ids == ["t_cov"], cov_first.selected_ids
    assert kill_first.selected_ids == ["t_kill"], kill_first.selected_ids

    # compare 输出可序列化且字段齐全
    comparison = compare(cov_first, kill_first)
    payload = json.loads(comparison.model_dump_json())
    assert payload["after_tests"] == kill_first.total_tests
    assert payload["compression_rate"] is not None
    assert payload["mutation_score_delta"] > 0

    settings = get_settings()
    assert settings.selection.alpha == 0.4 and settings.selection.beta == 0.1
    assert settings.selection.budget_tokens == 8000
    return "(α=1 偏向覆盖选 t_cov；α=0 偏向杀伤选 t_kill；compare 可序列化)"


# ============================================================
# 主入口
# ============================================================
def main() -> int:
    print("=" * 64)
    print("  模块 5（幻觉过滤）+ 模块 6（联合筛选）离线验收")
    print("=" * 64)
    print()

    check("1  规则1 调用不存在函数 → H1", case_rule1_unknown_symbol)
    check("2  规则1 getattr 动态访问保守放行", case_rule1_getattr_conservative)
    check("3  规则2 恒真/空断言 → H2 待补强", case_rule2_trivial_assertions)
    check("4  规则2 正常断言不误杀", case_rule2_valid_assertion)
    check("5  规则3 仅字面量不同 → 合并保留首条", case_rule3_duplicate)
    check("6  规则5 异常类型错配", case_rule5_exception_mismatch)
    check("7  规则4 非法依赖导入", case_rule4_illegal_import)
    check("8  规则6 虚构资源引用", case_rule6_fictional_resource)
    check("9  H4 被测方法不可达", case_h4_unreachable)
    check("10 编排顺序 H1 → H4 → H3 → H2", case_apply_order)
    check("11 六类规则统计与 HR/ρ", case_stats)
    check("12 贪心边际收益选择", case_greedy_marginal_gain)
    check("13 预算约束", case_budget_constraint)
    check("14 max_tests / 空候选池 / 零成本", case_limits_and_empty)
    check("15 α 敏感性", case_alpha_sensitivity)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed

    print()
    print("=" * 64)
    print(f"  汇总：PASS={passed} / FAIL={failed} / TOTAL={len(RESULTS)}")
    print("=" * 64)
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"  [FAIL] {name} — {detail}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
