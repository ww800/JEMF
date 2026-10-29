#!/usr/bin/env python3
"""快速验证模块3+模块4是否生效"""

# ============ 测试用的被测函数 ============
SAMPLE_TARGET = '''
def divide(a, b):
    if b == 0:
        return None
    return a / b
'''

# ============ 测试代码（故意写个不完整的） ============
SAMPLE_TEST = '''
def test_divide_normal():
    assert divide(4, 2) == 2.0

def test_divide_zero():
    assert divide(1, 0) is None
'''

def test_module3():
    """测试模块3：报错解析 + 反馈生成 + 覆盖率"""
    print("=== 模块3测试 ===")
    
    # 步骤15：报错解析
    from modules.error_parser import ErrorParser
    failure = {
        "error_type": "AssertionError",
        "error_message": "assert 2.0 == 4",
        "test_name": "test_divide_normal",
        "line": 2,
    }
    result = ErrorParser.parse(failure)
    print(f"  [步骤15] 错误码={result.error_code}, 分级={result.severity}")
    assert result.error_code == "E101"
    assert result.severity == "轻微"
    
    # 步骤16：反馈生成
    from modules.executor import ExecutionFeedbackGenerator
    gen = ExecutionFeedbackGenerator(enable_extended=True)
    fb_result = gen.generate_single(failure, SAMPLE_TARGET, SAMPLE_TEST)
    print(f"  [步骤16] 模式={fb_result.mode}, 反馈长度={len(fb_result.feedback_text)}")
    assert "E101" in fb_result.feedback_text or "轻微" in fb_result.feedback_text
    
    # 步骤17：覆盖率
    from modules.executor import CoverageAnalyzer
    analyzer = CoverageAnalyzer()
    cov_result = analyzer.analyze(SAMPLE_TARGET, SAMPLE_TEST)
    print(f"  [步骤17] 行覆盖率={cov_result.line_coverage_rate:.1%}, 分支覆盖率={cov_result.branch_coverage_rate:.1%}")
    assert cov_result.total_lines > 0
    
    print("  模块3 ✅ 全部通过\n")


def test_module4():
    """测试模块4：变异生成 + 测试执行 + 反馈生成"""
    print("=== 模块4测试 ===")
    
    # 步骤18：变异生成
    from modules.mutator import Mutator
    mutator = Mutator()
    mutants = mutator.generate_mutants(SAMPLE_TARGET)
    print(f"  [步骤18] 生成变异体数={len(mutants)}")
    assert len(mutants) > 0
    print(f"    示例: {mutants[0].mutant_id} ({mutants[0].operator}) {mutants[0].original_code!r} → {mutants[0].mutated_code!r}")
    
    # 步骤19：变异测试执行
    from modules.mutation_tester import MutationTester
    tester = MutationTester(enable_mutation=True)
    summary = tester.run(SAMPLE_TARGET, SAMPLE_TEST, mutants)
    print(f"  [步骤19] 总数={summary.total_mutants}, 杀死={summary.killed_count}, 存活={summary.survived_count}, MS={summary.mutation_score}%")
    # 注意：MS可能为0如果测试没抓到任何变异体，这不算错
    
    # 步骤20：变异反馈生成
    from modules.mutation_feedback import MutationFeedbackGenerator
    fb_gen = MutationFeedbackGenerator(enable_mutation=True)
    feedback_text = fb_gen.generate_from_test_result(summary, SAMPLE_TARGET, SAMPLE_TEST)
    # generate_from_test_result 返回单个 str（批量反馈文本），不是 list
    survived_count = summary.survived_count
    print(f"  [步骤20] 存活变异体数={survived_count}, 反馈长度={len(feedback_text)}")
    if survived_count > 0 and feedback_text:
        print(f"    反馈前80字: {feedback_text[:80]}...")
    elif survived_count == 0:
        print("    (所有变异体都被杀死，无需反馈)")
    
    print("  模块4 ✅ 全部通过\n")


if __name__ == "__main__":
    test_module3()
    test_module4()
    print("🎉 模块3+模块4 全部验证通过！")
