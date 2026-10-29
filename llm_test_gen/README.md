# LLM Unit Test Generator

基于大模型反馈闭环的 Python 单元测试自动生成工具：利用 LLM 自动生成、执行反馈、迭代修复单元测试，并通过变异测试与幻觉过滤保证质量。

## 核心能力一览（已实现）

| # | 能力 | 涉及模块 | 说明 |
|---|---|---|---|
| 1 | **后端切换**（Ollama / DeepSeek） | config + llm_client | 改 `.env` 里的 3 个值（base_url / api_key / model_name），代码零改动 |
| 2 | **Token 消耗统计** | llm_client | 每次 `generate_text()` 返回 `LLMResponse`，同时拿到 `.text` 和 `.token_usage`（prompt/completion/total） |
| 3 | **pytest 结构化解析** | test_runner | 自动提取 `passed`(bool) + `failures[].error_type` + `failures[].error_message` + traceback 摘要 |
| 4 | **反馈闭环** | prompt_builder + feedback_builder + template_config | 步骤8：基础三层框架；步骤12：执行反馈模板+错误码；步骤13：变异反馈模板；步骤14：模板参数化改造——所有约束/阈值/话术接入配置文件，支持开关与动态调整 |
| 5 | **代码上下文解析** | code_parser + branch_extractor + complexity_calculator + context | 步骤9：函数名/参数/行数/标识符（含import名）；步骤10：分支与异常提取；步骤11：圈复杂度计算+等级标签+功能类型标注（为变更12分组汇总提供基础） |
| 6 | **报错信息解析** | error_parser | 步骤15：自动提取错误类型/详情/行号，基于错误码分级标注致命/严重/轻微（复用步骤12 ErrorCode + map_error_to_code，新增 E303/Timeout 专项通道，变更13 七种映射表） |
| 7 | **执行反馈生成** | executor | 步骤16：编排 ErrorParser + FeedbackBuilder，自动拼接标准化修复反馈；支持基础版/扩充版切换；批量按严重程度排序；为步骤26路由做准备 |
| 8 | **覆盖率统计与分支定位** | executor (CoverageAnalyzer) | 步骤17：集成 coverage.py API 统计行/分支覆盖率，结合 BranchExtractor 将未覆盖行映射到业务分支，输出直接兼容步骤12 build_coverage_prompt() |
| 9 | **自研AST变异器** | mutator | 步骤18：替代 mutmut（变更1，解决 Windows 兼容性），5 类算子（ROR/AOR/CRP/LCR/SDL），基于 ast + astunparse，输出 MutationInfo 列表供步骤19-20消费 |
| 10 | **变异结果解析与测试执行** | mutation_tester | 步骤19：将变异体注入源码（AST级注入）→ 运行 pytest → 判断杀死状态 → 计算 MS（变异杀死率），变更8消融开关支持 |
| 11 | **变异反馈生成** | mutation_feedback | 步骤20：消费存活变异体（MutationInfo 或 dict 两种格式），调用步骤13 build_mutation_prompt / build_batch_mutation_prompt 生成修复提示词，支持单/批量/一条龙三种接口，变更8消融开关支持 |

## 项目结构（五层架构）

> ✅ = 已实现　🚧 = 预留（后续阶段填充）

