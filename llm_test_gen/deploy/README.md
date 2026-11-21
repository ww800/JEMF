# 上服务器跑批量实验 · 部署包

本目录是"把实验从本机搬到服务器 7×24 跑"所需的一键脚本。目标：**不需要改任何实验代码**，四条命令完成部署。

## 目录内容

| 文件 | 作用 |
|---|---|
| `preflight.py` | 环境自检：Python/依赖/数据集/磁盘/LLM 通道是否就绪 |
| `start_proxy.sh` | 启动/停止 WorkBuddy 积分通道转换服务（Node，127.0.0.1:8756） |
| `run_batch.sh` | 批量跑：断点续跑 + 每轮 timeout 看门狗 + 自动重启直到跑完 |
| `check_acceptance.py` | 验收检查：成功率、指标完整性、是否存在链路级异常 |

## 一次性准备

```bash
# 1) 拉代码
git clone <你的仓库> && cd llm_test_gen/..

# 2) Python 环境（3.10+）
python3 -m venv .venv && source .venv/bin/activate
pip install -r llm_test_gen/requirements.txt

# 3) Node 20+（积分通道需要；不用积分通道可跳过，改用豆包/MiniMax 官方 Key）
curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt install -y nodejs

# 4) 环境变量：复制模板并填 LLM 配置
cp llm_test_gen/.env.example llm_test_gen/.env   # 若无模板，直接用本机那份 .env
```

## 每台机器上线三步

```bash
cd llm_test_gen

# ① 启动积分通道（后台常驻）
bash deploy/start_proxy.sh start

# ② 自检（--llm 会消耗一次极小额度做真实调用）
python deploy/preflight.py --llm

# ③ 开跑（默认全配置，样本数按需改）
LIMIT=0 CONC=12 nohup bash deploy/run_batch.sh > outputs/logs/nohup_batch.out 2>&1 &
# 查看进度
tail -f outputs/logs/batch_*.log
```

跑完（或中途想确认）执行验收：

```bash
python deploy/check_acceptance.py --min-success 0.66
```

## 关键参数（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `CONFIGS` | `all` | 跑哪些配置，如 `B8` 或 `B1,B5,B8` |
| `LIMIT` | `3` | 取前 N 个样本；`0` = 全量（120 个） |
| `COMPLEXITY` | `complex` | `simple` / `medium` / `complex` / `all` |
| `SEED` | `42` | 随机种子 |
| `CONC` | `10` | LLM 并发；**建议 10~15**，过高会触发限流/超时 |
| `ROUND_TIMEOUT` | `6h` | 单轮外层超时（看门狗） |
| `MAX_ROUNDS` | `100` | 最多自动续跑轮次 |

## 注意事项

- **不要用 `| tee` 启动**：SSH 断连会连带杀死进程，改用 `nohup ... > 文件 2>&1 &`。
- 中断了直接重跑 `run_batch.sh`，`.done` 标记会自动跳过已完成任务，不会重复消耗额度。
- 换模型会生成新的 run 目录（run_id 含模型名），旧数据不会被覆盖，也不会被误判为已完成。
- 积分通道依赖 `start_proxy.sh` 常驻；机器重启后需要重新 `start`（可加 systemd 开机自启）。

## 两个基线配置的前置条件（B3 / B4）

| 配置 | 前置条件 | 不满足时表现 |
|---|---|---|
| B3 Pynguin | **Python 3.10 独立虚拟环境**（`pynguin==0.48.0` 只支持 3.10；3.12/3.13 会因 `cannot pickle '_abc._abc_data'` 或超时失败） | 全部 failed，但不影响其余 9 个配置 |
| B4 人工基线 | `data/manual_tests/<项目>/<方法>.py` 存在；用 `python -m scripts.extract_manual_tests` 生成（会自动跑 `pytest --collect-only` 自检） | 记 skipped 或明确失败原因，不阻塞其余配置 |

B3 单独环境的做法（不影响主环境）：

```bash
python3.10 -m venv .venv310
.venv310/bin/pip install -r llm_test_gen/requirements.txt
# 只跑 B3 时用这个解释器
PY=.venv310/bin/python CONFIGS=B3 bash deploy/run_batch.sh
```

**B4 的抽取规则**（`scripts/extract_manual_tests.py`，2026-11-17 修订）：

1. **只抽直接覆盖目标方法的用例** + 必要的 `setUp/tearDown`；
   大型测试类（pyparsing 的 `test_unit.py` 上万行）整类搬运会把变异测试拖到几小时；
2. **按引用闭包带上模块级常量与辅助基类**（如 `python_impl`、`class TestCase`）；
   只拷函数体会导致 `NameError`，整文件收集失败；
3. **剥离依赖兄弟类注入 fixture 的 hook**（如 `suite_context = None` + `setUp.restore()`）；
4. **落盘前自检 `pytest --collect-only`**，收集失败直接判 failed 并删除产物，
   不让坏文件进入主流程（否则 B4 会以 `collection_error` 记 0 分，污染上界）。

若某样本仍抽不出来，会记 `manual_test_helper_dependency` /
`manual_test_collection_error` 等明确原因，论文中如实说明"该样本人工测试不可独立抽取"。

## 覆盖率执行超时（防止死循环挂死整批）

生成的测试可能死循环（实测 pyparsing `indentedBlock` 在异常 indent 栈上无限回溯）。
覆盖率分析因此改为**子进程 + 硬超时**，超时杀整棵进程树，单样本记
`CoverageTimeoutError: coverage_timeout`，不影响其余任务：

```bash
JEMF_COVERAGE_TIMEOUT=180   # 秒，默认 180；网络慢/大项目可放大
```



## 结果汇总

```bash
python scripts/aggregate_results.py      # 项目原有汇总脚本
# 或在 deploy 体系里直接看：
python deploy/check_acceptance.py
```
