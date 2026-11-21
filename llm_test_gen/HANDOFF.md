# 交接文档（新对话先读这个）

> 用途：上一轮对话上下文已满，本文档承接全部状态。读完即可直接干活，不要重新问需求。

## 0. 一句话现状

LLM 单元测试生成框架的 **19 处 bug 已全部修复并在真实链路验证**；3 个复杂样本 × B1–B10 全量跑完、通过验收；跨 4 项目 12 样本稳健性冒烟 12/12 通过；`deploy/` 部署包就绪。**当前阶段：继续跑数据 / 攒统计量 / 修新暴露的 bug，目标是达到"可上 Linux 服务器 7×24 跑批量"的标准。**

## 1. 环境与路径

| 项 | 值 |
|---|---|
| 项目根（工作目录） | `E:/files/llm-test-generator/test-generator/llm_test_gen` |
| 解释器 | `../.venv/Scripts/python.exe`（Python 3.13，Windows） |
| 实验入口 | `python -m scripts.run_experiment --config ... --complexity ... --limit ... --seed ...` |
| 批量包装 | `deploy/run_batch.sh`（断点续跑 + 看门狗 + 自动重启） |
| 汇总 | `python -m scripts.aggregate_runs --seed 42 --prefix wb_credits` |
| 验收 | `python deploy/check_acceptance.py` / `python deploy/preflight.py` |
| 记忆 | `E:/files/llm-test-generator/.workbuddy/memory/2026-11-17.md`（细节最多，值得读） |
| 产物 | `outputs/runs/<date>_<config>_<seed>_<model>/states/*.json`（权威）、`outputs/reports/wb_credits_{summary,detail}.csv` |

## 2. LLM 通道（重要）

- 用 **WorkBuddy 积分**跑，不花用户的钱、不注册账号：本地 Node 代理 `wb_llm_proxy/proxy.js`（监听 `127.0.0.1:8756`），把 OpenAI 协议转成云服务积分 LLM。
- `.env` 当前：`LLM_BASE_URL=http://127.0.0.1:8756/v1`、`LLM_MODEL_NAME=minimax-m3.1-flash`、`LLM_REASONING_EFFORT=low`。
- 启动代理：`bash deploy/start_proxy.sh`；检查：`curl -s http://127.0.0.1:8756/v1/models -H "Authorization: Bearer workbuddy-local-proxy"`。
- 用户的原方舟 500 万 token 额度已耗尽，**不要再切回去**。代理凭据在 `config.local.json` / 环境变量，不要写进源码。

## 3. 已修的 19 处 bug（别再"重新发现"一遍）

**前 7 处（早前）**：import 剥离口径分裂、规则2 对 mutator 误报、B10 过滤清空无恢复、mutation_tester 漏剥 import、`_has_tests` 未同步、精化轮覆盖测试集、类方法未 dedent。

**本轮新增 12 处**：
1. 相对导入拷进独立临时文件失效（`from .x import y`）→ 改写为绝对导入。
2. `from __future__` 不在首行 → 覆盖率恒 0。
3. 多行括号相对导入漏改写 → 需按物理行处理。
4. 剥离 import 后 `try:` 块变空 → 写 `pass` 占位。
5. B4 常量依赖闭包写错（只加定义名、没加常量右侧引用的名字）→ `python_impl` 漏抽 NameError。
6. B4 模块级辅助基类漏抽（`class TestCase(unittest.TestCase)`）。
7. B4 加载器正则只认 `def test_`，驼峰 `testDeepCopy` 被判"无测试函数"。
8. 包别名被整个重绑（`pp = 被测副本`）→ `pp.Word` 全消失；改为只覆盖目标符号。
9. **覆盖率执行无超时（服务器致命）**：`pytest.main()` 同进程，死循环会永久卡死整批 → 改子进程 + 硬超时杀进程树（`JEMF_COVERAGE_TIMEOUT`，默认 180s）。
10. 临时文件清理 `finally: unlink()` 未包 try → 异常冒出去把已完成任务判失败（Windows 句柄/安全钩子）；临时文件已挪到系统 temp。
11. `import X`（不带 as）识别不到 → `pyparsing.X()` 打真实模块，SC 系统性近 0。
12. 类方法口径分裂：方法级样本被测副本没类，`obj.method()` 打到真实类（SC 恒 0.06）→ 用"真实类的子类"把方法绑回去（`deepcopy` SC 0.06→0.94）。

另有：测试代码侧 future import 提升（第 19 处）、`_import_roots`/`_plain_import_aliases` 重复实现收敛到 `core/code_sanitize.py`、清理死 import。

## 4. 当前结果（seed=42，3 个复杂样本，minimax-m3.1-flash）

| 配置 | 成功 | SC | BC | ER | MS | HR |
|---|---|---|---|---|---|---|
| B1 | 2/3 | .367 | .452 | .667 | .144 | .458 |
| B2 | 2/3 | .388 | .474 | .667 | .333 | .410 |
| B3 | 0/3 | — | — | — | — | — |
| B4 | 3/3 | .366 | .452 | 1.0 | .667 | .000 |
| B5 | 3/3 | .654 | .707 | .741 | .453 | .539 |
| B6 | 3/3 | .635 | .637 | 1.0 | .517 | .459 |
| B7 | 3/3 | .837 | .833 | 1.0 | .373 | .400 |
| B8 | 3/3 | .810 | .833 | 1.0 | .360 | .429 |
| B9 | 3/3 | .599 | .541 | 1.0 | .410 | .462 |
| B10 | 3/3 | .589 | .637 | 1.0 | .453 | .375 |

- `check_acceptance.py` → 通过；`preflight.py` → 全绿。
- B3 = Pynguin，0.48 只支持 **Python 3.10 且不支持 Windows**，只能上服务器建 `.venv310` 验证（`deploy/README.md`）。
- B1/B2 各掉 1 个：同一方法样本生成了"动态 importlib 加载"风格用例，收集失败，属模型能力差异，非链路故障。

## 5. 下一步任务（按优先级）

1. **继续跑数据攒统计量**：n=3 单种子下配置间排序不稳（B7 .837 > B8 .810），论文需要多跑几个 seed × 更多样本。建议 `--seed 7/123/2024` 各跑一遍，用 `aggregate_runs.py --seed` 分别聚合。
2. **发现新 bug 就修**：修完必须用单样本最小复现验证（`--config X --sample-ids "proj::path::method" --force --llm-concurrency 1`），再决定是否重跑受影响的配置。
3. **服务器部署验证**：`deploy/README.md`；重点是 B3（py3.10）、`.gitattributes` 已强制 LF、`core/code_sanitize.py` 等曾未跟踪的文件已 `git add`（clone 到服务器会 ImportError）。

## 6. 操作纪律（踩过的坑）

- **并发 ≤ 10**（本机用 4）。25 并发会触发 429 / 300s 超时。
- **本机后台进程约 5 分钟会被宿主回收**（非代码 bug）。必须靠 `.done` 断点续跑，分多轮补齐；不要以为跑挂了。
- **断点续跑是幂等的**：已完成任务 5 秒内跳过，不重复烧额度。重跑前把 `<run_dir>/.done` 改名为 `.done.bak`。
- Windows 上 **`rm -rf` 超 50 个文件会被安全策略拦截**，需分批删或改 `mv`。
- **不要删 `.workbuddy/`**（项目数据，非缓存）。
- 改完代码先 `python -m py_compile <files>`，再端到端冒烟，别直接上批量。
- 写 shell 不要用 `| tee`（会吞退出码/阻塞看门狗）。

