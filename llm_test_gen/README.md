# LLM Unit Test Generator

基于大模型反馈闭环的 Python 单元测试自动生成与评估工具：自动生成测试 → 执行验证 → 双通道反馈精化（执行反馈 / 变异反馈）→ 幻觉过滤 → 覆盖—变异—规模联合筛选。

项目按《实验步骤_最终版》的 **67 步**流程推进，当前已完成 **步骤 1～59**（阶段一～五全部完成，阶段六 56～59 代码完成）：8 组基线 + 2 组消融（B9/B10）可在统一入口下运行，评测集已基于 6 个真实开源项目构建（120 主选 + 18 备用）。

**论文数据已全部跑完（2026-11-28），共两个基座，无第三个模型**：

- **`qwen-plus`**（阿里云百炼 OpenAI 兼容端点，关思考 `LLM_THINKING_BUDGET=0`）——三层全量（简单+中等+复杂）120 样本 × 10 配置（B1～B8 + B9/B10 消融，其中 B3/B4 不调 LLM）× 3 种子，**论文主表数据源**；
- **`minimax-m3.1-flash`**（WorkBuddy 积分通道本地代理）——简单层 + 复杂层 × 3 种子，**跨基座稳健性验证**（无中等层）。

早期 `qwen2.5-coder:3b` 仅用于链路自检，非论文数据。步骤 60（mutmut 交叉验证）暂缓。

**复现权威口径**：论文全部 p 值的唯一来源是 `scripts/stats_official.py` → `outputs/reports/significance_official.csv`（逐种子 `(sample_id, seed)` 配对、completed-only、含 HR、Wilcoxon + Cliff's δ + Holm-Bonferroni）；样本级取数一律走 `outputs/runs/<run_id>/samples/*.json`（不是 `records.jsonl`，那是轮次级；也不是汇总 CSV，多轮跑批下它可能只含最后一轮视图）。详见下方 [论文数据复现](#论文数据复现审稿人向2026-11-28)。旧的 `mid432_*` / `rerun_1121_*` 为历史中期检验，非论文主表口径，勿引。

## 完成度总览

| 阶段 | 步骤 | 状态 |
|---|---|---|
| 一　基础设施与最小闭环 | 1～8 | ✅ 完成 |
| 二　核心能力模块 | 9～32 | ✅ 完成（解析 9-11 / Prompt 12-14 / 执行反馈 15-19 / 变异反馈 20-24 / 幻觉过滤 25-29 / 联合筛选 30-32） |
| 三　流程整合与 8 组基线 | 33～42 | ✅ 完成（主流程状态机 + R1～R4 路由 + B1～B8 + 统一编排入口） |
| 四　评测集构建 | 43～47 | ✅ 完成（项目初选 → 可行性验证 → 方法提取 → 分层抽样 120 → 真值标注草案） |
| 五　全量实验与统计 | 48～54 | ✅ 完成（缺陷集 / 批量开关 / 汇总 / 检验 / 成本）；49 全量已跑完（qwen-plus 三层 3 种子 + minimax 两层 3 种子） |
| 五　论文结果填充 | 55 | ✅ 完成（表 3～7 已按 qwen-plus 主表填充；正式统计见 `stats_official.py`） |
| 六　消融与交叉验证 | 56～59 | ✅ 代码完成（B9/B10 消融 / 贡献分解 / α 敏感性）；60 暂缓，61 待数据 |
| 七　成果输出与合规 | 62～67 | 🚧 待实现（论文初稿 / 英文稿 / 图 1 / 投稿信 / 自查清单已备，见仓库根） |

> 步骤编号以 `e:\files\llm-test-generator\实验步骤_最终版.md` 为准，本文档统一使用该编号。

## 核心能力

| # | 能力 | 对应步骤 | 模块 |
|---|---|---|---|
| 1 | 后端一键切换（Ollama / MiniMax / 豆包等 OpenAI 兼容端点） | 1～2 | `config` + `llm_client` |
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
| 17 | **主流程状态机**（生成→过滤→验证→诊断→路由→精化→筛选） | 33、35 | `core/pipeline.py` |
| 18 | **双通道启发式路由 R1～R4** | 34 | `core/router.py` |
| 19 | **8 组基线 B1～B8**（同一 profile 表驱动） | 36～40 | `config/profiles.py` |
| 20 | **统一实验编排入口**（批量 / 多种子 / 断点 / CSV） | 41 | `scripts/run_experiment.py` |
| 21 | 阶段三离线验收（FakeLLM，5 方法 × 8 组） | 42 | `scripts/verify_phase3.py` |
| 22 | **项目下载 / 校验 / 可行性验证**（sdist + sha256，备选替换） | 43～44 | `modules/project_registry.py` |
| 23 | **公开方法批量提取与打标**（loc / cc / 等级 / 功能类型） | 45 | `modules/project_scanner.py` |
| 24 | **分层抽样 + 失败余量**（30/50/20，项目配额，120 或 500 可切换） | 46 | `modules/dataset_builder.py` |
| 25 | **真值标注草案 + 20% 分层复核** | 47 | `modules/ground_truth.py` |
| 26 | 评测集构建统一入口（`--mode smoke/full`、`--target-size`、`--offline`） | 43～47 | `scripts/build_dataset.py` |
| 27 | **规则化受控缺陷注入**（4 场景，与变异算子不同源） | 48 | `modules/defect_injector.py` |
| 28 | **DR / Precision / F1 计算**（缺陷版本检出 + 原始版本误报） | 48 | `modules/defect_evaluator.py` |
| 29 | 受控缺陷集构建入口（分层轮询 + 人工确认表） | 48 | `scripts/build_defect_set.py` |
| 30 | **多维批量开关**（`--limit/--sample-ids/--complexity/--projects`）+ 运行 manifest | 49 | `scripts/run_experiment.py` |
| 31 | **双口径汇总 + 失败归因 + 分组统计** | 50～52 | `scripts/aggregate_results.py` |
| 32 | **Wilcoxon + Cliff's δ + Holm-Bonferroni**（B4 不进检验） | 53 | `scripts/statistical_tests.py` |
| 33 | **成本分析**（TC / 每 1pp MS 的 token / 节约率 ρ） | 54 | `scripts/cost_analysis.py` |
| 34 | **消融配置 B9（w/o HF）/ B10（w/o 筛选）**，派生自 B8 | 56～57 | `config/profiles.py` |
| 35 | **贡献分解**（B8 相对 B7 的增益拆为 HF/筛选/调度三块） | 58 | `scripts/contribution_decomp.py` |
| 36 | **α 参数敏感性扫描** + 调度规则敏感性（monkeypatch 扩展点） | 59 | `scripts/run_sensitivity.py` |

