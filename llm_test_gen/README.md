# LLM Unit Test Generator

基于大模型反馈闭环的 Python 单元测试自动生成与评估工具：自动生成测试 → 执行验证 → 双通道反馈精化（执行反馈 / 变异反馈）→ 幻觉过滤 → 覆盖—变异—规模联合筛选。

项目按《实验步骤_最终版》的 **67 步**流程推进，当前已完成 **步骤 1～32**（阶段一 + 阶段二全部模块）。

## 完成度总览

| 阶段 | 步骤 | 状态 |
|---|---|---|
| 一　基础设施与最小闭环 | 1～8 | ✅ 完成 |
| 二　核心能力模块 | 9～32 | ✅ 完成（解析 9-11 / Prompt 12-14 / 执行反馈 15-19 / 变异反馈 20-24 / 幻觉过滤 25-29 / 联合筛选 30-32） |
| 三　流程整合与 8 组基线 | 33～42 | 🚧 待实现（`core/pipeline.py` 为占位） |
| 四　评测集构建 | 43～47 | 🚧 待实现 |
| 五　全量实验与统计 | 48～55 | 🚧 待实现 |
| 六　消融与交叉验证 | 56～61 | 🚧 待实现 |
| 七　成果输出与合规 | 62～67 | 🚧 待实现 |

> 步骤编号以 `e:\files\llm-test-generator\实验步骤_最终版.md` 为准，本文档统一使用该编号。

## 核心能力

| # | 能力 | 对应步骤 | 模块 |
|---|---|---|---|
| 1 | 后端一键切换（Ollama / DeepSeek 等 OpenAI 兼容端点） | 1～2 | `config` + `llm_client` |
| 2 | **LLM 磁盘响应缓存** + **按样本 Token 记账** | 4 | `llm_client` |
| 3 | **实验记录、配置快照与断点续跑** | 8 | `core/recorder` + `models/record` |
| 4 | 代码解析：签名 / 标识符 / 分支异常 / 圈复杂度与打标 | 9～11 | `code_parser` / `branch_extractor` / `complexity_calculator` |
| 5 | 三套反馈模板 + 覆盖率补全模板 + 模板版本号 | 12～14 | `prompt_builder` / `feedback_builder` / `template_config` |
| 6 | **7 类结构化错误码归一化与严重度分级** | 15 | `error_parser` |
| 7 | 执行反馈生成（基础版 / 扩充版） | 16 | `executor` |
| 8 | 行 / 分支覆盖率统计与未覆盖分支定位 | 17 | `executor.CoverageAnalyzer` |
| 9 | **执行反馈闭环（B5）**：三重终止 + 最优回退 | 18～19 | `core/execution_loop` |
| 10 | 自研 AST 变异引擎（5 类算子，替代 mutmut） | 20 | `mutator` |
| 11 | 变异体注入执行、**抽样**、subprocess 超时、MS 计算 | 21～22 | `mutation_tester` |
| 12 | 变异反馈生成（基础版 / 扩展版） | 23 | `mutation_feedback` |
| 13 | **变异反馈闭环（B6）**：有效断言集过滤 + 双重终止 + 最优回退 | 24 | `core/mutation_loop` |
| 14 | **幻觉过滤 H1～H4 + 六级规则**，H2 回流 | 25～29 | `hallucination_filter` |
| 15 | **覆盖—变异—规模联合筛选（贪心）** | 30～32 | `selector` |
| 16 | B5 / B6 命令行统一入口 | 19、24 | `scripts/run_baseline.py` |

## 项目结构（五层架构）

> ✅ = 已实现　🚧 = 预留

