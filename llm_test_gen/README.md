# LLM Unit Test Generator

基于大模型反馈闭环的单元测试生成工具：利用 LLM 自动生成、迭代优化单元测试，并通过变异测试与幻觉过滤保证质量。

## 目录结构

```
llm_test_gen/
├── config/                  # 配置与基础层：全局配置、常量枚举
│   ├── __init__.py
│   ├── config.py            # 模型、迭代、过滤、路径配置
│   └── constants.py         # 常量枚举定义
│
├── core/                    # 核心流程层：主流程编排、状态机
│   ├── __init__.py
│   └── pipeline.py          # 主流程状态机框架
│
├── models/                  # 数据模型层：结构化上下文对象
│   ├── __init__.py
│   ├── context.py           # 代码上下文对象定义
│   └── result.py             # 测试结果/评估报告对象
│
├── modules/                 # 能力模块层：原子能力模块
│   ├── __init__.py
│   ├── code_parser.py       # 代码解析（AST提取）
│   ├── prompt_builder.py    # 提示构造
│   ├── llm_client.py        # 模型接入抽象层
│   ├── executor.py          # 执行反馈（pytest封装）
│   ├── mutator.py           # AST变异模块
│   ├── hallucination_filter.py  # 幻觉过滤（六级规则）
│   └── selector.py          # 联合筛选
│
├── utils/                   # 通用工具层
│   ├── __init__.py
│   ├── logger.py            # 日志工具
│   └── helpers.py           # 通用辅助函数
│
├── outputs/                 # 输出层
│   ├── experiments/         # 实验原始数据
│   ├── reports/             # 评估报告
│   └── logs/                 # 运行日志
│
├── main.py                  # 入口脚本
├── requirements.txt         # 依赖清单
└── README.md                # 项目说明
```