## 项目结构（五层架构）

> ✅ = 已实现　🚧 = 预留

```
llm_test_gen/
├── config/                       # 配置层（集中管理，业务代码零硬编码）
│   ├── config.py                 # ✅ Pydantic Settings（模型/迭代/过滤/筛选/路径）
│   ├── constants.py              # ✅ 常量、变异算子、幻觉规则、默认阈值
│   ├── template_config.py        # ✅ 步骤14：约束/阈值/话术/开关集中配置
│   ├── profiles.py               # ✅ 步骤33-42：B1～B8 唯一配置表 + 统一择优权重
│   ├── dataset.py                # ✅ 步骤43-47：候选项目表 + DATASET_* 开关
│   └── experiment.py             # ✅ 步骤48-54：缺陷场景白名单 / 分组边界 / EXP_* 开关
│
├── core/                         # 核心流程层
│   ├── test_runner.py            # ✅ pytest 封装与结果解析（subprocess）
│   ├── recorder.py               # ✅ 步骤8：运行目录、JSONL 记录、断点续跑
│   ├── execution_loop.py         # ✅ 步骤18-19：执行反馈闭环（B5）
│   ├── mutation_loop.py          # ✅ 步骤24：变异反馈闭环（B6）
│   ├── router.py                 # ✅ 步骤34：双通道启发式路由 R1～R4
│   ├── metrics.py                # ✅ 步骤41-42：八组共用的统一指标函数
│   └── pipeline.py               # ✅ 步骤33/35：主流程状态机（B8 全流程）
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
│   ├── selector.py               # ✅ 步骤30-32：联合筛选
│   ├── pynguin_runner.py         # ✅ 步骤38：B3 Pynguin 生成与结果转换
│   ├── manual_test_loader.py     # ✅ 步骤39：B4 人工测试加载
│   ├── project_registry.py       # ✅ 步骤43-44：sdist 下载 / 解压 / sha256 / 可行性验证
│   ├── project_scanner.py        # ✅ 步骤45：公开方法提取与复杂度打标
│   ├── dataset_builder.py        # ✅ 步骤46：分层抽样 + 项目配额 + 失败余量
│   ├── ground_truth.py           # ✅ 步骤47：标注草案与 20% 复核样本
│   ├── defect_injector.py        # ✅ 步骤48：规则化缺陷注入（4 场景，AST + diff）
│   └── defect_evaluator.py       # ✅ 步骤48：DR / Precision / F1 计算
│
├── utils/
│   ├── logger.py                 # ✅ 步骤8：统一日志（控制台 + 文件）
│   └── helpers.py                # ✅ 步骤8：安全文件名、时间戳、JSON 兜底
│
├── scripts/
│   ├── run_baseline.py           # ✅ B5 / B6 单独运行入口
│   ├── run_experiment.py         # ✅ 步骤41：B1～B8 统一编排入口
│   ├── build_dataset.py          # ✅ 步骤43-47：评测集构建统一入口
│   ├── build_defect_set.py       # ✅ 步骤48：受控缺陷集构建
│   ├── aggregate_results.py      # ✅ 步骤50-52：双口径汇总 / 失败归因 / 分组统计
│   ├── statistical_tests.py      # ✅ 步骤53：Wilcoxon + Cliff's δ + Holm 校正
│   ├── cost_analysis.py          # ✅ 步骤54：成本分析
│   ├── contribution_decomp.py    # ✅ 步骤58：贡献分解（HF / 筛选 / 调度）
│   ├── run_sensitivity.py        # ✅ 步骤59：α 扫描 + 调度规则敏感性
│   ├── verify_phase3.py          # ✅ 步骤42：阶段三离线验收（FakeLLM）
│   ├── verify_phase4.py          # ✅ 步骤43-47：阶段四离线验收
│   ├── verify_phase5.py          # ✅ 步骤48-54：阶段五离线验收（43 项）
│   └── verify_phase6.py          # ✅ 步骤56-59：阶段六离线验收（35 项）
│   ├── verify_modules_1_2.py     # ✅ 解析模块验收
│   ├── verify_modules_3_4.py     # ✅ 执行 / 变异模块验收
│   ├── verify_modules_5_6.py     # ✅ 过滤 / 筛选模块验收
│   └── verify_steps_1_24.py      # ✅ 基础设施验收
│
├── outputs/                      # 运行时生成，勿手动编辑
│   ├── dataset/                  # 评测集产物（eval_set_*.csv / inventory / 标注 / manifest）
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

# 2. 配置（在 llm_test_gen/ 目录下创建 .env；论文主表用 qwen-plus，见下方配置示例）
#    密钥不要写进仓库，只放本地 .env（已被 .gitignore 忽略）
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
LLM_API_KEY=<你的阿里云百炼按量付费 key>
LLM_MODEL_NAME=qwen-plus
LLM_THINKING_BUDGET=0          # 关思考：论文主表口径
# LLM_REASONING_EFFORT=low     # 关思考时注释掉，不要下发

# 3. 运行最小闭环（务必在 llm_test_gen/ 目录内运行）
cd llm_test_gen
python -m main
```