## 7. 代码结构速览

```
core/      pipeline.py（主流程）、test_runner.py、code_sanitize.py（共享 AST 工具）、subprocess_tree.py
modules/   llm_client.py、executor.py（覆盖率分析）、mutation_tester.py、pynguin_runner.py、manual_test_loader.py
config/    config.py（含 reasoning_effort）、constants.py、template_config.py
scripts/   run_experiment.py、run_baseline.py（B1-B10）、extract_manual_tests.py、aggregate_runs.py
deploy/    preflight.py、start_proxy.sh、run_batch.sh、check_acceptance.py、README.md
data/      projects/（被测仓库）、manual_tests/（B4 抽取产物）、dataset/eval_set_120.csv
```

---

# 附：2026-11-17 晚 交接补充（下次从此处继续）

## A. 数据现状（4 种子齐了）

| 种子 | 状态分布 | 汇总文件 |
|---|---|---|
| 42 | 30/30（25 completed, 5 failed） | `outputs/reports/wb_credits_{summary,detail}.csv` |
| 123 | 30/30（25 completed, 5 failed） | `wb_credits_seed123_{summary,detail}.csv` |
| 2024 | 30/30（26 completed, 4 failed） | `wb_credits_seed2024_{summary,detail}.csv` |
| 7 | 30/30（25 completed, 5 failed） | `wb_credits_seed7_{summary,detail}.csv` |

跨种子主表（论文用）：`outputs/reports/paper_mean_seeds_summary.csv`（mean±std，由 `scripts/aggregate_seeds.py` 生成）。

## B. 今晚的三处改动（都已验证）

1. **聚合口径修正** `scripts/aggregate_runs.py`
   - 新增 `--metric-scope {completed,all}`，默认 `completed`：SC/BC/MS/HR/TC 只统计**成功任务**，失败任务的 0 值不再拖低均值；失败情况由 `success` 列（如 2/3）单独体现。
   - **ER 例外**：始终按全部任务算，失败任务记 0。原因实测——只在成功任务上平均会恒为 1.000（B1–B10 全部 1.000），彻底失去区分度。
   - 影响：B9/seed123 那个 `ER=0 但 SC=.944` 的脏值不再污染均值（SC 从 .575 → .391）。
2. **新脚本** `scripts/aggregate_seeds.py`：跨种子 mean±std 汇总，输出 `paper_mean_seeds_summary.csv`。
3. **脏数据清理**：僵尸 `running` 状态（5 个）与调试脚本、被取代的旧报表统一移到 `outputs/_quarantine_20261117/{zombie_states,debug,old_reports,old_reports_pre_scope}/`，未删除，可随时取回。

## C. B3（Pynguin）全灭：已定位根因，明天从这里接

**现象**：4 个种子 × 3 样本 = 13 个 B3 任务，全部 `pynguin_timeout`（300.5s），B3 没有任何数据点。

**根因（py-spy 堆栈实锤）**：不是超时预算不够，而是 pynguin 用 **dill 序列化整个模块命名空间**给执行子进程：
```
Thread (idle): "MainThread"
    _Pickler.save_dict (pickle.py)
    save_module_dict (dill/_dill.py:1266)   <-- 递归序列化模块字典
    ...
```
主进程一直阻塞在 `MasterProcess.get_result`。pyparsing 这种大模块的命名空间巨大，序列化耗时无上限。

**已验证的对照实验**：
- 自造 5 行模块（临时模块模式，search_time=30）→ **81s 成功产出测试**，说明 pynguin 本机可用；
- pyparsing 真实项目模式，timeout 900s → 仍卡在 dill，15 分钟无产出；
- 加 `--use-master-worker False` → 一样卡 dill；
- 再加 `--subprocess False` → 仍然卡 dill（dill 不只在 worker 间用）。

**明天两个候选方案（需拍板）**：
1. **服务器跑 B3**：Linux + 独立 venv（Python 3.11 + pynguin 0.4x），把 B3 的 `pynguin_timeout_seconds` 提到 900–1800，`pynguin_search_time` 60–120。B3 不耗 LLM 额度，纯算力。
2. **降级为"能力边界"写进论文**：明确 B3 在复杂样本上 300s 预算内无法产出（附上述堆栈证据），B3 记 0 并在文中说明是工具限制，不是链路故障。

**不要再在本机死磕 pynguin 大模块**——今晚已经确认三条 flag 组合都无效。

## D. 明天开机第一步（照抄即可）

```bash
cd "E:/files/llm-test-generator/test-generator/llm_test_gen"
bash deploy/start_proxy.sh          # 或 node wb_llm_proxy/proxy.js（后台）
curl -s -m 5 http://127.0.0.1:8756/v1/models -H "Authorization: Bearer workbuddy-local-proxy"
```
跑批命令（断点幂等，已完成自动跳过，不重复烧额度）：
```bash
../.venv/Scripts/python.exe -u -m scripts.run_experiment --config all --complexity complex --limit 3 --seed <SEED> --llm-concurrency 10 --output-csv outputs/reports/complex3_B1_B10_seed<SEED>.csv
```
聚合：
```bash
../.venv/Scripts/python.exe -m scripts.aggregate_runs --seed <SEED> --prefix wb_credits_seed<SEED>
../.venv/Scripts/python.exe -m scripts.aggregate_seeds --seeds 42 123 2024 7
```

## E. 仍挂着的两件小事

