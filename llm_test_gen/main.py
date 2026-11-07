"""
LLM Unit Test Generator — 最小闭环联调脚本
=====================================
第一阶段联调：验证"生成 → 执行 → 反馈 → 修复"完整闭环。

流程：
1. 定义被测函数（target_code）
2. PromptBuilder 构建提示词
3. LLMClient 调用模型生成测试代码
4. TestRunner 执行测试
5. 若失败，FeedbackBuilder 构建修复提示词，LLM 修复，重新执行
6. 最多 5 轮修复（读 IterationConfig.max_exec_rounds），收敛或耗尽轮次后打印总结

运行方式：
    cd llm_test_gen
    python -m main          # 推荐（自动处理包导入）
    python main.py          # 需设置 PYTHONPATH
"""

import re
import sys
import traceback
from typing import Optional

from config.config import get_settings, print_config
from core.test_runner import TestRunner
from modules.feedback_builder import FeedbackBuilder
from modules.llm_client import get_llm_client
from modules.prompt_builder import PromptBuilder


# ============================================================
# 被测函数定义（作为字符串，供 PromptBuilder 嵌入提示词）
# ============================================================
TARGET_CODE = """\
def divide(a, b):
    \"\"\"除法函数，处理除零异常。\"\"\"
    if b == 0:
        raise ValueError("除数不能为零")
    return a / b
"""

# ============================================================
# 辅助函数：从 LLM 输出中提取 Python 代码
# ============================================================
def extract_code(llm_output: str | object) -> str:
    """
    从 LLM 输出中提取 ```python ... ``` 代码块内容。
    如果没有代码块标记，则返回原始文本（清理首尾空白）。

    参数 llm_output 可以是 str 或 LLMResponse（自动 str() 转换），
    兼容 llm_client 升级后的新返回类型。
    """
    text = str(llm_output)
    pattern = r"```python\s*\n(.*?)```"
    matches = re.findall(pattern, text, re.DOTALL)
    if matches:
        return matches[0].strip()
    return text.strip()


