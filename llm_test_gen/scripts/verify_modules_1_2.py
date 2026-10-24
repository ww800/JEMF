#!/usr/bin/env python3
"""
模块一+模块二集成验证脚本（步骤9-14）
运行：cd llm_test_gen && python -m scripts.verify_modules_1_2
不依赖LLM，纯本地验证，秒级出结果。

说明：本脚本按当前真实 API 调用（只做调用+打印+校验，不修改任何已有代码）：
- 步骤9   CodeParser(source).parse() → function_name/arguments/loc/identifiers
- 步骤10  BranchExtractor(source).extract() → branches/raises
- 步骤11  ComplexityCalculator.fill_context() → cyclomatic_complexity/complexity_level
- 步骤8   PromptBuilder.build_base_prompt(code)
- 步骤12  FeedbackBuilder.build_fix_prompt / build_coverage_prompt / map_error_to_code
- 步骤13  build_mutation_prompt / build_batch_mutation_prompt / MutationInfo
- 步骤14  template_config 参数化与开关
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.template_config import get_template_config, reload_template_config
from models.result import MutationInfo
from modules.branch_extractor import BranchExtractor
from modules.code_parser import CodeParser
from modules.complexity_calculator import ComplexityCalculator
from modules.feedback_builder import ErrorCode, FeedbackBuilder, map_error_to_code
from modules.prompt_builder import PromptBuilder

# 失败计数（退出码用）
FAIL_COUNT = 0

# ========== 被测示例 ==========
SAMPLE_SIMPLE = '''
def divide(a, b):
    """返回a除以b的结果"""
    if b == 0:
        raise ValueError("除数不能为0")
    return a / b
'''

SAMPLE_COMPLEX = '''
def classify_score(score):
    """根据分数返回等级"""
    if score >= 90:
        return "A"
    elif score >= 80:
        return "B"
    elif score >= 70:
        return "C"
    elif score >= 60:
        return "D"
    else:
        return "F"
'''


def sep(title: str) -> None:
    print(f"\n{'=' * 60}")
    print(f"  {title}")
    print(f"{'=' * 60}\n")


def check(label: str, condition: bool, detail: str = "") -> None:
    global FAIL_COUNT
    if condition:
        print(f"  ✅ {label}")
    else:
        FAIL_COUNT += 1
        print(f"  ❌ {label}" + (f" — {detail}" if detail else ""))


def parse_full(source: str):
    """组合步骤9-11，返回填满的 FunctionContext"""
    ctx = CodeParser(source).parse()                      # 步骤9
    ext = BranchExtractor(source).extract()               # 步骤10
    ctx.branches = ext.branches
    ctx.raises = ext.raises
    ctx = ComplexityCalculator(source).fill_context(ctx)  # 步骤11
    return ctx


def verify_module1() -> None:
    """模块一：代码解析（步骤9-11）"""
    sep("模块一验证：代码解析（步骤9-11）")

    # --- 用例1：简单函数 ---
    print(">>> 用例1：divide（简单函数）")
    print("-" * 40)
    r = parse_full(SAMPLE_SIMPLE)

    print(f"  函数名: {r.function_name}")
    print(f"  参数: {r.arguments}")
    print(f"  LOC: {r.loc}")
    print(f"  Identifiers: {sorted(r.identifiers)}")
    print(f"  分支数: {len(r.branches)}")
    for b in r.branches:
        print(f"    - {b.branch_type} line={b.lineno} cond={b.condition_text}")
    print(f"  异常: {[(x.lineno, x.exception_name) for x in r.raises]}")
    print(f"  复杂度: {r.cyclomatic_complexity}  等级: {r.complexity_level}")

    check("函数名正确", r.function_name == "divide")
    check("参数数量=2", len(r.arguments) == 2)
    check("参数含a和b", r.arguments == ["a", "b"])
    check("LOC>=4", r.loc >= 4)
    check("ValueError在identifiers中", "ValueError" in r.identifiers)
    check("分支数>=1（if）", len(r.branches) >= 1)
    check("raise提取到ValueError", any(x.exception_name == "ValueError" for x in r.raises))
    check("复杂度等级=简单", r.complexity_level == "简单")

    # --- 用例2：复杂函数 ---
    print("\n>>> 用例2：classify_score（多分支）")
    print("-" * 40)
    r2 = parse_full(SAMPLE_COMPLEX)

    print(f"  函数名: {r2.function_name}")
    print(f"  复杂度: {r2.cyclomatic_complexity}  等级: {r2.complexity_level}")
    print(f"  分支数: {len(r2.branches)}")

    check("函数名正确", r2.function_name == "classify_score")
    check("复杂度>=5（4个if链）", r2.cyclomatic_complexity >= 5)
    check("等级不是简单", r2.complexity_level != "简单")
    check("分支数>=4（if+3个elif）", len(r2.branches) >= 4)


def verify_module2_prompt_builder() -> None:
    """模块二A：初始Prompt（步骤8+14）"""
    sep("模块二A：初始Prompt构建（步骤8+14）")

    builder = PromptBuilder()
    config = get_template_config()

    prompt = builder.build_base_prompt(SAMPLE_SIMPLE)

    print(f"  Prompt长度: {len(prompt)}字符")
    print(f"  前200字符:\n  {prompt[:200]}")

    check("Prompt非空", len(prompt) > 50)
    check("包含被测代码", "def divide" in prompt)
    check("角色设定从config读取", config.role_initial in prompt)
    check("约束文本从config读取", config.constraint_code_only in prompt)
    check("无额外依赖约束从config读取", config.constraint_no_extra_deps in prompt)
    check("pytest约束从config读取", config.constraint_pass_pytest in prompt)


def verify_module2_feedback_builder() -> None:
    """模块二B：执行反馈+变异反馈（步骤12-14）"""
    sep("模块二B：Feedback Builder（步骤12-14）")

    fb = FeedbackBuilder()
    config = get_template_config()

    # --- 执行反馈 ---
    print(">>> 执行反馈（步骤12+14）")
    print("-" * 40)

    fix_prompt = fb.build_fix_prompt(
        test_code="def test_divide():\n    assert divide(1,0) == 0",
        error_info={
            "error_type": "AssertionError",
            "error_message": "assert divide(1,0) == 0",
            "line": 2,
            "traceback_snippet": "    assert divide(1,0) == 0\nAssertionError",
            "test_name": "test_divide",
        },
        target_code=SAMPLE_SIMPLE,
        round_num=1,
    )

    print(f"  长度: {len(fix_prompt)}字符")

    check("Prompt非空", len(fix_prompt) > 30)
    check("角色设定从config读取", config.role_fix in fix_prompt)
    check("含行号锚定", "第 2 行" in fix_prompt)
    check("含错误码E101", "E101" in fix_prompt)
    check("约束列表从config读取", config.fix_output_constraints[0] in fix_prompt)

    # --- 覆盖率补充 ---
    print("\n>>> 覆盖率补充（步骤12+14）")
    print("-" * 40)

    cov_prompt = fb.build_coverage_prompt(
        test_code="def test_divide():\n    assert divide(4,2) == 2.0",
        target_code=SAMPLE_SIMPLE,
        uncovered_lines=[4],
        uncovered_branches=[{"line": 3, "branch_type": "if", "condition": "b == 0"}],
        current_coverage=0.6,
    )
    check("覆盖率Prompt非空", len(cov_prompt) > 30)
    check("角色设定从config读取", config.role_coverage in cov_prompt)
    check("含未覆盖行号", "[4]" in cov_prompt)
    check("默认目标覆盖率来自config", f"{config.coverage_target_default:.1%}" in cov_prompt)

    # --- 变异反馈 ---
    print("\n>>> 变异反馈（步骤13+14）")
    print("-" * 40)

    m = MutationInfo(
        mutant_id="M001", operator="ROR", location="第3行 if条件",
        original_code="b == 0", mutated_code="b != 0",
    )
    mut_prompt = fb.build_mutation_prompt(
        test_code="def test_divide():\n    assert divide(4,2) == 2.0",
        target_code=SAMPLE_SIMPLE,
        mutation_info=m,
        existing_killed=0,
        total_mutants=1,
    )
    print(f"  长度: {len(mut_prompt)}字符")

    check("变异反馈Prompt非空", len(mut_prompt) > 30)
    check("角色设定从config读取", config.role_mutation in mut_prompt)
    check("含变异体信息", "M001" in mut_prompt and "b != 0" in mut_prompt)
    check("含等价变异体判定话术", "EQUIVALENT_MUTANT" in mut_prompt)

    batch_prompt = fb.build_batch_mutation_prompt(
        test_code="def test_divide():\n    assert divide(4,2) == 2.0",
        target_code=SAMPLE_SIMPLE,
        alive_mutants=[m],
    )
    check("批量变异反馈可用", "共 1 个" in batch_prompt)

    mark = FeedbackBuilder.mark_equivalent_mutant("M001", "语义不变")
    check("等价标记格式", mark.startswith("# EQUIVALENT_MUTANT: M001"))

    # --- 错误码映射 ---
    print("\n>>> 错误码映射（步骤12+变更13）")
    print("-" * 40)

    test_types = {
        "SyntaxError": "E001", "AssertionError": "E101",
        "TypeError": "E102", "ValueError": "E103",
        "KeyError": "E203", "UnknownXyz": "E999",
    }
    for t, expected in test_types.items():
        code = map_error_to_code(t)
        print(f"  {t} → {code.value}")
        check(f"{t}映射为{expected}", code.value == expected)


def verify_module2_template_config() -> None:
    """模块二C：模板参数化配置（步骤14）"""
    sep("模块二C：Template Config（步骤14）")

    config = get_template_config()

    print("  角色字段:")
    for r in ["role_initial", "role_fix", "role_coverage", "role_mutation"]:
        val = getattr(config, r, "")
        print(f"    {r}: {str(val)[:40]}...")
        check(f"角色字段{r}", len(str(val)) > 5)

    constraint_fields = [f for f in dir(config) if "constraint" in f.lower()]
    print(f"  约束字段: {constraint_fields}")
    check("有约束字段", len(constraint_fields) >= 3)

    print("  开关字段:")
    for s in ["enable_mutation_feedback", "enable_coverage_prompt", "enable_error_code_routing"]:
        val = getattr(config, s, None)
        print(f"    {s} = {val}")
        check(f"开关字段{s}", isinstance(val, bool))

    print("  阈值字段:")
    for t in ["fix_max_rounds", "mutation_max_rounds", "coverage_target_default"]:
        val = getattr(config, t, None)
        print(f"    {t} = {val}")
        check(f"阈值字段{t}", val is not None)

    # 开关行为验证（关闭变异反馈应抛 RuntimeError）
    print("  开关行为:")
    fb = FeedbackBuilder()
    m = MutationInfo(mutant_id="MX", operator="AOR", location="L1",
                     original_code="a", mutated_code="b")
    reload_template_config(enable_mutation_feedback=False)
    try:
        fb.build_mutation_prompt("t", "c", m)
        check("关闭变异反馈抛错", False, "未抛出 RuntimeError")
    except RuntimeError:
        check("关闭变异反馈抛错", True)
    finally:
        reload_template_config()  # 恢复默认，避免污染后续运行


def main() -> None:
    sep("模块一+模块二 集成验证开始")
    print("不依赖LLM，纯本地验证步骤9-14")

    for name, fn in [
        ("模块一", verify_module1),
        ("模块二A", verify_module2_prompt_builder),
        ("模块二B", verify_module2_feedback_builder),
        ("模块二C", verify_module2_template_config),
    ]:
        try:
            fn()
        except Exception as e:
            import traceback
            print(f"\n❌ {name}验证异常: {e}")
            traceback.print_exc()

    sep("验证结束")
    if FAIL_COUNT == 0:
        print("  🎉 全部检查通过")
    else:
        print(f"  ⚠️ 共 {FAIL_COUNT} 项检查未通过")
    sys.exit(0 if FAIL_COUNT == 0 else 1)


if __name__ == "__main__":
    main()