```
llm_test_gen/
├── config/                       # 配置层（集中管理，业务代码零硬编码）
│   ├── config.py                 # ✅ Pydantic Settings（模型/迭代/过滤/筛选/路径）
│   ├── constants.py              # ✅ 常量、变异算子、幻觉规则、默认阈值
│   └── template_config.py        # ✅ 步骤14：约束/阈值/话术/开关集中配置
│
├── core/                         # 核心流程层
│   ├── test_runner.py            # ✅ pytest 封装与结果解析（subprocess）
│   ├── recorder.py               # ✅ 步骤8：运行目录、JSONL 记录、断点续跑
│   ├── execution_loop.py         # ✅ 步骤18-19：执行反馈闭环（B5）
│   ├── mutation_loop.py          # ✅ 步骤24：变异反馈闭环（B6）
│   └── pipeline.py               # 🚧 步骤33：主流程状态机
│
├── models/                       # 数据模型层
│   ├── context.py                # ✅ FunctionContext / BranchInfo / RaiseInfo
│   ├── result.py                 # ✅ 错误解析 / 执行反馈 / 覆盖率 / 变异结果模型
│   └── record.py                 # ✅ 步骤8：SampleRecord / RoundRecord / RunRecord
│
├── modules/                      # 能力模块层（纯输入输出、可单独开关）
│   ├── llm_client.py             # ✅ 步骤4：缓存 + Token 记账 + 后端切换
│   ├── prompt_builder.py         # ✅ 步骤5 / 14
│   ├── feedback_builder.py       # ✅ 步骤12 三套反馈模板
│   ├── error_parser.py           # ✅ 步骤15：19 类解析 + 7 类归一化
│   ├── executor.py               # ✅ 步骤16-17：反馈生成 + CoverageAnalyzer
│   ├── code_parser.py            # ✅ 步骤9
│   ├── branch_extractor.py       # ✅ 步骤10
│   ├── complexity_calculator.py  # ✅ 步骤11
│   ├── mutator.py                # ✅ 步骤20：AST 变异引擎
│   ├── mutation_tester.py        # ✅ 步骤21-22：注入执行、抽样、超时
│   ├── mutation_feedback.py      # ✅ 步骤23
│   ├── hallucination_filter.py   # ✅ 步骤25-29：H1～H4 + 六级规则
│   └── selector.py               # ✅ 步骤30-32：联合筛选
│
├── utils/
│   ├── logger.py                 # ✅ 步骤8：统一日志（控制台 + 文件）
│   └── helpers.py                # ✅ 步骤8：安全文件名、时间戳、JSON 兜底
│
├── scripts/
│   ├── run_baseline.py           # ✅ B5 / B6 运行入口
│   ├── verify_modules_1_2.py     # ✅ 解析模块验收
│   ├── verify_modules_3_4.py     # ✅ 执行 / 变异模块验收
│   ├── verify_modules_5_6.py     # ✅ 过滤 / 筛选模块验收
│   └── verify_steps_1_24.py      # ✅ 基础设施验收
│
├── outputs/                      # 运行时生成，勿手动编辑
│   ├── runs/                     # 每次实验的记录（records.jsonl / raw / .done）
│   ├── cache/                    # LLM 原始响应缓存
│   ├── logs/                     # 运行日志
│   ├── experiments/              # 实验原始数据
│   └── reports/                  # 评估报告
│
├── main.py                       # ✅ 最小闭环联调入口
├── requirements.txt
└── README.md
```

## 快速开始

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 配置（在 llm_test_gen/ 目录下创建 .env）
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-你的key
LLM_MODEL_NAME=deepseek-chat

# 3. 运行最小闭环（务必在 llm_test_gen/ 目录内运行）
cd llm_test_gen
python -m main
```

> 不要从父目录执行 `python llm_test_gen/main.py`，会导致 `from config.config import ...` 导入失败。

### 离线验收

```bash
cd llm_test_gen