```
llm_test_gen/
├── config/                     # 配置层
│   ├── __init__.py             # ✅ 导出 Settings / get_settings / TemplateConfig 等
│   ├── config.py               # ✅ Pydantic Settings
│   ├── constants.py            # ✅ 常量、变异算子枚举、幻觉规则枚举
│   └── template_config.py      # ✅ 步骤14：模板参数化配置（约束/阈值/话术/开关）
│
├── core/                       # 核心流程层
│   ├── __init__.py             # ✅ 导出 TestRunner / TestRunResult
│   ├── test_runner.py          # ✅ 单文件测试执行器（pytest 封装、结果解析）
│   └── pipeline.py             # 🚧 主流程状态机编排
│
├── models/                     # 数据模型层
│   ├── __init__.py             # ✅ 导出 FunctionContext / BranchInfo / RaiseInfo
│   ├── context.py              # ✅ 代码上下文 Pydantic 模型
│   └── result.py               # ✅ 步骤15-17：错误解析/执行反馈/覆盖率分析结果模型
│
├── modules/                    # 能力模块层
│   ├── __init__.py             # ✅ 导出 get_llm_client / LLMResponse / PromptBuilder / FeedbackBuilder
│   ├── llm_client.py           # ✅ 模型接入抽象层（OpenAI 兼容，带 TokenUsage）
│   ├── prompt_builder.py       # ✅ 步骤8基础 + 步骤14参数化改造
│   ├── feedback_builder.py     # ✅ 步骤8基础 + 步骤12（执行反馈+错误码）+ 步骤13（变异反馈）+ 步骤14参数化改造
│   ├── error_parser.py         # ✅ 步骤15：报错解析+分级标注（复用步骤12错误码，新增 E303/Timeout）
│   ├── executor.py             # ✅ 步骤16+17：执行反馈生成器(ExecutionFeedbackGenerator) + 覆盖率分析器(CoverageAnalyzer，集成coverage.py)
│   ├── code_parser.py          # ✅ 步骤9：基础语法解析（函数名/参数/行数/标识符含import名）
│   ├── branch_extractor.py     # ✅ 步骤10：分支与异常提取
│   ├── complexity_calculator.py # ✅ 步骤11：圈复杂度计算+等级标签+功能类型标注
│   ├── mutator.py              # ✅ 步骤18：自研AST变异器（替代mutmut，ROR/AOR/CRP/LCR/SDL五类算子，变更1）
│   ├── mutation_tester.py      # ✅ 步骤19：变异结果解析+测试执行器（AST级注入→运行pytest→判断杀死→计算MS，变更8消融开关）
│   ├── mutation_feedback.py    # ✅ 步骤20：变异反馈生成器（消费存活变异体，调用步骤13 build_mutation_prompt，模块4收尾）
│   ├── hallucination_filter.py # 🚧 幻觉过滤六级规则
│   └── selector.py             # 🚧 联合筛选与排序
│
├── utils/                      # 通用工具层
│   ├── __init__.py             # ✅ 占位（待工具实现后导出）
│   ├── logger.py               # 🚧 日志工具
│   └── helpers.py              # 🚧 通用辅助函数
│
├── outputs/                    # 输出层（运行时生成，勿手动编辑）
│   ├── __init__.py
│   ├── experiments/            # 实验原始数据
│   ├── reports/                # 评估报告
│   └── logs/                   # 运行日志
│
├── __init__.py                 # ✅ 包文档 + __version__
├── main.py                     # ✅ 第一阶段闭环联调入口
├── requirements.txt            # ✅ 依赖清单
└── README.md                   # 本文件
```

---

## 第一阶段：最小闭环（已完成）

### 闭环流程

```
PromptBuilder ──► LLMClient ──► TestRunner ──► FeedbackBuilder ──► (修复循环)
   (构造提示词)     (调用模型)     (执行pytest)     (组装报错)      最多3轮
```

1. `PromptBuilder` 以三层结构（角色设定 / 输出约束 / 覆盖要求）+ 被测代码构造提示词
2. `LLMClient` 调用模型（默认 Ollama `qwen2.5-coder:3b`），返回 `LLMResponse(text, token_usage)`
3. `TestRunner` 将「被测代码 + 生成测试代码」写入临时文件，subprocess 调用 pytest 执行并解析结果
4. 失败时 `FeedbackBuilder` 把报错组装成修复提示词（带行号锚定 + 错误分级），交回 LLM 自我修复
5. 最多 3 轮修复，收敛或耗尽轮次后输出总结

#### 执行反馈模板（步骤12扩展）

`FeedbackBuilder` 在步骤8基础修复模板之上，新增两套标准化模板和结构化错误码：

- **ErrorCode 枚举**：18 个错误码覆盖语法/断言/运行时/资源/覆盖率五类（E001-E004、E101-E104、E201-E204、E301-E302、W001-W003、E999），步骤15可直接 `from modules.feedback_builder import ErrorCode`
- **错误映射**：`map_error_to_code(error_type, error_message)` 将 pytest 错误类型映射为错误码（含关键词兜底），供步骤15路由决策
- **运行失败修复**：`build_fix_prompt()` 三层结构（角色/约束/错误详情），含行号锚定 + 错误码标注 + 轮次标记
- **覆盖率补充**：`build_coverage_prompt()` 三层结构，接收未覆盖行/分支列表，指导 LLM 定向补充用例

错误码映射表（变更13）示例：

| 错误类型 | 错误码 | 路由去向（步骤15） |
|----------|--------|-------------------|
| SyntaxError | E001 | 重新生成测试 |
| AssertionError | E101 | 修复断言逻辑 |
| TypeError | E102 | 修复类型处理 |
| 覆盖率不足 | W001 | 补充测试用例 |

#### 变异反馈模板（步骤13扩展）

`FeedbackBuilder` 新增变异测试反馈能力（变异体信息模型 `MutationInfo` 定义在 `models/result.py`）：

- **MutationInfo 模型**：描述变异体信息（ID/算子/位置/原始代码/变异代码/等价标记/杀死状态）
- **单变异反馈**：`build_mutation_prompt()` 三层结构，针对单个存活变异体生成针对性测试，含变异测试进度展示
- **批量变异反馈**：`build_batch_mutation_prompt()` 一次性列出全部存活变异体，要求生成综合测试，减少往返调用
- **等价变异体标记**：`mark_equivalent_mutant()` 输出标准格式标记（`# EQUIVALENT_MUTANT: id`），供步骤20消费