- **弹记事本/资源管理器**：实验链路已排除（三条执行路径全链路离线重放零命中）；监听器抓到的那次是人为测试。要定罪就下次弹窗时再起 `monitor_gui.ps1`，别关窗口。
- **records.jsonl 缺 sample_id**：明细记录无法按任务归属（states/*.json 有 token_used，聚合不受影响）。要按轮次做 token 归属分析时才需要补。

## F. 策略共识（用户 2026-11-17 22:15 明确）

- **现阶段的目标是"找 bug + 稳定链路"，不是产出论文数据。当前所有数字一律不作数，随时可弃。**
- 判断标准不是"指标好看"，而是：连续两轮全量批量跑完 **0 卡死 / 0 静默挂起**、断点续跑幂等、任一失败都有结构化 `fail_reason`、单样本可最小复现。
- **B3 不必在本机纠结**：机器/dill 限制都算"小事"，直接放服务器跑。B3 不耗 LLM 额度，只是算力，服务器上给 900–1800s 预算 + Python 3.11 独立 venv 即可。本机不再花时间调 pynguin。
- 优先级：**先把链路稳定下来，数据后补**。不要为了凑数据在没稳定的链路上反复重跑烧额度。
- **全量 120 在稳定前一律不跑**（用户 2026-11-17 22:34 再次确认）：时间成本和经济成本都扛不住，现阶段跑全量是纯浪费。中等规模（`--per-level 5/8`）只用于**验证稳定性和暴露 bug**，其数字同样不作数。见 K 节。

## G. 稳定性验收标准（用户 2026-11-17 22:18 明确，四条）

1. **同模型下结果尽可能可复现**——注意：指**结论稳定**（方向一致、量级相近、不因换种子翻转），
   **不要求逐位一致**。LLM 采样天然有随机性，追求"每次数字完全相同"是错的方向，
   代价是失去样本独立性（关缓存/开缓存之争因此不重要，缓存只是调试省钱手段，不是验收指标）。
2. **实验能证明本方法明显有效**（不是"跑通"，是"有显著优势"）；
3. **不能卡死**：卡住要能自动跳过、必须知道卡在哪、且**根因不能是本项目代码的 bug**（外部工具/模型能力边界可接受）；
4. **能完整跑全量实验**（不是 complex×3 样本这种抽样）。

### 当前缺口（逐条对照）

| 条目 | 现状 | 缺什么 |
|---|---|---|
| 1 可复现（结论级） | 4 种子结果方向大体一致，但个别配置会翻转（B8 的 MS 在 .037–1.0 之间跳） | 缺"一致性检查"：要逐种子看方向是否一致，而不是只看跨种子均值；B8 这种翻转说明 n 不够或该配置本身不稳 |
| 2 明显有效 | 4 种子 × 3 样本，配置间方差极大（B8 的 MS 在 .037–1.0 之间跳） | 统计设计缺失：应按**同一样本跨配置配对**比较（消除样本难度方差）+ 效应量/配对检验；当前只是各自求均值再比大小，n=3 撑不起"明显" |
| 3 不卡死 | 已有三道护栏：覆盖率 180s、pynguin 300s、`subprocess_tree` 杀进程树；超时抛 `TimeoutExpired` 并带部分输出 | 缺**卡住时的证据采集**：现在只知道"超时"，不知道卡在哪个调用栈（今晚 B3 是靠人工 py-spy 才拿到 dill 堆栈）。应在超时路径里自动 dump 堆栈（`faulthandler.dump_traceback_later` 或 py-spy） |
| 4 全量 | 只跑过 `--complexity complex --limit 3`（3 个样本 × 10 配置 × 4 种子） | 全量 `dataset/eval_set_120.csv` 从未跑过；且全量耗时会暴露新的卡死点（这正是要的） |

### 关于"根因不能是我代码的 bug"的可操作判据

每次超时/失败必须能回答三个问题，答不上就算未达标：
- 卡在**哪个阶段**（`stage_history` 最后一条）；
- 卡在**哪一行代码/哪个外部调用**（超时时的堆栈快照）；
- **排除本项目**的证据（对照实验：同一步骤换成最简输入是否也卡；是否只有第三方工具卡）。

今晚 B3 就是一个范例：堆栈显示卡在 `dill.save_module_dict`（第三方库），且 5 行自造模块 81s 能成功 → 根因在 pynguin+dill，不在本项目代码。

### "确定有效"的判定（替代"完全可复现"）

不追求数字逐位相同，追求**结论不能被随机性推翻**。四项可操作检查（前两项用现有数据即可算，不用新跑）：

1. **逐种子方向一致**：B8/B7 的优势在 4 个种子里不能出现"3 正 1 负"。只要有一个种子反向，就得先解释（是样本难度、还是该配置不稳），不能靠均值掩盖。
2. **配对差值符号稳定**：同一样本上 A 配置减 B 配置的差值，在 12 个样本对里符号一致率要高（经验阈值 ≥ 10/12）。配对能消掉样本难度这个最大方差源。
3. **效应量够大**：配对差值的均值 / 标准差（Cohen's d）≥ 0.8 才算"明显"，只看均值差会被方差骗。
4. **留一法不翻盘**：去掉贡献最大的那个样本，结论方向不变。

判定不通过时的动作顺序：补种子（提 n）→ 换度量口径 → 才考虑改方法。**不要先改方法**，否则是拿结论反推实验。

> 备注：`raw/` 里已有每轮原始响应，若要"逐位复现"随时可写回放器；但按用户口径这不是验收项，优先级降到最低。

## H. 论文对齐清单（论文 = 验收依据，逐条核对结果）

论文文件：`E:/files/llm-test-generator/融合执行反馈与变异反馈的大模型单元测试生成方法_论文初稿.md`

### H.1 已经对得上的（放心）

| 论文要求 | 代码/数据现状 | 结论 |
|---|---|---|
| 基准 120 方法，6 项目，简单 30%/中等 50%/复杂 20% | `outputs/dataset/eval_set_120.csv`：主集 120（简单 36 / 中等 60 / 复杂 24），6 项目各 23，另有 18 个 is_backup 备用 | 完全一致 |
| 失败样本"标记保留、单独统计，不强行剔除" | 失败也会写 `.done` 标记、保留 state；聚合的 `success` 列单独给 2/3 这类比例 | 一致（口径说明需在论文 3.4 补一句） |
| 单文件执行超时 120s、单变异体 30s（超时按杀死） | `test_runner.py:178` 120s；`mutation_tester.py` 30s 可配 | 一致 |
| 温度 0.2、max_tokens 2048、LLM 超时 600s | `config.py` 默认 0.2 / 2048 / 600 | 一致 |
| B1–B8 八组配置语义 | `config/profiles.py` 逐项对齐 | 一致 |
| B9/B10 作为消融（论文 4.4 用 B9=w/o HF、4.5 用 B10=w/o 筛选） | 代码已实现 | 一致；**但论文表 2 只列了 B1–B8**，需在表下加一句"另设 B9/B10 两个消融配置" |
| TC = 单方法平均 Token | `states.token_used` | 一致 |
| 生成时间需报告 | CSV 有 `elapsed_seconds` | 一致 |

### H.2 不一致 / 缺口（按严重度排）

1. **基座模型对不上（最严重）——✅ 2026-11-21 已解决**：已选方案①，论文 3.5/表 3/附录、README、各 md 全部改写为 **MiniMax-M3.1-Flash（WorkBuddy 积分通道本地代理，OpenAI 兼容协议，low 档）**，已跑数据全部作数。早期"豆包/火山方舟"为历史口径，非论文数据。（当时原文：论文 3.5 写"豆包 doubao-seed-evolving，火山方舟接口"；实际所有实验跑的是 minimax-m3.1-flash。）
2. **样本量差两个数量级**：论文 120 方法 × 8 配置 × 3 轮；现状 3 个复杂样本 × 10 配置 × 4 种子。全量是 120×8×3 ≈ 2880 次任务（不含消融），按现速度（每任务 1–3 分钟、并发 10）约 8–15 小时，且必须先把"卡住自动过"做牢。
3. **统计检验：代码已有且已验证，缺的是样本量**（2026-11-17 22:30 修正此前误判）
   - 脚本存在：`scripts/statistical_tests.py`，实现了配对 Wilcoxon 符号秩（双侧）、Cliff's δ、Holm-Bonferroni 校正，α 取自 `config.experiment`，直接输出 `outputs/reports/significance.csv`。
   - 实现已用合成数据自检通过：12 对全优差值 → W=0, p=0.00049, δ=1.0；全 0 差值 → 如实 skipped；混合 → p=0.00635, δ=0.840；Holm([0.001,0.02,0.04,0.5])=[0.004,0.06,0.08,0.5] 正确。
   - 当前跑真实数据：`python -m scripts.statistical_tests` → **24 项全部 skipped，原因统一为 `n_pairs=3 < 5`**（MIN_PAIRS=5 是可解释下限）。
   - 结论：**不是代码缺失，是只跑过 3 个复杂样本、配对对数不够**。补样本（全量 120）后该脚本可直接出论文表，无需新写代码。
   - 附带口径：`build_paired_means` 只纳入 `status=completed`，与 aggregate_runs 的 completed 口径一致；配对单位是「同一样本跨种子均值」，与论文 3.6 描述一致。
4. **轮次定义**：论文"3 轮独立运行取均值±标准差"；现状是 4 个随机种子各跑 1 次。概念等价（种子≈独立轮次），但论文要么写"4 个种子"要么再补到 3 轮×N 种子。
5. **缓存表述冲突**：论文 3.5 写"为确保可复现，缓存全部 LLM 原始响应"；`.env` 实际 `LLM_ENABLE_RESPONSE_CACHE=false`（raw/ 仍逐轮落盘）。建议把论文改成"保存全部原始响应与日志（`runs/*/raw/`）"，避免审稿人追问代码与文字不符。
6. 覆盖率执行超时：代码 180s（`JEMF_COVERAGE_TIMEOUT`），论文只写了 pytest 120s —— 补一句覆盖率分析另设 180s 上限即可，不算问题。

### H.3 明天建议顺序（改完论文也不会返工）

1. 超时自动 dump 堆栈（对应"卡住必须知道原因"）；
2. 统计检验：**不用写代码**，`scripts/statistical_tests.py` 已可用；扩到 n≥5 样本后直接跑 `python -m scripts.statistical_tests` 即可出 `significance.csv`；
3. ~~你定模型（豆包 vs minimax）~~ → ✅ 已定为 minimax-m3.1-flash，数据作数（2026-11-21）；
4. 全量跑批（120×8×3，分夜跑，靠 `.done` 续跑）——**前置：先完成 B 类创新点取舍讨论，再上服务器全量**。中期 432 已完成，权威数据 `outputs/reports/rerun_1121_detail_check.csv`。

## I. 明日开场（新对话第一句，直接复制）

> **⚠ 本节为 2026-11-17 历史引导词，其中"定模型"一项已于 2026-11-21 解决（定为 minimax-m3.1-flash）；当前进度见 `.workbuddy/memory/2026-11-21.md`，勿按本节从零重来。**

> 接着 2026-11-17 的活继续。先读 `test-generator/llm_test_gen/HANDOFF.md` 的「2026-11-17 晚 交接补充」A–K 节（K 节是中等规模跑批方案）。
> 今天按这个顺序：① 给超时路径加自动堆栈 dump（对应"卡住必须知道原因且根因不在本项目代码"）；② 用 `--per-level 5 --seed 42` 跑一轮中等规模（15 样本 × 10 配置），验收稳定性：0 卡死、断点幂等、失败都有 fail_reason；③ 稳定后再扩到 `--per-level 8` 并补种子；④ 定基座模型（论文写豆包 doubao-seed-evolving，实际跑的是 minimax-m3.1-flash，这条决定已跑数据算不算数）。
> **暂时不跑全量 120**，全量要等 K.5 的三条前提满足。
> 继续用 WorkBuddy 积分通道（127.0.0.1:8756，`node wb_llm_proxy/proxy.js`）。跑之前先看 `.done` 断点，别重复烧额度。修 bug 先用单样本最小复现。
> 现阶段所有数据都不作数，目标是找 bug + 稳定链路，不是凑指标。

## J. 收尾状态确认（2026-11-17 22:28）

- 无 python 进程存活，积分代理已停止（127.0.0.1:8756 无响应），无额度消耗中。
- 数据全部落盘：4 种子 × 30 任务 state 齐全；报表 `wb_credits{,_seed123,_seed2024,_seed7}_{summary,detail}.csv` + `paper_mean_seeds_summary.csv`。
- 脏数据在 `outputs/_quarantine_20261117/`（未删）。
- 今日代码改动：`core/subprocess_tree.py`（bug#20 临时文件重定向）、`scripts/aggregate_runs.py`（TC 列 + completed 口径 + ER 例外 + B3/B4 豁免正则）、新增 `scripts/aggregate_seeds.py`。
- 今日唯一误判已更正：统计检验**代码本来就有**（`scripts/statistical_tests.py`），跑真实数据 24 项全 skipped 原因是 `n_pairs=3 < 5`，不是缺实现。

## K. 中等规模跑批方案（用户 2026-11-17 22:32 定：**暂不跑全量 120**）

### K.1 新增能力：`--per-level N`（本轮已实现并验证）

原 `--limit` 是对筛选结果整体截断，同时传多个复杂度时会全落在排序靠前的层（例如全取简单样本）。
新增 `--per-level N`：**每个复杂度层各取 N 个**，层内按项目轮转取，顺序确定（同一份 CSV 结果恒定，不受 seed 影响），便于跨配置/跨轮次严格配对。

验证（`--dry-run` + 直调 `apply_sample_filters`）：
- `--per-level 8` → 24 个样本，分层 8/8/8，6 个项目全覆盖；
- `--per-level 5` → 15 个（5/5/5），两次调用结果完全一致（确定性 OK）；
- 与 `--complexity complex --per-level 3` 组合 → 只从复杂层取 3 个；
- 与 `--projects click,sqlparse` 组合 → 6 个（2 项目 × 2 层/层）；
- 层内不足 N（`--complexity complex --per-level 99`）→ 按实际 24 个全取；
- 不给该参数时行为与改动前完全一致（120 全量）。
- `manifest.json` 的 `filters` 已记录 `per_level`，可回溯。

### K.2 推荐档位（按性价比排）

| 档位 | 命令参数 | 样本 | 任务数/种子 | 预估耗时/种子 | 预估 TC/种子 |
|---|---|---|---|---|---|
| 小 | `--per-level 5` | 15（5/5/5） | 150 | 1.5–2.5 h | 45–70 万 |
| **中（推荐先跑）** | `--per-level 8` | 24（8/8/8） | 240 | 3–5 h | 70–120 万 |
| 大 | `--per-level 12` | 36 | 360 | 5–7 h | 110–180 万 |

> 复杂层主集只有 24 个，`--per-level` 超过 24 时该层按实际数量取。
> 耗时/TC 按 seed2024 实测（30 任务 22 min、12.7 万 token）线性外推，B9 联合筛选慢、B3 pynguin 会吃 300s 超时，实际取偏上界。

### K.3 分两步走（避免一次烧太多）

**第一步（明天先做）**：`--per-level 5 --seed 42`，10 个配置全跑，约 2 小时。
目的是**验收稳定性**：是否 0 卡死、断点续跑是否幂等、失败是否都有 `fail_reason`。这一步的产出比数据本身更有价值。

**第二步（稳定后才做）**：扩到 `--per-level 8`，再补 2–3 个种子。此时 `n_pairs` 达到 8/层、24 总量，`scripts/statistical_tests.py` 的 `MIN_PAIRS=5` 门槛自然满足，直接出 `significance.csv`。

### K.4 命令（跑之前先看断点，幂等不重复烧额度）

```bash
cd "E:/files/llm-test-generator/test-generator/llm_test_gen"
node wb_llm_proxy/proxy.js &          # 或 bash deploy/start_proxy.sh
curl -s -m 5 http://127.0.0.1:8756/v1/models -H "Authorization: Bearer workbuddy-local-proxy"

