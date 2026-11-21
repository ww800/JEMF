"""
实验记录模型（步骤8）
=====================================
定义实验落盘所需的三层记录结构：
- SampleRecord：被测样本元数据（文件 / 方法 / 复杂度等）
- RoundRecord：单个迭代轮的指标与产物（执行 / 变异通道共用）
- RunRecord：一次完整运行（样本 + 多轮记录 + 最终指标）

所有模型均可直接 `model_dump()` 为 JSON 友好字典，
由 core/recorder.py 追加写入 records.jsonl。
"""

from pydantic import BaseModel, Field
from typing import Any, Dict, List, Optional


class SampleRecord(BaseModel):
    """被测样本元数据（一条方法级样本的静态信息）"""

    sample_id: str = Field(description="样本唯一标识")
    project: str = Field(default="", description="项目名")
    commit: str = Field(default="", description="代码版本（commit hash 或标记）")
    file: str = Field(description="被测文件路径")
    class_name: Optional[str] = Field(default=None, description="类名（模块级函数为 None）")
    method_name: str = Field(description="被测方法名")
    loc: int = Field(default=0, ge=0, description="方法代码行数（LOC）")
    cyclomatic_complexity: int = Field(default=1, ge=0, description="圈复杂度")
    complexity_level: str = Field(default="low", description="复杂度等级：low / medium / high")
    function_type: str = Field(default="function", description="函数类型：function / method / async")


class RoundRecord(BaseModel):
    """单个迭代轮的实验记录（执行反馈与变异反馈共用）"""

    round_index: int = Field(ge=1, description="轮次序号，从 1 开始")
    config_name: str = Field(description="实验配置名：B5 / B6 等")
    # 2026-11-18 新增：records.jsonl 此前没有样本归属，失败/耗时无法按样本查
    sample_id: Optional[str] = Field(default=None, description="样本标识（项目::文件::方法）")
    channel: str = Field(description="反馈通道：execution / mutation")
    test_code: str = Field(default="", description="本轮测试代码快照")
    statement_coverage: float = Field(default=0.0, ge=0.0, le=1.0, description="语句覆盖率")
    branch_coverage: float = Field(default=0.0, ge=0.0, le=1.0, description="分支覆盖率")
    executable_rate: float = Field(default=0.0, ge=0.0, le=1.0, description="可执行率（测试可运行比例）")
    mutation_score: float = Field(default=0.0, ge=0.0, le=1.0, description="变异得分（MS）")
    hallucination_rate: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="幻觉率（步骤25+ 填充，本阶段留空位 0.0）",
    )
    token_cost: int = Field(default=0, ge=0, description="本轮 token 消耗（prompt + completion）")
    seed: int = Field(default=0, description="本轮使用的随机种子")
    raw_response_path: Optional[str] = Field(default=None, description="原始 LLM 响应文件路径")
    status: str = Field(default="running", description="本轮状态：success / failed / timeout / budget_exhausted")
    fail_reason: Optional[str] = Field(default=None, description="失败原因（结构化错误码或说明）")
    # ---- 步骤 33～42：阶段三可追溯字段（可选，默认值保持旧行为） ----
    prompt_mode: str = Field(default="", description="本轮使用的 Prompt 模式（zero_shot / cot / not_applicable）")
    route_rule: Optional[str] = Field(default=None, description="本轮命中的路由规则：R1 / R2 / R3 / R4")
    route_resolution: Optional[str] = Field(default=None, description="R3 冲突消解方向")
    route_rationale: str = Field(default="", description="路由判定依据（供论文路由分布统计）")


class RunRecord(BaseModel):
    """一次完整运行的记录（断点续跑与最终报告的基本单元）"""

    run_id: str = Field(description="运行标识：日期_配置名_种子")
    sample: SampleRecord = Field(description="被测样本元数据")
    config_name: str = Field(description="实验配置名：B5 / B6 等")
    rounds: List[RoundRecord] = Field(default_factory=list, description="各轮记录")
    final_metrics: Dict[str, Any] = Field(default_factory=dict, description="最终指标汇总")
    started_at: str = Field(description="开始时间（ISO 格式）")
    finished_at: Optional[str] = Field(default=None, description="结束时间（ISO 格式）")
    status: str = Field(default="running", description="运行状态：running / completed / failed / aborted")
    # ---- 步骤 33～42：阶段三可追溯字段（可选，默认值保持旧行为） ----
    approx_sota: bool = Field(default=False, description="是否为外部同类方法的机制近似实现（B7）")
    prompt_mode: str = Field(default="", description="本次运行使用的 Prompt 模式")
    model_name: str = Field(default="", description="本次运行使用的模型名（换基座时可区分；B3/B4 为空）")