对应变更10：缺陷注入口径明确，等价变异体在反馈阶段即标记，避免后续筛选误判。

#### 模板参数化改造（步骤14）

所有模板的约束文本、阈值、话术集中管理于 `config/template_config.py` 的 `TemplateConfig` 模型：

- **约束话术**：代码输出约束、无额外依赖约束等统一配置
- **角色设定**：初始生成/修复/覆盖率补充/变异反馈四类角色话术可配置
- **阈值参数**：最大轮次(3)、覆盖率目标(0.8)、Token上限(4000)、复杂度分级阈值等
- **功能开关**：`enable_mutation_feedback`、`enable_coverage_prompt`、`enable_error_code_routing`、`enable_batch_mutation` 等，关闭后对应方法抛出 `RuntimeError`
- **错误码覆盖**：`error_code_overrides` 支持自定义错误类型映射（优先于内置映射表）
- **动态调整**：`reload_template_config(**overrides)` 运行时覆盖参数

`feedback_builder.py` 和 `prompt_builder.py` 中所有硬编码文本均改为从 `get_template_config()` 读取（调用时读取，支持运行时重载）。对应变更13的Token统计前置准备和后续步骤25的精确统计。

### 模块详解

#### LLM 调用（llm_client）

`generate_text()` 返回 **LLMResponse** 对象：

```python
resp = client.generate_text(prompt)

resp.text                   # 生成的纯文本（向后兼容，可直接当 str 用）
resp.token_usage            # TokenUsage 对象
resp.token_usage.prompt_tokens     # 输入 token
resp.token_usage.completion_tokens # 输出 token
resp.token_usage.total_tokens      # 总 token
```

Ollama 部分旧端点不返回 usage，已做保护（返回 `TokenUsage()` 默认全为 0）。

#### pytest 执行与解析（test_runner）

返回结构化 dict，关键字段：

```python
result = runner.run_target_code(test_code, target_code=target_code)

result["passed"]                        # bool: 是否全部通过
result["failures"]                      # list[TestCaseFailure]
result["failures"][0]["test_name"]      # 如 "test_temp_xxx.py::test_divide_wrong"
result["failures"][0]["error_type"]     # 如 "AssertionError", "ValueError"
result["failures"][0]["error_message"]  # 如 "assert 2.0 == 4"
result["failures"][0]["traceback_snippet"]  # traceback 摘要（最多 10 行）
```

#### 代码上下文解析（code_parser + FunctionContext）

`CodeParser` 输入源码字符串，输出 **FunctionContext** Pydantic 模型。步骤9（当前已完成）填充四个基础字段：

```python
from modules.code_parser import CodeParser

parser = CodeParser(source_code)  # 含 import 语句 + 目标函数的源码
ctx = parser.parse()

# 步骤9 填充的四个字段
ctx.function_name         # "calculate_discount"
ctx.arguments             # ["price", "is_vip", "discount_rate"]
ctx.loc                   # 15（函数有效代码行数，不含空行）
ctx.identifiers           # {"calculate_discount", "price", "is_vip", "discount_rate", "math", "Decimal", "ValueError", "TypeError", ...}
```

> ⚠️ **变更4关联**：`identifiers` 集合包含 `import` 语句引入的名称（如 `math`、`Decimal`）。后续 `hallucination_filter.py` 的规则1（标识符存在性检查）直接消费此集合，若 LLM 生成的测试代码引用了不在集合中的名称，将被判定为幻觉。

`FunctionContext` 中的 `branches` / `raises` / `cyclomatic_complexity` / `complexity_level` 字段已在模型中定义（带默认值），其中 `branches` / `raises` 由步骤10的 `BranchExtractor` 填充，`cyclomatic_complexity` / `complexity_level` 由步骤11（圈复杂度与打标）填充。

#### 分支与异常提取（branch_extractor）

`BranchExtractor` 独立提取函数内所有分支节点和异常节点，输出结构化列表：

```python
from modules.branch_extractor import BranchExtractor

extractor = BranchExtractor(source_code)
result = extractor.extract()

# 分支信息
result.branches  # list[BranchInfo] → lineno, branch_type, condition_text
# 异常信息
result.raises    # list[RaiseInfo] → lineno, exception_name, message_text
```

- 识别的分支类型：`if` / `elif` / `for` / `while` / `try` / `except` / `finally` / `with` / `ifexp`（三元表达式）
- 嵌套关系：每个分支记录 `parent_branch_lineno`，可还原嵌套结构
- 条件文本：`if`/`while` 提取条件表达式源码，`for` 提取 `target in iter`，`except` 提取异常类型
- 异常消息：`raise ValueError("msg")` 形式的字符串消息会被提取到 `message_text`

输出被步骤17（覆盖率定位）和步骤18-20（变异测试反馈）直接消费。

#### 复杂度自动计算（complexity_calculator）