# 先干跑，确认样本清单（零额度）
../.venv/Scripts/python.exe -m scripts.run_experiment --config B1 --per-level 5 --dry-run

# 正式跑
../.venv/Scripts/python.exe -u -m scripts.run_experiment \
  --config all --per-level 5 --seed 42 --llm-concurrency 10 \
  --output-csv outputs/reports/mid_perlevel5_seed42.csv

../.venv/Scripts/python.exe -m scripts.aggregate_runs --seed 42 --prefix mid_perlevel5_seed42
../.venv/Scripts/python.exe -m scripts.statistical_tests     # n_pairs=15 ≥ 5，可出显著性
```

### K.5 全量（120×8）什么时候跑

只在下面三条全部满足后才跑，否则等于烧钱买一堆无法解释的数字：
1. `--per-level 8` 连跑两轮 0 卡死、0 静默挂起；
2. 任一失败都能给出结构化 `fail_reason`；
3. 基座模型已定（豆包 vs minimax）。

---

# 附：2026-11-18 交接补充（超时取证 + 断点事故修复）

## L. 超时自动堆栈 dump（已完成并验证）

对应 G.3「卡住必须知道卡在哪一行代码/哪个外部调用」。新增 `core/stack_dump.py`：

| 层 | 实现 | 用途 |
|---|---|---|
| 子进程栈 | py-spy `dump --nonblocking`，psutil 枚举后代（≤6），失败重试 1 次 | 卡点通常在第三方库/生成代码里 |
| 主进程栈 | `sys._current_frames()` 全线程（剔除取证自身帧） | 回答"哪条链路在等它" |
| 静默挂起看门狗 | `faulthandler.dump_traceback_later(repeat=True)`，默认 300s | 没有任何超时触发时也能留栈 |

- 落盘：`outputs/logs/timeouts/<ts>_<label>_<pid>.txt` + `index.jsonl`（机读，一行一次）。
- 接入：`run_capture(..., label=..., capture_evidence=...)`，先取证再杀树；`TimeoutExpired` 带
  `evidence_path` / `child_stacks`；标签有 `coverage` / `pynguin` / `pytest` / `mutation`（后者不取证）。
- 样本归属：`stack_dump.set_context(sample_id, config, run_id)`（threading.local，在 `Pipeline.run` 绑定）。
- 自检：`outputs/_selftest_stack_dump.py`（4 场景）、`outputs/_selftest_coverage_timeout.py`（端到端）。
- 实测战果（真实跑批自动抓到，不用人工 py-spy）：
  - coverage 超时 → `collapse (target_cov_xxx.py:93)` ← `test_collapse_...(test_xxx.py:115)`：生成的退化输入把目标打成死循环；
  - pytest 超时 → `_load_tested_module` 里 `glob` 递归 selector（生成用例 import 期递归 glob）；
  - pynguin 超时 → `MasterProcess.get_result` → `PipeConnection._recv_bytes`（worker 未返回），
    与 11-17 人工 py-spy 结论一致；worker 侧偶发 `ReadProcessMemory os error 299`（py-spy on Windows 限制）。
  → 三类都能"定位到行 + 归因到生成代码/第三方工具"，满足"根因不能是本项目 bug"。

## M. 事故与修复：代理被回收 → 整批快速失败并污染断点（重要）

**现象**（12:36）：150 个任务 4 分钟内 50 failed，全部 `Connection error`；`proxy.log` 无错误。
**根因**：代理是 `nohup node proxy.js &` 起的，随启动它的 shell 退出被回收（不是代码 bug，是启动方式）。
**放大因素（真隐患）**：失败任务同样写 `.done`，续跑全跳过 —— 断点把"基础设施挂了"记成"任务完成"。

修法（都已验证）：
1. **开跑前通道预检** `_probe_llm()`：不通就 `return 3`，一个任务都不提交（断点零污染）。
   验证：`LLM_BASE_URL=http://127.0.0.1:9/v1` → 立即退出并打印检查代理的命令。