# ============================================================
# 闭环主流程
# ============================================================
def run_pipeline() -> None:
    """
    执行完整的"生成→执行→反馈→修复"闭环。
    每一步打印状态，失败时打印完整错误并终止。
    """

    print("=" * 70)
    print("  LLM Unit Test Generator — 第一阶段最小闭环联调")
    print("=" * 70)

    # --------------------------------------------------------
    # 步骤1：加载配置
    # --------------------------------------------------------
    print("\n[步骤1] 加载全局配置")
    print("-" * 50)
    try:
        settings = get_settings()
        print(f"  模型: {settings.model.model_name}")
        print(f"  地址: {settings.model.base_url}")
        print(f"  温度: {settings.model.temperature}")
        print(f"  最大 token: {settings.model.max_tokens}")
        print(f"  超时: {settings.model.timeout}s")
        print(f"  执行反馈轮次上限: {settings.iteration.max_exec_rounds}")
        print("  ✅ 配置加载成功")
    except Exception as e:
        print(f"  ❌ 配置加载失败: {type(e).__name__}: {e}")
        traceback.print_exc()
        return

    # --------------------------------------------------------
    # 步骤2：构建提示词
    # --------------------------------------------------------
    print("\n[步骤2] 构建初始提示词")
    print("-" * 50)
    try:
        prompt_builder = PromptBuilder()
        prompt = prompt_builder.build_base_prompt(TARGET_CODE)
        print(f"  提示词长度: {len(prompt)} 字符")
        print(f"  提示词预览（前200字符）:\n  {prompt[:200]}...")
        print("  ✅ 提示词构建成功")
    except Exception as e:
        print(f"  ❌ 提示词构建失败: {type(e).__name__}: {e}")
        traceback.print_exc()
        return

    # --------------------------------------------------------
    # 步骤3：调用 LLM 生成测试代码
    # --------------------------------------------------------
    print("\n[步骤3] 调用 LLM 生成测试代码")
    print("-" * 50)
    try:
        client = get_llm_client()
        print(f"  后端: {client.base_url}")
        print(f"  模型: {client.model_name}")
        print("  生成中...")

        raw_output = client.generate_text(prompt)
        test_code = extract_code(raw_output)

        if not test_code:
            print("  ❌ LLM 输出为空，无法提取测试代码")
            return

        print(f"  原始输出长度: {len(raw_output)} 字符")
        print(f"  提取代码长度: {len(test_code)} 字符")
        print(f"  代码预览（前300字符）:\n  {test_code[:300]}")
        print("  ✅ 测试代码生成成功")
    except Exception as e:
        print(f"  ❌ LLM 调用失败: {type(e).__name__}: {e}")
        traceback.print_exc()
        return

    # --------------------------------------------------------
    # 步骤4：执行测试
    # --------------------------------------------------------
    print("\n[步骤4] 执行测试")
    print("-" * 50)
    try:
        runner = TestRunner()
        result = runner.run_target_code(test_code, target_code=TARGET_CODE)
        _print_test_result(result)
    except Exception as e:
        print(f"  ❌ 测试执行异常: {type(e).__name__}: {e}")
        traceback.print_exc()
        return

    # --------------------------------------------------------
    # 步骤5：闭环修复（若测试未通过）
    # --------------------------------------------------------
    if result.get("passed", False):
        print("\n  ✅ 测试全部通过，无需修复，闭环完成！")
    else:
        # 修复轮次统一读配置（步骤3：消灭硬编码）
        max_repair_rounds = settings.iteration.max_exec_rounds
        print(f"\n  ❌ 测试未通过，进入修复闭环（最多 {max_repair_rounds} 轮）")
        current_test_code = test_code
        last_result = result

        for round_num in range(1, max_repair_rounds + 1):
            print(f"\n[步骤5.{round_num}] 第 {round_num} 轮修复")
            print("-" * 50)

            # 5a. 构建修复提示词
            try:
                feedback_builder = FeedbackBuilder()
                repair_prompt = feedback_builder.build_repair_prompt(
                    target_code=TARGET_CODE,
                    failed_test_code=current_test_code,
                    error_log=last_result,
                )
                print(f"  修复提示词长度: {len(repair_prompt)} 字符")
                print("  ✅ 修复提示词构建成功")
            except Exception as e:
                print(f"  ❌ 修复提示词构建失败: {type(e).__name__}: {e}")
                traceback.print_exc()
                break

            # 5b. 调用 LLM 修复测试代码
            try:
                print("  调用 LLM 修复中...")
                raw_repair = client.generate_text(repair_prompt)
                repaired_code = extract_code(raw_repair)

                if not repaired_code:
                    print("  ❌ LLM 修复输出为空")
                    break

                print(f"  修复代码长度: {len(repaired_code)} 字符")
                print("  ✅ 修复代码生成成功")
            except Exception as e:
                print(f"  ❌ LLM 修复调用失败: {type(e).__name__}: {e}")
                traceback.print_exc()
                break

            # 5c. 执行修复后的测试
            try:
                last_result = runner.run_target_code(repaired_code, target_code=TARGET_CODE)
                _print_test_result(last_result)
                current_test_code = repaired_code
            except Exception as e:
                print(f"  ❌ 修复后测试执行异常: {type(e).__name__}: {e}")
                traceback.print_exc()
                break

            # 5d. 检查是否通过
            if last_result.get("passed", False):
                print(f"\n  ✅ 第 {round_num} 轮修复后测试全部通过！闭环完成！")
                break
            else:
                print(f"  第 {round_num} 轮修复仍未通过，", end="")
                if round_num < max_repair_rounds:
                    print("继续下一轮修复...")
                else:
                    print(f"已达最大修复轮次（{max_repair_rounds}），闭环结束。")

    # --------------------------------------------------------
    # 步骤6：联调总结
    # --------------------------------------------------------
    print(f"\n{'=' * 70}")
    print("  联调总结")
    print(f"{'=' * 70}")
    print(f"  被测函数: divide(a, b)")
    print(f"  模型: {settings.model.model_name}")
    print(f"  最终结果: {'✅ 全部通过' if last_result.get('passed') else '❌ 未通过'}")
    print(f"  总用例数: {last_result.get('total', 0)}")
    print(f"  通过数: {last_result.get('passed_count', 0)}")
    print(f"  失败数: {last_result.get('failed_count', 0)}")
    print(f"  报错数: {last_result.get('errors_count', 0)}")
    print(f"  退出码: {last_result.get('return_code', -1)}")
    print(f"{'=' * 70}")


# ============================================================
# 辅助函数：打印测试结果
# ============================================================
def _print_test_result(result: dict) -> None:
    """格式化打印 TestRunner 返回的测试结果。"""
    passed = result.get("passed", False)
    total = result.get("total", 0)
    passed_count = result.get("passed_count", 0)
    failed_count = result.get("failed_count", 0)
    errors_count = result.get("errors_count", 0)
    return_code = result.get("return_code", -1)

    status = "✅ 通过" if passed else "❌ 未通过"
    print(f"  状态: {status}")
    print(f"  总用例: {total}, 通过: {passed_count}, 失败: {failed_count}, 报错: {errors_count}")
    print(f"  退出码: {return_code}")

    failures = result.get("failures", [])
    if failures:
        print(f"  失败详情:")
        for f in failures:
            print(f"    - {f.get('test_name', 'N/A')}")
            print(f"      类型: {f.get('error_type', 'N/A')}")
            msg = f.get("error_message", "N/A")
            print(f"      信息: {msg}")
            snippet = f.get("traceback_snippet", "")
            if snippet:
                print(f"      traceback:")
                for line in snippet.splitlines():
                    print(f"        {line}")


# ============================================================
# 入口
# ============================================================
if __name__ == "__main__":
    run_pipeline()