`ComplexityCalculator` 基于 McCabe 算法计算圈复杂度，自动打等级标签和功能类型标签：

```python
from modules.complexity_calculator import ComplexityCalculator

calc = ComplexityCalculator(source_code)
result = calc.calculate()

result.cyclomatic_complexity  # 圈复杂度数值（基础1 + 判定节点数）
result.complexity_level       # "简单"(≤3) / "中等"(4-6) / "复杂"(≥7)
result.function_type          # "异常处理"/"字符串处理"/"集合操作"/"数值计算"/"逻辑判断"/"其他"
result.line_count             # 源码有效行数
```

- 判定节点口径：`if`/`elif`/`for`/`while`、布尔运算符（and/or/not）、`try/except`/`finally`、`with`、`match/case` 每个 case
- 提供 `fill_context(ctx)` 便捷方法，将复杂度和等级直接回填 `FunctionContext`
- 等级标签用于步骤38（分层抽样比例控制），功能类型标签用于步骤40（按功能分组汇总），对应变更12

#### 报错信息解析与分级标注（error_parser）

`ErrorParser`（步骤15，方案A：复用步骤12的 `ErrorCode` 枚举和 `map_error_to_code()`）自动解析 pytest 报错并做分级标注：

```python
from modules.error_parser import ErrorParser

failure = {
    "error_type": "AssertionError",
    "error_message": "assert 2.0 == 4",
    "test_name": "test_divide",
    "line": 2,
}

result = ErrorParser.parse(failure)

result.error_code  # "E101"
result.severity    # "轻微"
result.line_number # 2（若 failure 未给 line，自动从 error_message 正则兜底提取）
```

**分级规则**（变更13七种核心类型）：

| 等级 | 错误类型 | 错误码 |
|---|---|---|
| 致命 | SyntaxError / ImportError / AttributeError | E001 / E004 / E104 |
| 严重 | TypeError / Timeout（步骤15新增 E303 专项通道） | E102 / E303 |
| 轻微 | AssertionError | E101 |

- 超时识别：`TimeoutError` 和错误消息含 "timeout" 关键词的均归入 E303
- 批量解析：`ErrorParser.parse_batch([...])` 一次处理多条 failure 字典
- 输出被步骤16（执行反馈生成器）和步骤15路由直接消费

#### 执行反馈生成器（executor）

`ExecutionFeedbackGenerator`（步骤16）是步骤15(ErrorParser) 和步骤12(FeedbackBuilder) 的**编排层**，自动将解析后的报错转化为标准化修复反馈：

```python
from modules.executor import ExecutionFeedbackGenerator

gen = ExecutionFeedbackGenerator()  # 默认从 template_config.enable_error_code_routing 读取模式

result = gen.generate_single(
    failure_info={
        "error_type": "AssertionError", "error_message": "assert 2.0 == 4",
        "test_name": "test_divide", "line": 2,
        "traceback_snippet": "assert 2.0 == 4\nAssertionError",
    },
    target_code=target_code_str,
    test_code="def test_divide(): assert divide(4,2) == 2.0",
    round_num=1,
)

result.feedback_text  # 修复 prompt（扩充版含错误码+分级 header）
result.severity       # "轻微"
result.error_code     # "E101"
result.mode           # "extended" / "basic"
result.parsed_error   # 原始 ErrorParseResult（扩充版保留便于路由复用）
```

**模式说明**：

| 模式 | 输出 | 适用场景 |
|---|---|---|
| 基础版 (`basic`) | 精简反馈：错误类型+消息+行号+用例名 | 纯 LLM 基线对比（步骤26 baseline 分支） |
| 扩充版 (`extended`) | 调用 `FeedbackBuilder.build_fix_prompt()`，附加分级 header + 错误码标注 + 行号锚定 + 修复约束 + 轮次标记 | 完整方法默认配置 |

**批量模式**：
- 扩充版：逐个生成，按 `致命→严重→轻微` 排序后返回多条
- 基础版：所有 failure 合并为一条汇总反馈，返回第一条的 error_code/severity 作为代表

**分级路由逻辑**（为步骤26主流程状态机的 If-Else 路由做准备）：
- 致命（SyntaxError / ImportError）→ 扩充版自动附加"重新生成"标记
- 严重（TypeError / Timeout）→ 标准修复流程
- 轻微（AssertionError）→ 定向断言修复

**API 速查**：

```python
gen = ExecutionFeedbackGenerator()          # 默认 mode 从 config 读
gen = ExecutionFeedbackGenerator(True)      # 强制扩充版
gen = ExecutionFeedbackGenerator(False)     # 强制基础版

gen.set_mode(True)                          # 运行时切换，不影响 config
gen.generate_single(failure, target, test, round)
gen.generate_batch([failures], target, test, round)
```

#### 覆盖率统计与分支定位（CoverageAnalyzer）