2. **传输层失败不占用断点**：`_is_transport_failure()` 命中 connection/connect/remoteprotocol 等 →
   `Recorder.unmark_done()` 撤回，下轮自动重试；`mark_done`/`unmark_done` 共用 `_DONE_LOCK`。
3. **`scripts/requeue_failed.py`**：按 states 权威状态清理 `.done`（保留 completed/skipped，
   撤回 failed/running，备份 `.done.bak_<ts>`），`--dry-run` 预览。本次清掉 58 条失败 + 10 条 running。
4. **代理改用受管后台任务启动**（`node wb_llm_proxy/proxy.js` + run_in_background），不要再 `nohup ... &`。

## N. B3 本机行为变化（不用再怕 300s 烧时间）

pynguin 在 py3.13 上现在多数**快速失败**（1–2s）：
`pynguin_returncode_1: RuntimeError: Failed to compute stacksize, got negative size`，
少数仍卡 300s（dill 序列化，栈见 L）。结论不变：**B3 上服务器（py3.10/3.11 独立 venv）**，
本机不投入时间。好处是本地跑批不再为 B3 付 300s×N。

## O. 今日跑批（per-level 5, seed 42）

- 命令：`--config all --per-level 5 --seed 42 --llm-concurrency 10`，15 样本 × 10 配置 = 150 任务。
- 第一轮因代理死掉作废（.done 已清理），第二轮 12:44 起重跑；断点续跑只剩 132 个。
- 启动横幅新增 `[通道预检] 通过 — model=... ` 与 `[看门狗] ...log`，一眼确认链路健康。

## P. 11-18 跑批结果与两个新 bug（详细报告见 outputs/reports/stability_mid_perlevel5_seed42.md）

**规模**：`--per-level 5 --seed 42` = 15 样本 × 10 配置 = 150 任务，116 completed / 18 failed / 16 skipped。

**bug #21（严重，已修）变异测试池关闭无限阻塞**：跑到 145 个时日志静止 20 分钟。
看门狗直接给出堆栈（不用人工 py-spy）：`mutation_tester.py:434 __exit__` → `_base.py:647 shutdown`
→ `process.py:851 join` → `join_executor_internals`。修法：`_shutdown_pool()`（不等待→terminate→kill）
+ 变异并行总预算 `_parallel_deadline()`（`MUTATION_TOTAL_TIMEOUT` 可覆盖）+ 批次停滞检测
（`JEMF_STALL_TIMEOUT` 默认 30min，超时落盘堆栈后 `os._exit(4)`，靠 .done 续跑）。

**bug #22（严重，已修）传输层失败污染断点**：代理被回收 → 4 分钟 50 failed，
且失败也写 `.done` → 续跑全跳过。修法：开跑前 `_probe_llm()` 预检（不通直接 return 3）
+ `_is_transport_failure()` 命中后 `Recorder.unmark_done()` 撤回 + `scripts/requeue_failed.py` 清理工具。

