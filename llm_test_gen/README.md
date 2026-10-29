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
│   ├── mutator.py              # 🚧 自研 AST 变异（替代 mutmut）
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
- 变异测试模块（步骤18-20：`mutator.py` 自研 AST 变异，替代 mutmut；依赖步骤13的变异反馈模板输出）
- 幻觉过滤六级规则（`hallucination_filter.py`）
- 联合筛选与覆盖率/杀死率指标
- 批量评测（100~120 目标方法，简单30% / 中等50% / 复杂20%）
- FastAPI 后端 + Streamlit 演示前端