`CoverageAnalyzer`（步骤17）集成 coverage.py API，自动统计**行覆盖率**与**分支覆盖率**，并将未覆盖行定位到具体的业务分支（if/elif/for/while/try/except）。输出直接兼容步骤12的 `FeedbackBuilder.build_coverage_prompt()`。

```python
from modules.executor import CoverageAnalyzer

analyzer = CoverageAnalyzer()

result = analyzer.analyze(
    target_code="""
def divide(a, b):
    if b == 0:
        raise ValueError("除数不能为0")
    if a < 0:
        return -(-a / b)
    return a / b
""",
    test_code="""
def test_normal():
    assert divide(6, 3) == 2.0

def test_zero_div():
    import pytest
    with pytest.raises(ValueError):
        divide(1, 0)
""",
)

result.line_coverage_rate           # 0.714 (5/7 有效行被覆盖)
result.branch_coverage_rate         # 0.5   (2 个分支中 1 个被覆盖)
result.uncovered_lines              # [2, 6]
result.mapped_uncovered_branches   # [{"line": 5, "branch_type": "if", "condition": "(a < 0)"}]
```

**格式化为步骤12直接消费**：

```python
formatted = analyzer.format_for_feedback(result)
# formatted = {
#     "uncovered_lines": [2, 6],
#     "uncovered_branches": [{"line": 5, "branch_type": "if", "condition": "(a < 0)"}],
#     "line_coverage_rate": 0.714,
#     "branch_coverage_rate": 0.5,
# }

# 直接喂给步骤12
fb.build_coverage_prompt(
    test_code=test_code,
    target_code=target_code,
    uncovered_lines=formatted["uncovered_lines"],
    uncovered_branches=formatted["uncovered_branches"],
    current_coverage=result.line_coverage_rate,
)
```

**核心机制**：

| 维度 | 计算逻辑 |
|---|---|
| 行覆盖率 | coverage.py API 收集已执行行号，与源码有效行（剔除空行/注释）对比 |
| 分支覆盖率 | 结合步骤10 BranchExtractor 结果，判断每个分支的**分支体**（跳过 if/for 等定义行）是否有被覆盖的行 |
| 未覆盖分支映射 | 将未覆盖行号映射到对应的 if/elif/for/while/try/except 分支节点，输出 `{line, branch_type, condition}` 字典列表 |

**关键设计细节**：
- 临时文件每次调用用**唯一文件名**（从临时目录名派生），避免 Python `sys.modules` 缓存冲突导致的 pytest `import file mismatch` 错误
- 写入临时文件前对 `target_code` / `test_code` 做 `strip()`，确保 coverage 追踪的磁盘行号与内部计算的行号体系一致
- `finally` 块保证临时目录必定清理，不残留 `cov_*` 目录
- coverage 未安装时给出明确 `ImportError` 提示

**与其他步骤联动**：
- **步骤10（BranchExtractor）**：`CoverageAnalyzer` 内部调用 `BranchExtractor.extract()` 获取所有分支节点，作为分支覆盖率计算的基础
- **步骤12（FeedbackBuilder.build_coverage_prompt）**：`format_for_feedback()` 输出的 `uncovered_lines` / `uncovered_branches` 直接作为参数
- **步骤26（主流程状态机）**：主循环中"覆盖率不足"路由将消费 `CoverageAnalysisResult` 的覆盖率数值作为终止条件判断

#### 自研 AST 变异器（mutator）

`Mutator`（步骤18）基于 Python 标准库 `ast` + `astunparse` 实现轻量级变异测试，替代 mutmut（**变更1**，解决 Windows 平台 `fork` 不兼容问题）。输出 `list[MutationInfo]` 直接供步骤19（变异体执行与杀死判定）和步骤20（变异反馈生成器）消费。

```python
from modules.mutator import Mutator

mutator = Mutator()

mutants = mutator.generate_mutants("""
def divide(a, b):
    if b == 0:
        raise ValueError("不能除以0")
    if a < 0:
        return -(-a / b)
    return a / b
""")

# mutants[0] 示例
mutants[0].mutant_id       # "M001"
mutants[0].operator        # "ROR"
mutants[0].location        # "第3行"
mutants[0].original_code   # "(b == 0)"
mutants[0].mutated_code    # "(b != 0)"

# 查询统计
mutator.get_mutant_count()         # 变异体总数
mutator.get_operators_used()       # ['ROR', 'AOR', 'CRP', 'LCR', 'SDL']
mutator.get_mutants_by_operator("CRP")  # 按算子筛选
```

**五类变异算子**（对齐 mutmut 默认算子集）：