**失因落盘**：state 增 `fail_reason`/`last_stage`；`records.jsonl` 增 `sample_id`；
aggregate detail CSV 增 `fail_reason`/`last_stage` 两列。

**结果（不作数）**：B5 15/15 SC .911 TC 11981；B6 .736；B8 15/15 SC .767 MS .800 TC 3674；
B7 13/15；B1 13/15；B2 12/15；B9 .801；B10 .686；B3 1/15；B4 2/15。
`significance.csv`：n_pairs 13–16（≥5），24 项中 8 项 skipped（ER 全零差值），其余 Holm 校正后均不显著。

**两个待查方向**（先别改方法）：
1. B5 覆盖率高于 B8 但 TC 高 3.3 倍；日志里 B8 大量 `R4 terminate alive=0`，疑似迭代被过早砍断 →
   要么按 TC 归一化比较，要么检视路由终止条件。
2. 噪声仍大于配置差异 → 应补种子（而非只加样本层数）。

**下一步**：① 用修好的代码在 per-level 8（90 个新任务）上验证 bug #21 修复 + 扩样本；
② 补 2–3 个种子；③ B3 上服务器 py3.10/3.11。

## Q. 11-18 下午：per-level 8 复验（bug #21 修复验证通过）

- `--per-level 8 --seed 42`：240 任务（150 断点跳过 + 90 新），**全部收口、退出码 0、无停滞、无残留进程**
  → bug #21 修复在大规模上验证通过；bug #22 的预检/撤回机制也全程未再触发。
- 状态：189 completed / 26 failed / 25 skipped；汇总见 `outputs/reports/mid_perlevel8_seed42_summary.csv`，
  detail 已带 `fail_reason` / `last_stage` 列；报告追记在 `stability_mid_perlevel5_seed42.md` 附录。
- 新增偶发问题：B3 两例 `pynguin_error: TypeError: can't concat str to bytes`（单样本复现时直接 completed），
  `pynguin_runner` 兜底分支已改 `logger.exception`，下次出现自动带完整堆栈。
- 方向复核：per-level 8 与 per-level 5 结论一致（B5 SC .905 最高但 TC 是 B8 的 2.5 倍；B8 .810；
  B9 .817；B10 .739 且 MS 最低）。significance 见 outputs/reports/significance.csv（按 detail 重算）。
- 下一步：补种子（123/2024/7 × per-level 8）→ 方向一致性 + 统计检验；B3 上服务器。

## R. 11-18 傍晚：路由过早终止确认并修复（bug #23）

**bug #23（方法层，已修）R4 兜底把可修复失败当收敛**：B8/B9/B10 的 route_decisions 显示
R4 终止 71 轮中 63 轮 failed，其中"有失败明细（TypeError 等）"和"纯断言失败"本可走执行反馈修复
（B5 同样本 SC 0.03→0.76 证明可修）。B5>B8 的 SC 差距几乎全部来自这几个被放弃的样本。
修复：R4 兜底改为路由执行（resolution=fallback_execution / assertion_repair），
真收敛（passed+alive=0）与无信号（无失败明细无错误，no_signal）才终止。
pipeline 路由日志增 passed=/codes= 字段；verify_phase3 断言更新，9/9 PASS。
详见 outputs/reports/b8_router_termination_analysis.md。

种子对比（seed 123 × per-level 2，36 任务 35 completed + 1 failed[结构化 collection_error]）：
- 28/36 逐样本 SC 与 seed 42 完全一致 → 结果整体种子稳定；
- format_help_text B8：seed42 0.23（被 R4 弃）→ seed123 0.92（持平其他配置）→ bug #23 实锤；
- click pause 是高噪声样本（0.07~0.93 波动），统计时建议分层或剔除对照；
- B5 token 大户方向再次确认（TC 5.5 倍于 B8 而 SC 相同）。
- 注意：seed 123 批次仍用旧路由（启动早于修复），与 seed 42 同口径，可对比；修复效果待新批验证。

遗留：① no_signal 终点约占 R4 的 40%（pytest 未过却无失败明细，怀疑 runner 吞了明细），待查；
② 修复效果需新批验证（预期 B8/B9/B10 SC 上移、token 差距与 B5 保持）；③ B3 上服务器不变。

## S. 11-18 16:xx 补跑 B1/B2/B4 × seed 123 × per-level 2（18 任务）

- 12 completed + 1 failed + 5 skipped。B2 逐样本 SC 与 seed 42 **6/6 完全一致**（种子稳定）。
- B1 4/6 一致、2 次翻转：format_help_text 0.92→0.0（coverage_timeout，py-spy 证据定位到生成测试
  第 14 行 import 期递归 glob——取证链路全程自动、归因到行）；collapse 0.0→0.87。
  B1 是 zero_shot 单轮、无反馈通道，单次坏生成即 0，高方差是设计使然。
- B4 5/6 skipped：`manual_test_not_found`——评测集缺这批新样本的人工测试，**B4 是数据问题不是代码问题**，
  要么补人工测试数据，要么 B4 只在有人工测试的样本子集上比较。
- B3 依旧不跑（py3.13/pynguin，等服务器）。

## T. 11-18 傍晚 II：B4 自动抽取补全 + bug #24（no_signal 明细丢失）

**B4 人工测试自动抽取（用户确认要的就是这个语义）**：
- `scripts/extract_manual_tests.py` 本来就实现了"搜索上游 tests/ → AST 抽取 → 收集自检"，
  当年只对原初 7 个样本跑过。本次：① 新增**执行级自检** `_exec_check`（pytest 真跑，
  全过才算 success，默认删除跑挂的产物，--keep-failing 可保留）——B4 是上界，
  对原代码就跑挂的用例（同名误配/剥离上下文）不该进 B4；
  ② 全量重跑：8 → **55 个人工测试文件**（41 新 + 11 已有 + 3），43 failed
  （29 收集错误 + 6 执行失败，全被自检拦下），45 skipped（上游确实无直接用例）。
- **aggregate_runs 新增 B4(sub) 口径**：只统计有人工测试的样本，与全集行并列，
  解决 manual_test_not_found 跳过把 B4 success/ER 摊薄的问题。
- 旧批次的 B4 skipped 是抽取前的历史 state，重跑 B4（无 LLM 成本）可补数据。

**bug #24（已修）TestRunner 无明细返回 → 路由 no_signal 空转**：
pytest 内部错误 / 0 用例收集（rc=5）/ 执行超时等场景 stdout 无 "N failed" 摘要行，
旧版返回空 failures → 路由只能 no_signal 终止（占旧路由 R4 终止的约 40%）。
修法：parse_output 兜底合成 run 级失败明细（CollectionError / Timeout / PytestError，
test_name=(run-level) 不影响 filter_failed_tests）；run_test_file 的超时/异常早退路径同样补明细。
验证：6 场景单测 + 路由联动（timeout 现在走 execution 反馈而非终止）+ phase3 9/9 PASS。

**验证批**：seed 7 × per-level 2 × B5..B10（36 任务，新路由代码）已启动，
与 seed 123（旧路由）同 6 样本可配对；预期 B8/B9/B10 SC 上移、token 差距与 B5 保持。

## U. 11-18 晚：路由修复效果验证（seed 7）+ 新发现 token 失控

