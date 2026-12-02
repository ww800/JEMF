# results/ — 论文复现数据（审稿人向）

本目录存放论文《JEMF》各表格与统计结论所依据的聚合数据。所有文件均为只读产物，
由 `scripts/stats_official.py` 等脚本从 `outputs/runs/` 的原始运行记录计算得出。

| 文件 | 论文对应位置 | 内容 |
|---|---|---|
| `significance_official.csv` | 4.4/4.5 节、表 5 | **论文全部 p 值的唯一权威来源**：B8 对各基线及消融的逐 (sample_id, seed) 配对 Wilcoxon 检验 + Cliff's δ + Holm-Bonferroni 校正（completed 样本） |
| `cost_analysis_qwen.csv` | 4.7.4 | 各配置成本效率（cost_MS = TC/(100×MS)，MS 以小数计） |
| `contribution_decomposition_qwen_fixed.csv` | 4.7.3 | 单基座单批次口径的组件贡献分解 |
| `mutmut_crosscheck*.csv` | 4.5 节 | mutmut 全量交叉验证（3 种子），验证自研变异执行与 mutmut 的一致性（ρ≈0.75） |
| `alpha_sensitivity_verify.csv` | 4.5 节（3） | α 敏感性离线回放（26 个有效样本 × 9 个 α）：α=0.4 回放 SC 与正式实验 26/26 一致，α≥0.4 饱和 |
| `hr_filter_replay_full.xlsx` | 4.4 节、第 5 节 | 幻觉过滤器全量离线回放（305 条被剔除测试：H4 不可达 136 / rule3 重复 94 / rule1 符号 42 / rule6 虚构资源 26 / parse_error 7） |
| `b11_offline_replay_full.csv` | 3.3 节、4.6 节（RQ7） | B11 控制组离线回放：对 B5 的 120 方法×3 种子共 360 条输出加装 B8 同一过滤器，逐样本记录过滤前/后 HR、剔除测试数。结果：HR 31.44%→12.45%（−18.99pp），剔除 963/3946（24.4%），HR(B11) 与 HR(B8)=13.39% 仅差 0.94pp。脚本见 `scripts/b11_offline_replay.py`，复用 `run_baseline.extract_method_source` 保证 target_code 与主实验同源，不调用 LLM |
| `full_simple_minimax_seed42-2024-2025.csv` | 4.8 节 | 跨基座复现（MiniMax-M3.1-Flash）简单层全量逐样本数据（3 种子，1080 行） |
| `full_complex_minimax_seed42-2024-2025.csv` | 4.8 节 | 跨基座复现（MiniMax-M3.1-Flash）复杂层全量逐样本数据（3 种子，720 行） |

## 口径说明（重要）

- 论文主表数据基座为 **qwen-plus**（阿里云百炼，关思考），逐样本原始运行记录
  （`outputs/runs/<run_id>/samples/*.json`）体积较大未随仓库分发，如需可联系作者获取。
- 主表统计与显著性检验的完整复现路径见仓库 README 的「论文数据复现」一节。
- `hr_filter_replay_full.xlsx` 中的规则编号与论文 2.4 节定义 1 的四类幻觉测试对应；
  H2（断言恒真）类在框架中标记为"待补强"而非剔除，故不在被剔除集合中。