| 算子 | 说明 | 替换规则 | 示例 |
|---|---|---|---|
| **ROR** | 关系运算符环替换 | `>`→`>=`→`<`→`<=`→`==`→`!=`→`is`→`is not`→`in`→`not in`→`>` | `a < b` → `a <= b` |
| **AOR** | 算术运算符环替换 | `+`→`-`→`*`→`/`→`%`→`**`→`+`；复合赋值 `+=`→`-=`→`*=`→`/=` | `a + b` → `a - b` |
| **CRP** | 常量值替换 | int / float / bool 定向替换（`1`→`0,-1,2`；`True`↔`False`；跳过 str/None） | `True` → `False` |
| **LCR** | 逻辑条件反转 | `if`/`while` 的 `test` 条件外包 `not (...)` | `if b == 0` → `if not (b == 0)` |
| **SDL** | 语句删除 | 保守策略：仅删除函数调用型 `Expr` 语句（如 `print()`），不删 Assign/Return/Raise/If/For | `print("debug")` → `# [DELETED]` |

**指标说明**：

- **变异杀死率 MS** = 被杀死的变异体数 / 总变异体数 × 100%
- 步骤19（变异结果解析）执行变异体对应的测试代码，更新每个 `MutationInfo.kill_status`（`alive` → `killed` / `equivalent`）
- **变更10**：暂不做等价变异体人工排除，MS 按全部生成变异体计算，局限性在实验分析中说明

**关键设计**：
- 自顶向下遍历 AST，先尝试算子后递归子节点，表达式节点（Compare / BinOp / Constant）即使嵌套在 Assign/Return 内部也能命中
- 所有变异基于 `copy.deepcopy`，原源码 AST 不被修改
- 变异体按 mutant_id 排序输出，保证可重现性
- SyntaxError 源码静默返回空列表（不抛异常）

**与其他步骤联动**：
- **步骤13（MutationInfo 模型 + build_mutation_prompt）**：`Mutator` 输出的 `list[MutationInfo]` 直接被 `FeedbackBuilder.build_batch_mutation_prompt(alive_mutants=...)` 消费
- **步骤19（变异结果解析）**：对每个变异体注入到源码中重跑 pytest，根据通过/失败更新 `kill_status`
- **步骤26（主流程状态机）**：主循环中"变异不足"路由将消费变异杀死率作为另一终止条件

#### 变异结果解析与测试执行器（mutation_tester）

`MutationTester`（步骤19）将步骤18 `Mutator` 生成的变异体**逐一注入源码、运行 pytest、判断杀死状态**，计算变异杀死率 MS：

```python
from modules.mutator import Mutator
from modules.mutation_tester import MutationTester

# 1. 生成变异体（步骤18）
mutator = Mutator()
mutants = mutator.generate_mutants(target_code)

# 2. 执行变异测试（步骤19）
tester = MutationTester()
summary = tester.run(target_code, test_code, mutants)

summary.total_mutants    # 10
summary.killed_count     # 5
summary.survived_count   # 5
summary.error_count      # 0
summary.mutation_score   # 50.0   (MS = 5/10 × 100%)

# 每个变异体的 kill_status 被就地更新
summary.results[0].mutant_id     # "M001"
summary.results[0].kill_status   # "killed" 或 "alive"

# 3. 格式化存活变异体供步骤20消费
survived = tester.format_for_feedback(summary)
# → [{"mutant_id": "M005", "operator": "LCR", ...}, ...]
```

**注入策略**（AST 级，不是字符串行替换）：

| 算子 | 注入方式 |
|---|---|
| ROR | 找到 `ast.Compare` 节点，替换 `ops[i]` 为 ROR_MAP 环后继 |
| AOR | 找到 `ast.BinOp` / `ast.AugAssign`，替换 `op` 为 AOR_MAP / AUGASSIGN_MAP 环后继 |
| CRP | 找到 `ast.Constant`，直接替换 `value`（用 `eval` 解析 mutated_code 字面量） |
| LCR | 找到 `ast.If` / `ast.While`，`.test = ast.UnaryOp(ast.Not(), test)` |
| SDL | 找到 `ast.Expr`（函数调用型），从 parent body 替换为 `ast.Pass()` |

注入流程：`parse → walk 找匹配节点(lineno + operator + astunparse 一致) → 应用变异 → astunparse 回源码`。找不到匹配节点时回退字符串子串替换（兜底）。

**杀死判定**：

| pytest 返回码 | 含义 | kill_status |
|---|---|---|
| 0 | 全部测试通过 | `"alive"`（变异体存活） |
| 1 | 有测试失败 | `"killed"`（变异体被杀死 ✅） |
| ≥ 2 | collection error / 内部错误 | `"error"`（执行异常） |

**MS 计算公式**（变更10：不做等价变异体排除）：
```
MS = killed_count / total_mutants × 100%
```

**关键设计**：
- **每个变异体独立临时目录 + 唯一文件名**（步骤17 import file mismatch 经验复用），互不干扰
- **SyntaxError 源码静默降级**：注入后源码能 parse 就跑，不能 parse 就计入 error_count
- **AST 注入失败兜底**：找不到匹配节点时回退到字符串子串替换（确保所有变异体都能被测试）