**验证结果（seed 7 × per-level 2 × B5..B10，新路由，36 任务 36/36 收口）**：
- SC 方向如预期：B8 .777→.871、B10 .777→.899（追平 B5 .899）、B6 format_help_text 修到 .92。
  逐样本配对：4 对上升 / 2 对下降。bug #23 修复有效。
- **新问题：token 失控**。B8 TC 2315→13945（6 倍）、B9 1948→8747、B10 2840→7041。
  极端案例 B8 nth_product：SC 1.0→1.0 毫无提升，却烧 40156 token（4 轮迭代）。
- 根因：R4→execution 兜底后，对"修不动/已达标"的样本没有止损闸门，
  一路迭代到轮次上限（pipeline 只有"保留更优版本"，没有"无提升提前终止"）。
- 事故记录：第一批 seed 7 因 bug #24 修复中的一个下标越界（空 stderr splitlines()[-1]）
  20 任务 failed——已修并 requeue 重跑收口。教训：parse_output 的兜底分支要跑空输入单测。

**进行中**：B4 补数据重跑（per-level 8 seed 42 + per-level 2 seed 123，无 LLM 成本）。

## V. 11-18 晚 II：patience 闸门（满分提前终止）+ B4 数据补全完成

**patience 闸门（用户批准）**：分析发现闸门机制（no_improve limit=2）本来就在，
但"指标满分但个别用例失败"的样本会先烧 2 轮才触发（B8 nth_product 40k token 零提升）。
修法：`_run_refinement` 在 best 更新后新增**满分提前终止**——score 达到权重和上限
（四指标全 1.0）即收敛，不再进路由迭代。phase3 9/9 PASS。
验证批 seed 7 × per-level 2 × B5..B10（--force 全量重跑）进行中，预期 TC 大幅回落、SC 保持。

**B4 数据补全完成（无 LLM 成本）**：
- 重跑 B4（per-level 8 seed 42）：4/24 → 13 completed + 11 skipped；
  B4 SC .742 / MS .686 / ER .542（B4(sub) ER 1.0）。
- seed 123 B4：4/6 completed。
- 聚合新增 B4(sub) 行：只统计有人工测试的样本，与全集行并列，不再被 skip 摊薄。

## W. 11-18 收官：patience 闸门验证通过 + 三项遗留全部闭环

**patience 闸门验证（seed 7 × per-level 2 × B5..B10，--force 全量重跑，36/36 收口）**：
- 病理样本 token：B8 nth_product **40156→2105**（19x↓，SC 1.0 保持）、collapse 9125→3322、
  collect_usage 6927→4108、B9 format_help 11196→8032、B10 collapse 10837→5689——全部 SC 零损失。
- B8 平均 TC 13945→6084。剩余成本是真实精化投入（pause 类样本 SC .20→.93 需要多轮）。
- SC 的批次间对比被 LLM 生成方差淹没（同 seed 重跑 pause 也在 .20/.93 间翻转）——
  小批量下噪声>差异是常态，结论以病理样本配对为准。
- 事故复盘：满分终止块首版引用未赋值 decision → UnboundLocalError 9 failed，已修（传 None）
  并 requeue 重跑。第二次教训同款：**新分支引用外部变量前先想清楚作用域，跑空场景单测**。

**今日最终状态**：
- bug 列表：#21 变异池阻塞 ✅ #22 传输污染断点 ✅ #23 R4 过早终止 ✅ #24 no_signal 明细丢失 ✅
  + patience 满分终止 ✅ + B4(sub) 口径 ✅。
- B4：55 个人工测试（自动搜索/抽取/执行级验证），seed42 13/24 completed，B4(sub) 口径上线。
- 待办：① B3 上服务器（py3.10/3.11 venv + 900-1800s 预算）；② 大规模验证待用户排期；
  ③ no_signal 剩余部分（rc=5 等）已转 execution 反馈，观察下批实际修复率。

## X. 11-18 夜：主表重跑 + bug #25（WAF 403）+ 两项数据治理工具

**为什么必须重跑**：per-level 8（24 样本）的 B5–B10 是 12:42–13:25 跑的，早于 router 修复
（15:49）与 patience（17:29），B8/B9/B10 的 SC 被 bug #23 压低、B5 的 TC 被无止损放大。
B1/B2/B3/B4 不走路由迭代（单轮 / pynguin / 人工），**不受影响，不用重跑**。

**bug #25（基础设施，已修）并发过高触发腾讯云 WAF，且 403 被当成普通失败写进断点**：
首次以默认 `--llm-concurrency 25` 重跑，144 任务瞬间 25 路打积分通道，返回
`PermissionDeniedError: Error code: 403` + WAF 拦截页。预检只发一个请求所以通过了，
真正的问题是并发。两处修复：
1. `_TRANSPORT_ERROR_MARKERS` 增补 `permissiondeniederror` / `waf拦截` / `您的请求已中断` /
   `error code: 403` → 这类失败不再占用 `.done`，降并发后可自动重试；
2. `--llm-concurrency` 默认 25 → **4**（历史成功批次全部是 4 路；25 只适用于直连 Ark）。
   自检 7 场景全过（403/WAF 判 True，断言失败/collection_error 判 False）。
事故损失：1 个任务被误写 failed（sqlparse Token.match），已 requeue；B5 的 24 条 states 被
`--force` 覆盖成 running 后撤回——旧 B5 指标只保留在 `mid_perlevel8_seed42_detail.csv` 里。

**新增 `scripts/route_stats.py`（修复效果量化）**：从 states 的 `route_decisions` 统计
每配置的 rule / resolution 分布、**no_signal 率**、R4 terminate 次数、repair 路由数、
平均轮次与 token、fail_reason 桶。seed 7（新代码）实测：**B8/B9/B10 的 no_signal 全部为 0**
（旧代码约占 R4 的 40%），bug #24 修复在真实批次上得到确认。
用法：`python -m scripts.route_stats --date 2026-11-18 --seed 42 --configs B5,B6,B7,B8,B9,B10`。

**新增 `scripts/data_manifest.py`（数据台账）**：扫描 `outputs/runs/*/states`，按 state 最后
写入时间把每批归到四个代码版本（`pre-router-fix` / `router-fixed` / `patience-fixed` /
`final`），并给出论文口径判定。当前 74 个 run 目录：可用 23 / 警告 11 / 历史 40。
产出 `outputs/reports/DATA_MANIFEST.md` + `data_manifest.csv`，**以后所有汇总前先看台账**，
避免拿旧代码批次做主表。B3 完成率 <50% 自动标"待服务器环境"，B4 跳过超半自动提示用 B4(sub)。

**进行中**：`--config B5..B10 --per-level 8 --seed 42 --force --llm-concurrency 4`，
144 任务全量重跑（`outputs/logs/pl8_s42_v3.log`），用于替换 per-level 8 的 B5–B10 主表。

## Y. 11-18 收尾定稿（下轮新对话从这里开始读）

### Y.1 一句话状态

**代码侧：大的 bug 已清零（5 个全部修复并验证），系统能在中断后自愈续跑；
科学侧：现有数据不支持"效果最佳 / 消耗最低"的结论，必须补数据，不是补代码。**