> 不要从父目录执行 `python llm_test_gen/main.py`，会导致 `from config.config import ...` 导入失败。

### 数据与凭据准备（clone 后的第一步）

仓库**不包含**以下资产，克隆后需按下表补齐，否则实验会以 `skipped` 或 `failed` 落盘：

| 资产 | 是否入库 | 作用 | 补齐方式 |
|---|---|---|---|
| `.env` | ❌ | 模型端点与密钥（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL_NAME` / `LLM_TIMEOUT`） | 新建并填写；仓库不含任何密钥 |
| `data/projects/` | ❌ | 6 个开源项目固定版本源码（B3/B4 与全部 LLM 组共用） | `python -m scripts.build_dataset --mode full`，或整体拷贝；见 [data/projects/README.md](data/projects/README.md) |
| `data/manual_tests/` | ❌ | B4 人工测试上界产物（仅 `manual_tests_manifest.json` 入库） | `python -m scripts.extract_manual_tests`，或整体拷贝；见 [data/manual_tests/README.md](data/manual_tests/README.md) |
| `outputs/dataset/` | ❌ | 评测集（`eval_set_120.csv` / `inventory.csv` / `projects.json`） | 由 `build_dataset` 生成 |
| `outputs/runs/`、`outputs/reports/`、`outputs/cache/` | ❌ | 运行记录、汇总报告、LLM 响应缓存 | 运行后生成；跨机器迁移时按需拷贝 |

配置示例（全部参数在 `.env`，不改代码）。**论文主表 = qwen-plus 关思考**；MiniMax 配置为跨基座验证的历史口径，一并保留供复现：

```bash
# ---- 论文主表：qwen-plus（阿里云百炼，关思考）----
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
LLM_API_KEY=<你的阿里云百炼按量付费 key>
LLM_MODEL_NAME=qwen-plus
LLM_THINKING_BUDGET=0
# LLM_REASONING_EFFORT=low    # 关思考时注释掉
LLM_TIMEOUT=600
LLM_CALL_DEADLINE=300
LLM_ENABLE_RESPONSE_CACHE=false

# ---- 跨基座验证：MiniMax-M3.1-Flash（WorkBuddy 积分通道本地代理，历史口径）----
# 需先启动代理：cd wb_llm_proxy && node proxy.js
# LLM_BASE_URL=http://127.0.0.1:8756/v1
# LLM_API_KEY=<本地代理 key>
# LLM_MODEL_NAME=minimax-m3.1-flash
# LLM_REASONING_EFFORT=low
# LLM_THINKING_BUDGET=16000
```

#### 迁移到 Linux 服务器

`.venv` 不能跨平台复用，目标机器需重建环境（`pynguin==0.48.0` 要求 Python 3.10）：

```bash
python3.10 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

迁移时建议「代码走 Git、数据走打包」，避免逐文件传输：

```bash
# 本地打包被忽略的资产
tar -czf data.tar.gz -C llm_test_gen data
scp data.tar.gz .env user@server:~/llm-test-generator/test-generator/

# 服务器解压
tar -xzf data.tar.gz -C ~/llm-test-generator/test-generator/llm_test_gen/
chmod 600 .env
```

长任务请放在 `tmux` 会话中执行，避免 SSH 断连中断实验；运行前先验证目标机器可访问
`LLM_BASE_URL`（内网/代理环境常见的失败点）。

> 论文可复现性小节需如实写明：项目来源为 PyPI sdist（固定版本 + sha256）、模型确切版本与调用日期、种子集合、以及上述资产的重建脚本——这几项是审稿人判断可复现性的直接依据。

### 离线验收

```bash
cd llm_test_gen

python -m scripts.verify_modules_1_2      # 解析模块
python -m scripts.verify_modules_3_4      # 执行 / 变异模块
python -m scripts.verify_modules_5_6      # 幻觉过滤 / 联合筛选
python -m scripts.verify_steps_1_24       # 配置 / 记录 / 缓存 / 错误码 / 日志
python -m scripts.verify_phase3           # 主流程 / 路由 / B1～B8 全流程
python -m scripts.verify_phase4           # 评测集构建 / 分层抽样 / 标注 / 单方法 Pipeline
python -m scripts.verify_phase5           # 缺陷注入 / DR-F1 / 批量开关 / 汇总 / 检验 / 成本
python -m scripts.verify_phase6           # 消融 B9/B10 / 贡献分解 / α 敏感性 / 调度规则敏感性
```

八个脚本均为离线运行（不调 LLM、不联网），全部通过时退出码为 0。

> 注意：`verify_modules_3_4.py` 直接以脚本方式运行会因包路径报 `ModuleNotFoundError`，属于既有的 `sys.path` 问题，统一用 `python -m` 方式运行。

### 运行 B1～B8 实验

```bash
# 单样本
python -m scripts.run_experiment --config B8 --target-file path/to/module.py --method func_name --seed 42

# 批量 + 多种子
python -m scripts.run_experiment --config B8 --samples samples.csv --seeds 42,2024,2025

# 只打印将要执行的任务清单
python -m scripts.run_experiment --config B1 --samples samples.csv --dry-run
```

八组配置：