python -m scripts.verify_modules_1_2      # 解析模块
python -m scripts.verify_modules_3_4      # 执行 / 变异模块
python -m scripts.verify_modules_5_6      # 幻觉过滤 / 联合筛选
python -m scripts.verify_steps_1_24       # 配置 / 记录 / 缓存 / 错误码 / 日志
```

四个脚本均为离线运行（不调 LLM、不联网），全部通过时退出码为 0。

> 注意：`verify_modules_3_4.py` 直接以脚本方式运行会因包路径报 `ModuleNotFoundError`，属于既有的 `sys.path` 问题，统一用 `python -m` 方式运行。

### 运行 B5 / B6 基线

```bash
python -m scripts.run_baseline --config B5 --target-file path/to/module.py --method func_name
python -m scripts.run_baseline --config B6 --target-file path/to/module.py --method func_name --test-file path/to/test_x.py
```

- `B5`：仅执行反馈闭环（最多 5 轮，Token 预算 8000，连续 2 轮无提升即停）
- `B6`：仅变异反馈闭环（最多 3 轮，连续 1 轮无提升即停）
- 不传 `--test-file` 时需要真实 LLM API；传入则可离线复跑已有测试
- 结果通过 `Recorder` 落盘，支持断点续跑

## 配置说明

配置由 `config/config.py` 的 Pydantic Settings 管理，全部支持 `.env` 覆盖。

### 模型与迭代

| `.env` 键 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `http://localhost:11434/v1` | API 基础地址 |
| `LLM_API_KEY` | `ollama` | API 密钥 |
| `LLM_MODEL_NAME` | `qwen2.5-coder:3b` | 模型名称 |
| `LLM_TEMPERATURE` | `0.2` | 生成温度（论文口径） |
| `LLM_MAX_TOKENS` | `2048` | 单次最大输出 token |
| `LLM_MAX_TOKEN_BUDGET` | `8000` | **单方法 Token 预算**（超预算终止迭代） |
| `LLM_TIMEOUT` | `60` | 请求超时（秒） |
| `LLM_ENABLE_RESPONSE_CACHE` | `true` | 磁盘响应缓存开关 |
| `ITER_MAX_EXEC_ROUNDS` | `5` | 执行反馈最大轮次 |
| `ITER_MAX_MUTATION_ROUNDS` | `3` | 变异反馈最大轮次 |
| `ITER_COVERAGE_THRESHOLD` | `0.9` | 覆盖率目标 |
| `ITER_KILL_RATE_THRESHOLD` | `0.8` | 变异杀死率目标 |
| `ITER_CONSECUTIVE_NO_IMPROVE_LIMIT` | `2` | 执行通道连续无提升终止轮次 |
| `ITER_MUTATION_CONSECUTIVE_NO_IMPROVE_LIMIT` | `1` | 变异通道连续无提升终止轮次 |
| `ITER_RANDOM_SEEDS` | `42,2024,2025` | 重复实验固定种子列表 |

### 幻觉过滤（步骤 25～29）

| `.env` 键 | 默认值 | 说明 |
|---|---|---|
| `FILTER_ENABLE_HALLUCINATION` | `true` | 过滤总开关 |
| `FILTER_RULE1_ENABLED` ～ `FILTER_RULE6_ENABLED` | `true` | 六条规则独立开关（供消融） |
| `FILTER_H2_ACTION` | `flag` | H2 处理动作：`flag` 标记回流 / `drop` 直接剔除 |
| `FILTER_CHECK_FICTIONAL_PATHS` | `true` | 规则6 路径存在性实测开关 |
| `FILTER_URL_ALLOW_LOCALHOST` | `true` | 规则6 放行 localhost / 127.0.0.1 |
| `FILTER_REDUNDANCY_THRESHOLD` | `0.8` | 规则3 冗余判定阈值 |
| `FILTER_ASSERTION_VALIDITY_CHECK` | `true` | 规则2 断言有效性检查开关 |

### 联合筛选（步骤 30～32）

| `.env` 键 | 默认值 | 说明 |
|---|---|---|
| `SELECT_ENABLE` | `true` | 联合筛选开关 |
| `SELECT_ALPHA` | `0.4` | 覆盖率权重 α |
| `SELECT_BETA` | `0.1` | 规模惩罚系数 β |
| `SELECT_BUDGET_TOKENS` | `8000` | 筛选 Token 预算 B |
| `SELECT_MAX_TESTS` | `30` | 最终测试用例数上限 |

### 路径

| `.env` 键 | 默认值 | 说明 |
|---|---|---|
| `LOG_DIR` | `outputs/logs` | 日志目录 |
| `LLM_CACHE_DIR` | `outputs/cache` | 响应缓存目录 |
| `RUNS_DIR` | `outputs/runs` | 实验记录目录 |

---

## 模块详解

### 1. LLM 客户端与 Token 记账（步骤 4）

```python
from modules.llm_client import get_llm_client

client = get_llm_client()
resp = client.generate_text(prompt)

resp.text                        # 生成文本
resp.token_usage.prompt_tokens    # 输入 token
resp.token_usage.completion_tokens
resp.token_usage.total_tokens
resp.cache_hit                   # 是否命中磁盘缓存

# 按样本累计（跨轮次）
client.begin_sample("sample_001")
client.end_sample()              # → {"prompt_tokens": ..., "completion_tokens": ..., "total_tokens": ...}
client.get_sample_tokens()
```

- **磁盘缓存键**：`sha256(模型名 + 温度 + max_tokens + prompt)`，命中时直接返回、不发网络请求
- 缓存文件落在 `outputs/cache/`，实验可复现且不重复计费

### 2. 实验记录与断点续跑（步骤 8）