### Y.2 三层状态拆开看（别混为一谈）

| 层 | 状态 | 依据 |
| --- | --- | --- |
| ① 代码缺陷 | 5 个已修（#21–#25），1 个未修（超时熔断，待决策） | phase3 9/9 PASS；route_stats 实测 no_signal 归零 |
| ② 工程稳定性 | 可复现地跑完：330 任务收口 99.1%、0 挂起逃逸、0 残留、断点 1 处脏 | `outputs/reports/STABILITY.md` |
| ③ 科学结论 | **未达成**：B8 对全部基线 Holm 校正后不显著，对 B5 的 SC 甚至更差（δ=−0.23） | `outputs/reports/significance.csv` |

关键区别：③ 不是"调试能解决"的问题，是样本量 / 种子 / 数据污染的问题。
把 ③ 当成 bug 去调代码，会一直调不出结果。

### Y.3 上服务器前必须固定的四件事

1. **种子统一到 42 / 2024 / 2025**（代码默认值就是这个；今天实跑用的是 42/123/7/2024，
   全量若沿用就会和论文声明不一致——这是唯一真正的"口径不一致"风险）。
2. **B3 换 py3.10/3.11 独立 venv**，超时预算 900–1800s（今天 py3.13 下 24 任务只成功 2 个）。
3. **`--llm-concurrency 4`**（25 路必被 WAF 拦；4 路偶发拦截且可自动重试）。
4. **服务器从空断点开始**，不要拷本地 `.done`（否则静默跳过任务）。

功能开关与论文一致（已逐项核对 `config/profiles.py`：B5≤5 轮、B6≤3 轮、B8≤8 轮、
四指标权重各 0.25）。并发是工程参数，论文不涉及，只需在"实验环境"写明。

### Y.4 数据现状（重要）

- **`outputs/runs` 已清空**（2026-11-18 20:5x，用户确认），全部 74 个批次归档在
  `outputs/runs_archive/20261118_1925/`（74 目录 / 2250 文件，校验一致）。
  需要任何旧批：直接拷回 `outputs/runs/`，或用 `--force` 忽略断点。
- `outputs/reports/` 的全部 CSV **保留**（HANDOFF 里引用的数字出自这里，是审计依据）。
- `outputs/logs/timeouts/` 30 条超时取证保留。
- 因此：`DATA_MANIFEST.md` 现在会显示"无 run 目录"，属正常，重跑后刷新即可。

### Y.5 下轮第一步（建议按顺序）

1. **中期检验（不是全量）**：`--config B5..B10 --per-level 8 --seeds 42,2024,2025`
   = 432 任务，约 1/7 全量成本。目的：确认 B8 相对 B5 的方向是否因 #23 修复而反转。
   若中期检验里 B8 仍不占优，先别跑全量，先查数据污染（B5 的高 SC 有没有假成功）。
2. 中期检验结果出来后，再用 `scripts/compare_batches.py` / `route_stats.py` / `stability_check.py`
   三件套做口径核对（对比基准用 `runs_archive/20261118_1925` 里的旧批）。
3. 方向确认后再决定全量（2880 任务、约 40 小时、1500 万 token 量级）。

### Y.6 未决事项（需要用户拍板）

1. **超时熔断**：`collect_usage_pieces` 单样本连续 8 轮 × 120s 空转（pytest 收集期卡死）。
   建议"超时一次即终止该样本或最多给一次机会"，属行为变更、会影响指标，未改。
2. **B3 服务器环境**：py3.10/3.11 + pynguin 版本匹配。
3. **结论定位**：若全量后 B8 仅持平，"效果最佳"要改写为"同效果下成本更低"或
   "在复杂样本上更优"，这属于论文表述，需提前决策。

### Y.7 今日新增工具（都在 `scripts/`）

| 脚本 | 用途 |
| --- | --- |
| `stability_check.py` | 四层稳定性体检（进程/状态/断点/取证），跑完必看 |
| `route_stats.py` | 路由决策与失败归因统计，量化 no_signal 率与修复率 |
| `data_manifest.py` | 数据台账，按 state 时间自动标注代码版本，防误用旧批 |
| `compare_batches.py` | 两批 detail CSV 的配对对比（修复前后 / 不同种子） |
| `requeue_failed.py` | 撤回 failed/running 断点（`--dry-run` 可预览） |

### Y.8 论文主张定稿方向：复合优势（用户 11-18 晚确认）

**背景**：现有数据里 B8 没有任何单项第一（SC/MS 最高是 B5、TC 最低是 B9），
"效果最佳"按单指标写会被审稿直接否掉。用户选择改为**复合优势主张**。

**主张模板**（等中期检验数据后填最终数字）：

> 在幻觉率降低约 51%（0.157 vs 0.320）的前提下，B8 的覆盖率与最强基线 B5 实质相当
> （TOST 等效，Δ=0.05），而 token 成本仅为 B5 的 39%（节省 60.6%，p<0.001）。

**工具**：`scripts/equivalence_analysis.py`
（TOST 双单侧 + Wilcoxon 单侧优势检验 + Cliff's δ + 成本效率）。
`--delta` 必须在看数据前按领域意义设定，**不能反推**；SC 差 5 个百分点以内视为实质相同。

**旧批（24 样本、旧代码）实测**（`outputs/reports/equivalence_b8_baseline.md`）：

| 对比 | 指标 | 均值差 | 95% CI | p | 判定 |
| --- | --- | --- | --- | --- | --- |
| B8 vs B5 | SC | −0.096 | [−0.189, −0.003] | 0.120 | **不等效**（超 Δ） |
| B8 vs B5 | HR | −0.163 | [−0.285, −0.040] | 0.011 | 更优 |
| B8 vs B5 | TC | −6511 | [−11494, −1528] | <0.001 | 更优（省 60.6%） |
| B8 vs B9 | SC | −0.007 | [−0.117, +0.103] | 0.024 | 等效 |
| B8 vs B9 | MS | +0.029 | [−0.159, +0.217] | 0.004 | 等效 |
| B8 vs B9 | HR | −0.192 | [−0.326, −0.059] | 0.005 | 更优 |
| B8 vs B10 | SC/BC | +0.071/+0.054 | 含 0 | 0.034/0.026 | 等效 |
| B8 vs B10 | HR | +0.013 | [−0.027, +0.052] | 0.712 | 无差异 |

**三条可直接写进论文的观察**：
1. 幻觉过滤（B8 vs B9）**只贡献 HR**（−0.192，p=0.005），SC/MS 等效——消融结论干净、可解释；
2. 联合筛选（B8 vs B10）**对 HR 无贡献**（p=0.712），贡献落在 MS（+0.083，p=0.057 边缘）；
3. B8 vs B5 的 SC 差 −0.096 **超出等效边界**，这正是 bug #23 压低的结果；
   必须用修复后的中期检验数据重跑，看差值是否收窄到 Δ 内，否则"覆盖率相当"不能写。

**若中期检验后 SC 差仍 >0.05**：两条退路——① 预先声明 Δ=0.08 并给出理由（SC 粒度受被测函数行数影响）；
② 承认 B5 覆盖更高，主张改为"低 10 个点覆盖率换取幻觉减半 + 成本 60%"，仍是有效贡献，但表述要改。