| 组 | 含义 | 开启内容 |
|---|---|---|
| B1 | Zero-shot | 单轮生成，无反馈 / 过滤 / 筛选 |
| B2 | CoT | 同 B1，仅初始 Prompt 加思维链引导 |
| B3 | Pynguin | 外部工具生成，不调 LLM（TC=0） |
| B4 | 人工测试上界 | 读取 `data/manual_tests/`，不调 LLM（TC=0） |
| B5 | 仅执行反馈 | 执行闭环（≤5 轮） |
| B6 | 仅变异反馈 | 变异闭环（≤3 轮） |
| B7 | MuTAP 式 | 变异闭环近似实现，`approx_sota=True` |
| B8 | 本文完整方法 | 过滤 + 双通道路由 + 执行/变异闭环 + 联合筛选（总轮次≤8） |

- 八组共用同一评测集、同一模型、同一种子、同一指标函数、同一变异体池
- **多轮择优统一采用四指标等权（SC/BC/ER/MS 各 0.25）**，不因组而异
- 结果按样本落盘并汇总为 CSV，支持断点续跑与 `--force` 强制重跑
- `run_id` 追加模型标识（如 `2026-11-27_B8_42_qwen-plus`），汇总 CSV 增加 `model` 列；换基座后不会因同名 run 被断点续跑误判为「已完成」
- **`run_id` 首段默认是当天日期，跨零点重跑会新建目录、断点失效**。跑跨天/多轮长任务时建议设固定批次名：`export JEMF_RUN_BATCH=qwenplus_full`（或用 `deploy/run_batch.sh` 的 `BATCH=qwenplus_full`），run_id 首段变为该批次名（如 `qwenplus_full_B8_42_qwen-plus`），整批实验始终落在同一目录。不设置则完全保持旧行为（当天日期）。优先级：显式 `batch_name` 参数 > 环境变量 > 显式 `date` > 当天日期

### 单方法全链路冒烟（步骤 1～47）

用于验证「生成 → 执行 → 覆盖 → 变异 → 反馈 → 路由 → 筛选 → 记录」整条编排链路，**不产出论文数据**（单方法无法做统计检验，Wilcoxon 双侧至少需 n≥6）。

```bash
cd llm_test_gen

# 1) 只列任务，不调用模型
python -m scripts.run_experiment --config all \
  --target-file "data/projects/sqlparse-0.5.3/sqlparse/engine/grouping.py" \
  --method group_over --seed 42 --dry-run

# 2) 真实跑：1 个方法 × 8 组配置
python -m scripts.run_experiment --config all \
  --target-file "data/projects/sqlparse-0.5.3/sqlparse/engine/grouping.py" \
  --method group_over --seed 42 --force
```

历史冒烟结果（`outputs/reports/experiment_summary_20261107_164633.csv`，当时使用本地模型 `qwen2.5-coder:3b`，非论文数据；论文数据由当前主模型 MiniMax-M3.1-Flash 产出）：

| 组 | 状态 | SC | BC | ER | MS | HR | TC | 轮次 |
|---|---|---|---|---|---|---|---|---|
| B1 Zero-shot | completed | 0.5385 | 0.3333 | 1.0000 | 1.0000 | 0.7500 | 1404 | 1 |
| B2 CoT | completed | 0.5385 | 0.3333 | 1.0000 | 0.0000 | 0.8333 | 1882 | 1 |
| B3 Pynguin | skipped | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| B4 人工测试 | skipped | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| B5 执行反馈 | completed | 0.5385 | 0.3333 | 1.0000 | 1.0000 | 0.7500 | 11486 | 3 |
| B6 变异反馈 | completed | 0.5385 | 0.3333 | 1.0000 | 1.0000 | 0.7500 | 1404 | 1 |
| B7 MuTAP 式 | completed | 0.5385 | 0.3333 | 1.0000 | 1.0000 | 0.7500 | 1404 | 1 |
| B8 本文方法 | completed | 0.5385 | 0.3333 | 1.0000 | 1.0000 | 0.0000 | 10974 | 4 |

说明：

- B3 未安装 Pynguin、B4 缺少 `data/manual_tests/` 时按 `skipped` 落盘，不中断编排（正式实验前需补齐这两组数据）
- B8 幻觉率 0 且变异得分 1.0，说明联合筛选确实筛掉了未通过验证的候选；B2 的 MS=0 属小模型生成质量问题，非链路故障
- 冒烟数据仅用于链路自检，结论性比较需等阶段五的 120 方法 × 3 种子

#### 冒烟阶段修复的三处链路缺陷

| 问题 | 现象 | 修复 |
|---|---|---|
| 被测代码缺少模块上下文 | 拼接执行时 `@recurse(sql.Over)` 触发 `NameError: recurse`，全部用例收集失败 | `extract_method_source` 补入模块级 `import`、顶层包 `import` 与项目根 `sys.path` 引导 |
| 测试模块拿不到被测模块全局符号 | 生成用例引用 `sqlparse` / `T` 时报 `NameError` | `CoverageAnalyzer._prepare_test_code` 在具名导入后追加 `from target import *` |
| 本地小模型超时 | 3B 模型单次生成常超过 60s，重试 3 次后判失败 | `LLM_TIMEOUT` 默认值 60 → 300 秒（仍可用环境变量覆盖） |

另：`valid_line_numbers` 已剔除补入的模块级 `import` 行，避免 SC 分母被稀释。

### 运行 B5 / B6 单独入口

```bash
python -m scripts.run_baseline --config B5 --target-file path/to/module.py --method func_name
python -m scripts.run_baseline --config B6 --target-file path/to/module.py --method func_name --test-file path/to/test_x.py
```