```python
from core.recorder import Recorder, build_run_id
from models.record import SampleRecord, RoundRecord, RunRecord

rec = Recorder()
run_id = build_run_id(config_name="B8", seed=42)
rec.ensure_run(run_id, config_snapshot={...})
rec.append_round(run_id, round_record)       # 追加到 records.jsonl
rec.save_raw(run_id, "sample_001_r1", text)  # 保存原始 LLM 响应

rec.is_done(run_id, "sample_001", "B8")      # 断点续跑判断
rec.mark_done(run_id, "sample_001", "B8")
rec.load_records(run_id)
```

运行目录结构：`outputs/runs/{run_id}/`，含 `config_snapshot.json`、`records.jsonl`、`raw/`、`.done`。

三类记录模型：
- `SampleRecord`：样本元数据（project / commit / file / method / loc / cc / complexity_level / function_type）
- `RoundRecord`：单轮指标（SC / BC / ER / MS / HR / TC / seed / status / fail_reason）
- `RunRecord`：一次运行的整体汇总

### 3. 代码解析三件套（步骤 9～11）

```python
from modules.code_parser import CodeParser
from modules.branch_extractor import BranchExtractor
from modules.complexity_calculator import ComplexityCalculator

ctx = CodeParser(source_code).parse()
ctx.function_name; ctx.arguments; ctx.loc; ctx.identifiers   # 标识符集合含 import 名

BranchExtractor(source_code).extract()      # branches / raises
ComplexityCalculator(source_code).calculate()  # cc / complexity_level / function_type
```

> `ctx.identifiers` 是幻觉过滤规则 1 的判定基准，必须在此处保存完整。

### 4. 反馈模板（步骤 12～14）

`FeedbackBuilder` 提供四类模板：

| 方法 | 用途 |
|---|---|
| `build_fix_prompt()` | 运行失败修复（行号锚定 + 错误码 + 轮次） |
| `build_coverage_prompt()` | 覆盖率补充（未覆盖行 / 分支） |
| `build_mutation_prompt()` | 单变异体定向补强 |
| `build_batch_mutation_prompt()` | 批量存活变异体综合补强 |

所有约束话术、阈值、开关集中在 `config/template_config.py`，Prompt 附带 `prompt_version` 写入日志。

### 5. 7 类错误码归一化（步骤 15）

`error_parser` 保留原有 19 类细分错误码，并新增统一归一化层：

```python
from modules.error_parser import normalize_error_code

normalize_error_code("E001")   # → "SyntaxError"
normalize_error_code("E104")   # → "AttributeError"
```

| 归一化类别 | 严重度 | 说明 |
|---|---|---|
| `SyntaxError` | 致命 | 硬错误，走执行反馈 |
| `ImportError` | 致命 | 硬错误 |
| `AttributeError` | 致命 | 硬错误 |
| `NonExistentAPI` | 致命 | 调用了不存在的 API |
| `TypeError` | 严重 | 标准修复 |
| `AssertionError` | 轻微 | 定向断言修复 |
| `Timeout` | 轻微 | 超时通道 |

调度器（步骤 34）直接消费该归一化结果。

### 6. 执行反馈闭环 B5（步骤 18～19）

```python
from core.execution_loop import ExecutionLoop

loop = ExecutionLoop(target_code=code, sample=sample_record, config_name="B5", seed=42)
result = loop.run(initial_test_code)
```

- 三重终止：轮次上限 5 / Token 预算耗尽 / 连续 2 轮无提升
- 每轮写 `RoundRecord`
- **最优回退**：返回历史最优测试集，而非最后一轮

### 7. 变异引擎与执行（步骤 20～22）

```python
from modules.mutator import Mutator
from modules.mutation_tester import MutationTester

mutants = Mutator().generate_mutants(target_code)      # 5 类算子：ROR/AOR/CRP/LCR/SDL
summary = MutationTester().run(target_code, test_code, mutants, seed=42)
```

- 变异体按 AST 注入，非字符串替换；语法有效性校验 + 归一化去重
- **抽样**由 `template_config` 控制（`enable_mutation_sampling` / `mutation_sampling_ratio=0.3` / `mutation_sampling_min_count=20`），固定种子可复现
- 执行走 **subprocess + 超时**（`mutation_test_timeout_seconds`），不会因死循环挂住实验
- `MS = killed / total × 100%`（全变异体口径，等价变异体不做人工排除）

### 8. 变异反馈闭环 B6（步骤 24）