**与其他步骤联动**：
- **步骤18（Mutator）**：`MutationTester` 复用 `Mutator.ROR_MAP` / `AOR_MAP` / `AUGASSIGN_MAP` 类级常量
- **步骤20（变异反馈生成器）**：`format_for_feedback()` 只返回存活变异体，直接喂给 `FeedbackBuilder.build_batch_mutation_prompt(alive_mutants=...)`
- **步骤26（主流程状态机）**：主循环中"变异不足"路由将消费 `summary.mutation_score` 作为另一终止条件
- **变更8（消融开关）**：`enable_mutation_feedback=False` 时直接返回空结果，不执行任何测试

#### 变异反馈生成器（mutation_feedback）

`MutationFeedbackGenerator`（步骤20）是**模块4的收官组件**，消费步骤19 `MutationTester` 的存活变异体，调用步骤13 `FeedbackBuilder` 的 `build_mutation_prompt()` / `build_batch_mutation_prompt()` 生成 LLM 修复提示词：

```python
from modules.mutator import Mutator
from modules.mutation_tester import MutationTester
from modules.mutation_feedback import MutationFeedbackGenerator

# === 模块4完整闭环（三行搞定） ===
mutants  = Mutator().generate_mutants(target_code)
summary  = MutationTester().run(target_code, test_code, mutants)
feedback = MutationFeedbackGenerator().generate_from_test_result(
    summary, target_code, test_code
)
# feedback → "你是一个 Python 单元测试增强专家...变异体 M005 (LCR) 存活..."
```

**三种接口 + 三种输入格式**：

| 方法 | 输入 | 输出 | 场景 |
|---|---|---|---|
| `generate_from_test_result(summary, target, test)` | MutationTestSummary | 批量提示词（自动过滤 alive） | 一条龙，主流程最常用 |
| `generate_batch(mutants, target, test)` | list[MutationInfo] 或 list[dict] | 批量提示词 | 你已经自己筛好了存活变异体 |
| `generate_single(mutant, target, test)` | MutationInfo 或 dict | 单变异体提示词 | 只给 LLM 定向修一个 |

**输入格式适配**（dict 自动转 MutationInfo）：

步骤19 `MutationTester.format_for_feedback()` 返回 dict 列表，字段名与 `MutationInfo` 模型不同（`"killed_status"` vs `kill_status`）。`_dict_to_mutant()` 做了正确映射：

| dict 键 | MutationInfo 字段 |
|---|---|
| `"mutant_id"` | `mutant_id` |
| `"operator"` | `operator` |
| `"location"` | `location` |
| `"original_code"` | `original_code` |
| `"mutated_code"` | `mutated_code` |
| `"killed_status"` | `kill_status` |
| （无） | `is_equivalent = False`（默认） |

**消融开关**（变更8）：
```python
gen = MutationFeedbackGenerator(enable_mutation=False)
gen.generate_from_test_result(...)  # → "" 不做任何事情
gen.set_mode(True)                   # 运行时切换
```

**FeedbackBuilder 参数传递**：

调用步骤13 FeedbackBuilder 时会补齐 `test_code` / `target_code` 上下文（变异反馈不仅需要变异体信息，还需要当前测试代码和被测代码让 LLM 理解"为什么现在的测试杀不死这个变异体"）：

```python
# FeedbackBuilder.build_batch_mutation_prompt 签名：
# build_batch_mutation_prompt(test_code, target_code, alive_mutants, round_num=...)
```

**模块4至此完整**：

```
步骤18 Mutator              → generate_mutants() → list[MutationInfo]
步骤19 MutationTester       → run() → MutationTestSummary
                                ↓ (format_for_feedback 或直接 .results)
步骤20 MutationFeedbackGenerator → generate_*() → LLM 修复提示词
                                ↓
                     LLM 生成新测试用例（能杀死存活变异体）
                                ↓
                     回步骤19 再跑 → 新的 kill_status → 新的 MS
                                ↓
                     循环直到 MS 达标或变异反馈轮次耗尽
```

**与其他步骤联动**：
- **步骤13（FeedbackBuilder）**：`MutationFeedbackGenerator` 是对它的薄封装，补齐了"从 MutationTestSummary 提取存活变异体"和"输入格式适配"
- **步骤19（MutationTester）**：`generate_from_test_result()` 直接吃 `MutationTestSummary.results`，过滤 `kill_status == "alive"`
- **步骤26（主流程状态机）**：主循环中"变异不足"路由消费 `summary.mutation_score`，当 MS ≥ 目标阈值时退出循环

### 运行方式

```bash
# 确保 Ollama 已启动且模型已拉取
ollama serve
ollama pull qwen2.5-coder:3b

# 在 llm_test_gen/ 目录内运行（项目以本目录为源码根，模块用绝对导入）
cd llm_test_gen
python -m main
```