- `B5`：仅执行反馈闭环（最多 5 轮，Token 预算 8000，连续 2 轮无提升即停）
- `B6`：仅变异反馈闭环（最多 3 轮，连续 1 轮无提升即停）
- 不传 `--test-file` 时需要真实 LLM API；传入则可离线复跑已有测试
- 结果通过 `Recorder` 落盘，支持断点续跑

### 构建评测集（步骤 43～47）

一条命令完成"项目初选 → 可行性验证 → 方法提取 → 分层抽样 → 真值标注草案"，全过程**不调用模型、不消耗 Token**：

```bash
cd llm_test_gen

python -m scripts.build_dataset --mode smoke                  # 内置玩具项目，1 个方法（验证链路）
python -m scripts.build_dataset --mode full --target-size 120 # 真实 6 项目，120 主选 + 18 备用
python -m scripts.build_dataset --mode full --target-size 500 # 扩到 500 个方法
python -m scripts.build_dataset --mode full --offline         # 离线，只用本地已解压项目
```

产物（`outputs/dataset/`）：

| 文件 | 内容 |
|---|---|
| `projects.json` | 6 个项目来源、版本、sha256、许可证、loc、自带测试状态 |
| `inventory.csv` | 候选方法池（当前 797 条，目标 ≥200） |
| `eval_set_{N}.csv` | 评测集：主选 N + 备用（`is_backup=true`），字段对齐 `SampleRecord` |
| `annotation_draft.csv` | 真值标注草案（预期行为 / 边界条件 / 异常类型） |
| `review_sample.csv` | 20% 分层复核样本 |
| `manifest.json` | 项目 / 方法池 / 抽样分布 / 标注四段汇总与 `shortage` 记录 |

当前真实产物：6 个项目（more-itertools、python-dateutil、sqlparse、pyparsing、click、packaging），候选池 797 条，`eval_set_120.csv` 共 138 行（主选 120 + 备用 18），主选分层 简单 36 / 中等 60 / 复杂 24，每项目 20 条。

后续批量扩样只改开关，不改业务代码（`.env` 或命令行均可）：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DATASET_MODE` | `smoke` | `smoke` / `full` |
| `DATASET_TARGET_SIZE` | `120` | 主选样本量（120 / 500 直接切换） |
| `DATASET_SEED` | `42` | 分层抽样种子 |
| `DATASET_SAMPLE_RATIO` | `1.15` | 失败余量放大比例（10%～20%） |
| `DATASET_REVIEW_RATIO` | `0.2` | 标注复核比例 |
| `DATASET_OFFLINE` | `false` | 只用本地已解压项目 |
| `DATASET_PROJECT_ROOT` | `data/projects` | 项目源码目录 |
| `DATASET_OUTPUT_DIR` | `outputs/dataset` | 产物目录 |
| `DATASET_PYPI_INDEX` | 清华镜像 simple | sdist 下载源 |
| `DATASET_INVENTORY_MIN` | `200` | 候选池下限 |

> 项目来源说明：GitHub 在当前网络不可达，改用 **PyPI sdist（清华镜像）+ 固定版本 + sha256** 作为可复现锚点，清单中标注 `source=pypi_sdist`；论文复现说明需如实写明。

### 受控缺陷集（步骤 48）

```bash
cd llm_test_gen

python -m scripts.build_defect_set --dry-run        # 预览可注入样本与场景匹配
python -m scripts.build_defect_set --size 25        # 从 120 主选分层抽 25 个注入
```

- 4 类缺陷场景：空输入（守卫分支整支删除）/ 极值（比较边界数值偏移）/ 异常路径（raise 删除）/ 浮点精度（去 round、isclose 退化为 ==）
- 与变异引擎**不同源**：变异算子是"运算符环替换 / 常量替换"，缺陷注入是"数值偏移 / 分支与 raise 删除 / 去包装"，避免 DR 与 MS 循环论证
- 产物在 `outputs/defects/`：`<sample_id>_defect.py` 缺陷版本、`defects_manifest.json`（含 unified diff）、`review_checklist.csv`（人工确认表，`confirmed` 列待填）
- DR/F1 口径：缺陷版本上测试失败 = 检出；原始版本上失败 = 误报；DR = 检出 / 注入总数，F1 由 DR 与 Precision 计算（`modules/defect_evaluator.py`）

### 批量运行与多维开关（步骤 49）

```bash
# 全量：120 主选 × 8 组 × 3 种子
python -m scripts.run_experiment --config B1,B2,B3,B4,B5,B6,B7,B8 --seeds 42,2024,2025