```python
from core.mutation_loop import MutationLoop

loop = MutationLoop(target_code=code, sample=sample_record, config_name="B6", seed=42)
result = loop.run(initial_test_code)
```

**有效断言集口径（重要）**：B6 要区分两种"不通过"——
- **不可执行**（collection error / 语法 / 导入 / 超时）：终止，`fail_reason = no_valid_oracle`
- **可执行但部分断言失败**：用 AST 剔除在原程序上失败的用例，只保留通过用例作为有效断言集再算 MS；否则失败断言会虚假杀死全部变异体

终止条件：最多 3 轮 / 杀死率达标 / 连续 1 轮无提升，另带最优回退。

### 9. 幻觉过滤（步骤 25～29）

```python
from modules.hallucination_filter import HallucinationFilter

result = HallucinationFilter(config=get_settings().filter).apply(
    target_context=ctx, test_code=test_code
)

result.kept_tests          # 保留用例
result.removed             # 剔除/合并（含规则编号与原因）
result.flagged             # H2 待补强（保留，回流变异通道）
result.stats               # 六规则逐项计数与占比
result.savings_rate        # ρ = 1 − Cost_after/Cost_before
result.hallucination_rate  # 可直接写入 RoundRecord.hr
```

四元定义与六级规则的映射（论文表 1）：

| 四元定义 | 规则 | 判定内容 | 动作 |
|---|---|---|---|
| H1 符号不存在 | 规则1 | 调用不存在的函数/类/变量、参数数量不匹配 | 硬剔除 |
| H1 扩展 | 规则4 | 导入了未声明的第三方依赖 | 硬剔除 |
| H1 扩展 | 规则6 | 硬编码不存在的路径 / 虚构 URL | 硬剔除 |
| H2 断言恒真 | 规则2 | 恒真断言、空断言、与被测逻辑无关 | **标记回流** |
| H2 扩展 | 规则5 | `pytest.raises` 类型与实际抛出异常不匹配 | **标记回流** |
| H3 重复测试 | 规则3 | 归一化后哈希相同 | 合并保留首条 |
| H4 不可达 | — | 测试体未调用被测方法（允许一层间接） | 硬剔除 |

**编排顺序固定**：H1 → H4 → H3 → H2。

### 10. 联合筛选（步骤 30～32）

```python
from modules.selector import CandidateTest, JointSelector

selector = JointSelector(config=get_settings().selection)
result = selector.select(candidates)
result.selected_tests          # 最终测试集
result.steps                   # 每步的边际收益与选择依据（供画收敛曲线）
result.to_dict()

comparison = selector.compare(before, after)   # 用例数 / MS / 覆盖率 / Token 变化
```

目标函数：

```
max  α·|∪cov(ti)| / L + (1−α)·|∪kill(ti)| / M − β·Σci / Σc
s.t. Σci·xi ≤ B
```

贪心策略：每轮选 `g_i / c̃_i` 最大的候选（边际收益 / 归一化成本），逐步累积，而不是算总分排序砍低分。

---

## 已知限制

1. 有效断言集过滤（B6）只支持顶层 `test_*` 函数；类方法 / 参数化用例无法安全切分时保守判为无效断言集。
2. 幻觉过滤参数数量检查只覆盖直接裸名调用，`obj.method(...)` 保守跳过。
3. 规则 4 对"从被测模块导入符号"的语句放行，不做跨模块依赖分析。
4. 规则 6 默认将 URL 判为虚构资源，仅放行 localhost / 127.0.0.1。
5. 过滤节约率 ρ 目前按测试代码字符数粗估，非真实 Token 计量，接真实记账后可复算。
6. `core/pipeline.py` 尚未实现，B5 / B6 目前只能分别通过 `run_baseline.py` 调用。

## 后续阶段规划

- 步骤 33～35：主流程状态机、R1～R4 启发式路由、B8 全流程串联
- 步骤 36～41：B1 Zero-shot、B2 CoT、B3 Pynguin、B4 人工上界、B7 MuTAP 式、统一实验编排入口
- 步骤 42：5 方法 × 8 组预实验（里程碑 M2）
- 步骤 43～47：6 个项目、120 个方法分层抽样与真值标注（里程碑 M3）
- 步骤 48～55：全量实验、双口径汇总、失败归因、分组统计、统计检验（里程碑 M4 / M5）
- 步骤 56～61：消融、参数敏感性、mutmut 交叉验证
- 步骤 62～67：Demo、图表、开源仓库、论文整合与投稿自查（里程碑 M6）