> 注意：不要从父目录运行 `python llm_test_gen/main.py`，会导致 `from config.config import ...` 导入失败。

### 后端一键切换（Ollama ↔ DeepSeek）

全部通过 `.env` 配置文件（放在 `llm_test_gen/` 目录下）切换，代码零改动：

**本地 Ollama（默认）**：
```bash
LLM_BASE_URL=http://localhost:11434/v1
LLM_API_KEY=ollama
LLM_MODEL_NAME=qwen2.5-coder:3b
```

**DeepSeek**：
```bash
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-你的key
LLM_MODEL_NAME=deepseek-chat
```

`llm_client` 使用 OpenAI 兼容 SDK，同一套代码适配所有 OpenAI 兼容端点。`get_llm_client()` 工厂函数自动读取配置创建客户端。

---

## 配置说明

配置由 `config/config.py` 的 Pydantic Settings 管理，支持从 `.env` 文件覆盖：

| `.env` 键 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `http://localhost:11434/v1` | API 基础地址 |
| `LLM_API_KEY` | `ollama` | API 密钥（Ollama 本地任意非空） |
| `LLM_MODEL_NAME` | `qwen2.5-coder:3b` | 模型名称 |
| `LLM_TEMPERATURE` | `0.1` | 生成温度（越低越确定） |
| `LLM_MAX_TOKENS` | `2048` | 单次最大输出 token |
| `LLM_TIMEOUT` | `60` | 请求超时（秒） |
| `ITER_MAX_EXEC_ROUNDS` | `5` | 执行反馈最大轮次 |
| `ITER_MAX_MUTATION_ROUNDS` | `3` | 变异反馈最大轮次 |
| `ITER_CONSECUTIVE_NO_IMPROVE_LIMIT` | `2` | 连续无提升终止轮次 |
| `FILTER_ENABLE_HALLUCINATION` | `true` | 启用幻觉过滤 |

## 环境依赖

- Python 3.10+
- [Ollama](https://ollama.com) 本地服务（默认模型 `qwen2.5-coder:3b`）
- 依赖安装：`pip install -r requirements.txt`

核心依赖：openai、ollama、pytest、coverage、pytest-cov、astunparse、pydantic、python-dotenv、fastapi、streamlit、scipy、pandas。

## 后续阶段规划

- ~~代码解析-基础~~（步骤9 已完成：函数名/参数/行数/标识符）
- ~~代码解析-分支与异常提取~~（步骤10 已完成：`branch_extractor.py`，`branches` / `raises` 结构化数据）
- ~~代码解析-圈复杂度计算与打标~~（步骤11 已完成：`complexity_calculator.py`，含功能类型标注，供变更12分组汇总）
- ~~执行反馈模板扩展~~（步骤12 已完成：ErrorCode 错误码 + 运行失败修复/覆盖率补充两套模板）
- ~~变异反馈模板~~（步骤13 已完成：单/批量变异反馈 + 等价变异体标记，变更10口径）
- ~~模板参数化改造~~（步骤14 已完成：`template_config.py` 集中管理约束/阈值/话术/开关）
- ~~报错解析与分级标注~~（步骤15 已完成：`error_parser.py`，复用 ErrorCode + map_error_to_code，新增 E303/Timeout 专项通道，变更13 七种映射表）
- ~~执行反馈生成器~~（步骤16 已完成：`executor.py`，ExecutionFeedbackGenerator，结合 ErrorParser 分级结果自动拼接反馈，基础版/扩充版切换，批量按严重程度排序）
- ~~覆盖率统计与分支定位~~（步骤17 已完成：`executor.py` 新增 CoverageAnalyzer，集成 coverage.py API，行覆盖率+分支覆盖率，未覆盖行映射到业务分支，输出供步骤12 build_coverage_prompt() 直接消费）
- ~~自研AST变异器~~（步骤18 已完成：`mutator.py`，Mutator 类，5 类算子对齐 mutmut，变更1 替代方案，MS 计算公式不变）
- ~~变异结果解析与测试执行~~（步骤19 已完成：`mutation_tester.py`，MutationTester，AST级注入→运行pytest→判断杀死状态→计算MS，变更8消融开关支持）
- ~~变异反馈生成器~~（步骤20 已完成：`mutation_feedback.py`，MutationFeedbackGenerator，三种输入格式适配 → 调用步骤13 build_mutation_prompt / build_batch_mutation_prompt → 变更8消融开关支持，**模块4收尾**）
- 覆盖率反馈整合（步骤21：将步骤17覆盖率结果与步骤16/20反馈整合，形成统一反馈；或进入模块5）
- 幻觉过滤六级规则（`hallucination_filter.py`）
- 联合筛选与覆盖率/杀死率指标
- 批量评测（100~120 目标方法，简单30% / 中等50% / 复杂20%）
- FastAPI 后端 + Streamlit 演示前端