# 多维筛选（可组合，--sample-ids 优先级最高）
python -m scripts.run_experiment --config B8 --limit 20
python -m scripts.run_experiment --config B8 --complexity complex --projects sqlparse,click
python -m scripts.run_experiment --config B8 --sample-ids "sqlparse::sqlparse/__init__.py::format"
python -m scripts.run_experiment --config B8 --include-backup   # 含 18 个备用样本
```

- `--samples` 缺省指向 `outputs/dataset/eval_set_120.csv`，自动按 file 列从 `data/projects/` 提取被测方法源码
- 每次运行写 `outputs/experiments/<run_id>/manifest.json`（模型名 / 配置 / 种子 / 筛选条件）与 `failures.csv`（按 fail_reason 分类）；失败不中断整体，断点续跑跳过已完成任务
- **`--output-csv` 是累积合并写**（2026-11-28 修复）：`run_batch.sh` 多轮循环每轮复用同一个 CSV，脚本按样本主键 `(config, seed, sample_id)` 读回旧行 + 合并本轮结果再写回，主键相同的新行覆盖旧行。因此**跑完的 CSV 含全部轮次**，不会再出现"只剩最后一轮视图"的残缺文件（旧版每轮 `open("w")` 覆盖，曾导致全量 CSV 只剩 B9/B10）
- 跨天/多轮长任务配合 `BATCH=<固定批次名> bash deploy/run_batch.sh` 固定 run 目录，避免断点失效（见上一条 run_id 说明）

### 统计与成本分析（步骤 50～54）

```bash
python -m scripts.aggregate_results                 # summary_all / summary_success / failure_attribution / group_by_loc / group_by_cc
python -m scripts.statistical_tests                 # significance.csv（B8 vs 各 primary 配置）
python -m scripts.cost_analysis                     # cost_analysis.csv（TC / 每 1pp MS 成本 / 节约率 ρ）
```

- 双口径汇总：全样本 + 仅 `status=completed` 成功样本
- 统计检验：配对单位 = 同一 sample_id 的 3 种子均值；Wilcoxon 双侧 + Cliff's δ + Holm-Bonferroni 校正；B4 人工上界自动排除；方差为 0 或样本不足时如实记录 skipped
- 分组边界：cc ≤5 / 5-10 / >10；loc ≤10 / ≤25 / >25（`EXP_LOC_*` 可覆盖）

### 消融、贡献分解与敏感性（步骤 56～59）

```bash
# 消融：B9（关幻觉过滤）/ B10（关联合筛选），与 B8 同口径跑
python -m scripts.run_experiment --config B9 --limit 20
python -m scripts.run_experiment --config B10 --limit 20

# 贡献分解：B8 相对 B7 的增益拆为 HF / 联合筛选 / 调度三块
# 主表口径必须显式指定基座与日期，否则会跨基座混算（bug #2026-12-01 已修）
python -m scripts.contribution_decomp --model qwen-plus --date 2026-11-27

# α 敏感性扫描（同一样本 × α∈{0.2..0.6}，子进程隔离 RUNS_DIR）
python -m scripts.run_sensitivity --limit 5 --dry-run
python -m scripts.run_sensitivity --sample-ids s1,s2 --alphas 0.2,0.3,0.4,0.5,0.6

