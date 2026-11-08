# data/manual_tests —— B4 人工测试上界产物目录

本目录存放从各开源项目**官方测试套件**中静态抽取出的、覆盖目标方法的开发者测试函数，
供 `modules/manual_test_loader.py` 读取，作为 B4（人工测试上界）基线的输入。

## 为什么不入库

抽取产物是第三方测试代码，派生自上游项目，可由脚本确定性重建；`.gitignore` 只放行
本 README 与 `manual_tests_manifest.json`。

## 目录结构

```
manual_tests/
├── README.md                    # 本文件（入库）
├── manual_tests_manifest.json   # 抽取清单（入库，含每条样本的 status / reason）
├── more-itertools/<method>.py   # 抽取产物（不入库）
├── python-dateutil/<method>.py
├── sqlparse/<method>.py
├── pyparsing/<method>.py
├── click/<method>.py
└── packaging/<method>.py
```

## 重建方式

```bash
cd llm_test_gen

# 只做静态扫描，不写文件
python -m scripts.extract_manual_tests --limit 2 --dry-run

# 全量抽取（读取 data/projects/ 上游测试套件，不执行测试）
python -m scripts.extract_manual_tests
```

脚本只读取上游测试源码，不修改、不执行；抽取失败按 `status` 记录到 manifest，
不抛异常。重建前需确保 `data/projects/` 与 `outputs/dataset/eval_set_120.csv` 已就位。

## 论文口径

B4 为效果上界参考，`primary_comparison=False`，**不参与显著性检验**。
报告 B4 时须以 `manual_tests_manifest.json` 中 `status=success` 的条数为有效样本数，
未成功抽取的样本如实说明，不得按全部评测集样本数计。
