"""
阶段五实验配置（步骤 48～54）
=====================================
集中管理全量实验与统计分析的参数，保证业务代码零硬编码：

1. 评测集来源：默认指向 outputs/dataset/eval_set_120.csv（阶段四产物）
2. 受控缺陷集：抽样规模、随机种子、注入场景开关、产物目录
3. 分组统计边界：loc 小/中/大 与 cc ≤5/5~10/>10 的分组阈值
   （cc 边界取自实验步骤 52 的口径；loc 阈值作为可调参数，支持 .env 覆盖）
4. 统计检验：显著性水平 α（默认 0.05，Holm-Bonferroni 校正）
5. 产物目录：experiments（每次运行 manifest）与 reports（汇总表）

所有字段均可用 EXP_ 前缀环境变量覆盖，命令行参数优先级最高。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List

from pydantic import BaseModel, Field

from config.constants import PROJECT_ROOT, EXPERIMENTS_DIR, REPORTS_DIR


# ============================================================
# 1. 受控缺陷场景常量（步骤 48）
# ============================================================
#: 四类受控缺陷场景标识（与 modules/defect_injector.py 的规则一一对应）
SCENARIO_NULL_INPUT: str = "null_input"          # 空输入：删除/弱化空值与边界判断分支
SCENARIO_EXTREME_VALUE: str = "extreme_value"    # 极值：比较边界数值偏移（如 < n → < n-1）
SCENARIO_EXCEPTION_PATH: str = "exception_path"  # 异常路径：删除 raise 或泛化异常类型
SCENARIO_FLOAT_PRECISION: str = "float_precision"  # 浮点精度：删除 round/容差处理

ALL_SCENARIOS: List[str] = [
    SCENARIO_NULL_INPUT,
    SCENARIO_EXTREME_VALUE,
    SCENARIO_EXCEPTION_PATH,
    SCENARIO_FLOAT_PRECISION,
]


# ============================================================
# 2. 阶段五实验配置
# ============================================================
class ExperimentConfig(BaseModel):
    """阶段五全量实验与统计分析的全部可调参数"""

    # ---- 评测集来源（步骤 49 默认样本源） ----
    eval_csv: Path = Field(
        default=PROJECT_ROOT / "outputs" / "dataset" / "eval_set_120.csv",
        description="默认评测集 CSV（阶段四产物，含 is_backup 列）",
    )

    # ---- 受控缺陷集（步骤 48） ----
    defect_set_size: int = Field(
        default=25, gt=0, description="受控缺陷集规模（从主选样本分层抽取）"
    )
    defect_seed: int = Field(default=42, description="缺陷集抽样/注入固定随机种子")
    defect_scenarios: List[str] = Field(
        default_factory=lambda: list(ALL_SCENARIOS),
        description="启用注入的缺陷场景（空输入/极值/异常路径/浮点精度）",
    )
    defects_dir: Path = Field(
        default=PROJECT_ROOT / "outputs" / "defects",
        description="受控缺陷集产物目录（缺陷版本 + manifest + 人工确认表）",
    )

    # ---- 分组统计边界（步骤 52） ----
    loc_small_max: int = Field(default=10, gt=0, description="loc 小分组上界（含）")
    loc_medium_max: int = Field(default=25, gt=0, description="loc 中分组上界（含），之上为大")
    cc_low_max: int = Field(default=5, gt=0, description="cc 低分组上界（≤5）")
    cc_medium_max: int = Field(default=10, gt=0, description="cc 中分组上界（5~10），之上为高")

    # ---- 统计检验（步骤 53） ----
    significance_alpha: float = Field(
        default=0.05, gt=0.0, lt=1.0, description="显著性水平 α（Holm-Bonferroni 校正后判定）"
    )

    # ---- 产物目录 ----
    experiments_dir: Path = Field(
        default=EXPERIMENTS_DIR, description="每次运行 manifest 与失败归因落盘目录"
    )
    reports_dir: Path = Field(
        default=REPORTS_DIR, description="汇总/检验/成本报告输出目录"
    )

    def loc_group(self, loc: int) -> str:
        """loc 分组标签：小 / 中 / 大"""
        if loc <= self.loc_small_max:
            return "小"
        if loc <= self.loc_medium_max:
            return "中"
        return "大"

    def cc_group(self, cc: int) -> str:
        """cc 分组标签：<=5 / 5-10 / >10（步骤 52 口径）"""
        if cc <= self.cc_low_max:
            return "<=5"
        if cc <= self.cc_medium_max:
            return "5-10"
        return ">10"


# ============================================================
# 3. 环境变量读取辅助（与 config/dataset.py 同风格）
# ============================================================
def _env_str(key: str, default: str) -> str:
    value = os.environ.get(key)
    return value if value is not None else default


def _env_int(key: str, default: int) -> int:
    value = os.environ.get(key)
    return int(value) if value is not None and value.strip() else default


def _env_float(key: str, default: float) -> float:
    value = os.environ.get(key)
    return float(value) if value is not None and value.strip() else default


def _env_path(key: str, default: Path) -> Path:
    value = os.environ.get(key)
    return Path(value) if value else default


def _env_str_list(key: str, default: List[str]) -> List[str]:
    value = os.environ.get(key)
    if not value:
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


def load_experiment_config(overrides: Dict[str, object] | None = None) -> ExperimentConfig:
    """
    从环境变量构建阶段五配置，并允许调用方（命令行）覆盖。

    参数:
        overrides: 需要覆盖的字段（命令行参数优先于环境变量）
    """
    config = ExperimentConfig(
        eval_csv=_env_path(
            "EXP_EVAL_CSV", PROJECT_ROOT / "outputs" / "dataset" / "eval_set_120.csv"
        ),
        defect_set_size=_env_int("EXP_DEFECT_SET_SIZE", 25),
        defect_seed=_env_int("EXP_DEFECT_SEED", 42),
        defect_scenarios=_env_str_list("EXP_DEFECT_SCENARIOS", ALL_SCENARIOS),
        defects_dir=_env_path("EXP_DEFECTS_DIR", PROJECT_ROOT / "outputs" / "defects"),
        loc_small_max=_env_int("EXP_LOC_SMALL_MAX", 10),
        loc_medium_max=_env_int("EXP_LOC_MEDIUM_MAX", 25),
        cc_low_max=_env_int("EXP_CC_LOW_MAX", 5),
        cc_medium_max=_env_int("EXP_CC_MEDIUM_MAX", 10),
        significance_alpha=_env_float("EXP_SIGNIFICANCE_ALPHA", 0.05),
        experiments_dir=_env_path("EXP_EXPERIMENTS_DIR", EXPERIMENTS_DIR),
        reports_dir=_env_path("EXP_REPORTS_DIR", REPORTS_DIR),
    )
    if overrides:
        config = config.model_copy(update=overrides)
    return config


@lru_cache(maxsize=1)
def get_experiment_config() -> ExperimentConfig:
    """获取阶段五配置单例（首次调用时读取环境变量）"""
    return load_experiment_config()


__all__ = [
    "SCENARIO_NULL_INPUT",
    "SCENARIO_EXTREME_VALUE",
    "SCENARIO_EXCEPTION_PATH",
    "SCENARIO_FLOAT_PRECISION",
    "ALL_SCENARIOS",
    "ExperimentConfig",
    "load_experiment_config",
    "get_experiment_config",
]