# 调度规则敏感性演示（monkeypatch HARD_ERROR_CODES）
python -m scripts.run_sensitivity --hard-error-set "SyntaxError,ImportError" --dry-run
```

- **B9 / B10 派生自 B8**：B9 仅 `enable_filter=False`，B10 仅 `enable_joint_selection=False`，其余开关与 B8 一致；`primary_comparison=False`，自动排除在主对比显著性检验之外
- 贡献分解口径：`total_gain = MS_B8 − MS_B7`；`hf = MS_B8 − MS_B9`；`selection = MS_B8 − MS_B10`；`routing = total_gain − hf − selection`（残差归因于调度/双反馈协同，论文需说明为加减分解的近似归因）
- 百分比分母为 B8 水平而非 `total_gain`：后者接近 0 时会产生 −542% 一类无意义的数值。对 HR/TC 这类越低越好的指标，贡献为负表示 B8 更优；对 MS/SC 越高越好的指标，贡献为负表示消融版本更优（如 MS 的 `hf_contrib=-0.034`，因关过滤的 B9 保留了少量能杀变异体的测试，与论文 4.5 节"幻觉过滤有代价"的定性结论一致）
- 必须传 `--model` 与 `--date` 限定单基座单批次；不传时脚本会警告"多个基座混合分解不可解释"。修复前曾把 11-20~11-25 的 minimax 与 11-27 的 qwen 混算（4787 条），修复后主表口径为 2350 条
- α 扫描通过子进程设 `SELECT_ALPHA` 环境变量实现，各 α 记录分到 `outputs/runs_sensitivity/alpha_<α>/` 隔离，避免 run_id 冲突

EXP_* 开关（`config/experiment.py`，`.env` 可覆盖）：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `EXP_DEFECT_SET_SIZE` | `25` | 缺陷集抽样规模（20～30 区间） |
| `EXP_DEFECT_SEED` | `42` | 缺陷抽样种子 |
| `EXP_DEFECT_SCENARIOS` | 全部 4 类 | 缺陷场景白名单（逗号分隔） |
| `EXP_LOC_SMALL_MAX` / `EXP_LOC_MEDIUM_MAX` | `10` / `25` | loc 分组边界 |
| `EXP_DEFECTS_DIR` | `outputs/defects` | 缺陷集目录 |
| `EXP_REPORTS_DIR` | `outputs/reports` | 报告目录 |

## 论文数据复现（审稿人向，2026-11-28）

本节给出论文表 3～7 与全部显著性检验的**完整可复现路径**。论文只用了两个基座，无第三个模型、未跑辅助模型。

### 1. 数据版图（唯一口径）

| 基座 | 端点 | 层 | 配置 | 种子 | 角色 |
|---|---|---|---|---|---|
| `qwen-plus` | 阿里云百炼 compatible-mode，关思考 | 简单 + 中等 + 复杂 | B1～B8 + B9/B10（B3/B4 不调 LLM） | 42, 2024, 2025 | **论文主表**（表 3～7、全部 p 值） |
| `minimax-m3.1-flash` | WorkBuddy 积分通道本地代理 | 简单 + 复杂（无中等层） | 同上 | 42, 2024, 2025 | 跨基座稳健性验证（HR 主柱降幅 59% vs 60%） |

- run 目录：`outputs/runs/<run_id>/`，模型靠目录名后缀 `_qwen-plus` / `_minimax-m3.1-flash` + 日期区分。
- **样本级权威数据 = `outputs/runs/<run_id>/samples/*.json`**（每个 run 目录 120 个样本级 JSON，含 `final_metrics` 与 `sample.complexity_level`）。
- ⚠️ 不要用 `records.jsonl` 取数——那是**轮次级**（一个任务多轮 = 多行，B8 有 1383 行 ≠ 360）；也不要直接信汇总 CSV——多轮跑批下旧版会只剩最后一轮视图（现已修复为累积合并，见上节）。

### 2. 环境

Python 3.10（Pynguin 0.48.0 要求），项目内 `.venv`：

```bash
python3.10 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`.env` 按上方"论文主表：qwen-plus"配置填写（端点 / 按量付费 key / 模型名 / 关思考）。密钥只放本地，不进仓库。

### 3. 冒烟验收（先跑这个，不产出论文数据）

```bash
# 配置自检 + 单连通性探测（零依赖，不消耗论文数据）
python scripts/smoke_check_qwenplus.py
# 全量数据六项验证（拉回 CSV 后跑：配置/种子分布、model 列、指标范围、失败率、HR 主柱配对检验）
python scripts/verify_qwen_full.py outputs/reports/full_all_qwenplus_seed42-2024-2025.csv
```

### 4. 全量命令（复现论文数据）

```bash
CONFIGS=all LIMIT=0 COMPLEXITY=all SEED=42,2024,2025 CONC=8 \
BATCH=qwenplus_full \
CSV=outputs/reports/full_all_qwenplus_seed42-2024-2025.csv \
nohup bash deploy/run_batch.sh > outputs/logs/nohup_qwenplus.out 2>&1 &
```

- `BATCH=qwenplus_full`：固定批次名，跨天续跑不新建目录、断点不失效；
- `CSV=...`：多轮累积合并写，跑完即全量视图（不再只剩最后一轮）；
- 断点续跑：中断后原样重跑本命令，已完成任务自动跳过（`.done` 标记）；传输层故障的失败标记会自动撤回重试。

### 5. 统计（论文 p 值的唯一来源）

```bash
python scripts/stats_official.py
# 产物：outputs/reports/significance_official.csv（48 项检验）
#       outputs/reports/table3_qwenplus.csv（表 3 数据源，completed 均值 ± 标准差）
```

口径（已固定，勿改）：逐种子 `(sample_id, seed)` 配对、仅 `status=completed`、指标含 SC/BC/ER/MS/HR/TC、Wilcoxon 符号秩双侧（正态近似 + tie 校正）+ Cliff's δ + Holm-Bonferroni（α=0.05）。校验用 `scipy.stats.wilcoxon` 交叉核对，HR 主柱 7 组 p 值一致。详见仓库根的 `统计核对报告_1128.md`。

### 6. 论文产物索引（仓库根，不进代码目录）

| 文件 | 用途 |
|---|---|
| `融合执行反馈与变异反馈的大模型单元测试生成方法_论文初稿.md` | 中文原稿（存档，未改动） |
| `论文_二区投稿稿.md` | 中文投稿工作稿（表 1～7、图 1、参考文献 21 条） |
| `JEMF_paper_SCI.md` | 英文投稿稿（英文学术重构） |
| `JEMF_framework_fig1.svg` | 图 1 矢量源 |
| `统计核对报告_1128.md` | 统计口径与结果可复核记录 |
| `投稿前自查清单.md` / `投稿信_CoverLetter模板.md` | 投稿素材 |

## 配置说明

配置由 `config/config.py` 的 Pydantic Settings 管理，全部支持 `.env` 覆盖。

### 模型与迭代

> 注：下表为**代码内置默认值**，仅供理解参数含义；**实际论文实验配置以"快速开始"一节及 `.env` 为准**（MiniMax-M3.1-Flash / low 推理档 / 预算 90000 / 缓存关闭）。

| `.env` 键 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `http://localhost:11434/v1` | API 基础地址 |
| `LLM_API_KEY` | `ollama` | API 密钥 |
| `LLM_MODEL_NAME` | `qwen2.5-coder:3b` | 代码内置默认值；**实际实验以 `.env` 为准，当前为 `minimax-m3.1-flash`** |
| `LLM_TEMPERATURE` | `0.2` | 生成温度（代码默认值；当前实验走 low 推理档，见 `.env`） |
| `LLM_MAX_TOKENS` | `2048` | 单次最大输出 token |
| `LLM_THINKING_BUDGET` | `3000` | 推理模型思维链 token 预算（以 `max_completion_tokens` 下发；0=不限制） |
| `LLM_THINKING_ESCALATION_FACTOR` | `3` | 截断升档系数：输出被截断（finish_reason=length）时预算放大该倍数立即重试一次 |
| `LLM_MAX_TOKEN_BUDGET` | `8000` | **单方法 Token 预算**（超预算终止迭代） |
| `LLM_TIMEOUT` | `60` | 请求超时（秒） |
| `LLM_CALL_DEADLINE` | `300` | 单次调用墙钟上限（秒），超时即中断重试，防止整批挂死 |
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

### 11. 主流程状态机（步骤 33 / 35）

```python
from core.pipeline import Pipeline

pipeline = Pipeline(target_code=code, sample=sample, config_name="B8", seed=42)
result = pipeline.run(initial_test_code=None)

result.status            # completed / failed / skipped
result.rounds            # 本样本产生的 RoundRecord 数
result.final_metrics     # SC / BC / ER / MS / HR / TC
result.route_decisions   # 每轮的路由决策（供论文统计路由分布）
result.stage_history     # 各阶段耗时与状态
result.approx_sota       # B7 为 True
```

流程固定为：`初始生成 → 静态过滤 → 执行验证 → 错误诊断 → 路由 → 精化 → 终态过滤 → 联合筛选 → 记录`。
每个样本是独立的执行单元，异常会被捕获并记为 `failed`，不会中断整批实验；`Recorder` 按 `run_id + sample_id + config_name` 判断是否已完成。

### 12. 双通道启发式路由（步骤 34）

```python
from core.router import Router

decision = Router.route(
    test_result,                  # TestRunner.run_target_code() 的返回字典
    alive_mutants=alive,          # 本轮存活变异体
    covered_lines=covered_lines,  # 本轮有效测试覆盖的行号集合
)
decision.route       # execution / mutation / none
decision.rule        # R1 / R2 / R3 / R4
decision.resolution  # R3 冲突消解结果
decision.rationale   # 判定依据（写日志与论文）
```

| 规则 | 条件 | 结论 |
|---|---|---|
| R1 | 出现 SyntaxError / ImportError / AttributeError / NonExistentAPI | 执行通道 |
| R2 | 全部通过，或失败全为 AssertionError，且存在存活变异体 | 变异通道 |
| R3 | R1 与 R2 同时成立 | 硬错误优先；若失败全为 AssertionError 且存活变异体在已覆盖行 → 变异优先 |
| R4 | 均不满足 | 终止精化（`none`），进入筛选 |

路由是纯函数，不依赖 LLM，可单测。

### 13. 8 组基线与统一入口（步骤 36～42）

八组配置只在 `config/profiles.py` 中定义，**开关组合是唯一差异**：

- B1 Zero-shot / B2 CoT / B3 Pynguin / B4 人工上界 / B5 仅执行反馈 / B6 仅变异反馈 / B7 MuTAP 式 / B8 完整方法
- 评测集、模型、种子、指标函数、变异体池全部固定
- 多轮择优统一用 `UNIFIED_SCORE_WEIGHTS`（四指标等权），避免"择优标准因组而异"
- B3 / B4 缺失环境时返回 `skipped`，不中断整批；B7 标记 `approx_sota=True`；B4 标记 `primary_comparison=False`

```python
from config.profiles import PROFILES, UNIFIED_SCORE_WEIGHTS
from core.metrics import MetricEvaluator

profile = PROFILES["B8"]
evaluator = MetricEvaluator()      # 八组共用同一指标计算
```

---

## 已知限制

1. 有效断言集过滤（B6）只支持顶层 `test_*` 函数；类方法 / 参数化用例无法安全切分时保守判为无效断言集。
2. 幻觉过滤参数数量检查只覆盖直接裸名调用，`obj.method(...)` 保守跳过。
3. 规则 4 对"从被测模块导入符号"的语句放行，不做跨模块依赖分析。
4. 规则 6 默认将 URL 判为虚构资源，仅放行 localhost / 127.0.0.1。
5. 过滤节约率 ρ 目前按测试代码字符数粗估，非真实 Token 计量，接真实记账后可复算。
6. B3（Pynguin）与 B4（人工测试）依赖外部环境或 `data/manual_tests/` 目录，缺失时只能得到 `skipped`；阶段四已产出评测集，但 `data/manual_tests/` 仍需按样本补充后才能跑 B4。
7. `verify_phase3.py` 为控制离线耗时，把每个玩具方法的变异体缩为 1 个并下调轮次上限；该缩减对八组完全一致，不影响同口径，但其数值不能用作论文结论。
8. 路由的"存活变异体位于已覆盖行"依赖变异结果中的行号文本；若变异器改变 location 格式需同步调整解析。
9. B4 是效果上界参考，`primary_comparison=False`，不参与显著性检验。
10. 项目来源为 **PyPI sdist** 而非 GitHub（当前网络不可达），以固定版本 + sha256 替代 commit，清单标注 `source=pypi_sdist`，论文需如实说明。
11. python-dateutil / pyparsing / packaging 的自带测试存在依赖缺失，记为 `deps_missing`；不影响方法提取与抽样，但要用自带测试做对照时需补依赖后重跑。
12. 真值标注为**自动草案**（AST／分支／异常规则生成），仅完成 20% 分层复核抽样，尚未人工逐条确认，也未计算一致性系数。
13. 离线单方法冒烟（more-itertools.one + FakeLLM）MS=0，属预期现象，只能证明链路打通，数值不可用于论文。
14. 真实代码可注入覆盖率约 27/120：多数简单方法没有守卫分支 / raise / 带变量边界的比较；`build_defect_set` 采用分层轮询跳过不可注入样本并记入 manifest 的 `skipped`，论文附表用实际注入分布。
15. 幻觉过滤节约率 ρ：当前运行记录未带过滤统计字段，`cost_analysis` 如实标记 `unavailable`；后续记录携带该字段时自动汇总。
16. Holm 校正只对成功检验的子集进行（skipped 不计入 m），小样本演示数据中校正后 p 值偏大属正常数学行为。
17. 步骤 60（mutmut 交叉验证）暂缓：需 WSL2 + mutmut 环境，当前不实现；若后续补做，算子等价性结论需在威胁小节如实说明。
18. 贡献分解的 `routing_contrib` 为残差项，存在 HF 与筛选的交互效应时不完全等于"纯调度贡献"，论文需注明是加减分解的近似归因。

## 后续阶段规划

- ~~步骤 49：全量批量运行~~ ✅ 已完成（qwen-plus 三层 + minimax 两层，各 3 种子）
- ~~步骤 55：论文结果章节填充~~ ✅ 已完成（表 3～7 已填，正式统计见 `stats_official.py`）
- ~~步骤 61：多基座稳定性~~ ✅ 已完成两基座（qwen-plus + minimax，HR 主柱降幅 59% vs 60% 一致）；第三个基座仅作为审稿返修时的可选补充，当前不跑
- 步骤 62～67：Demo、图表、开源仓库、论文整合与投稿自查（论文初稿 / 英文稿 / 图 1 / 投稿信 / 自查清单已备于仓库根，剩余仅基金 / 作者 / 仓库地址等需作者本人填写的素材）
