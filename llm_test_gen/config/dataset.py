"""
评测集构建配置（步骤 43～47，阶段四）
=====================================
集中管理评测集构建的全部参数与项目候选清单，保证业务代码零硬编码：

1. 运行模式：smoke（内置玩具项目单方法冒烟）/ full（真实项目全量构建）
2. 目标样本量与分层比例：简单 30% / 中等 50% / 复杂 20%（与论文 3.2 节一致）
3. 抽样参数：固定随机种子、15% 失败余量、复核比例 20%
4. 项目来源：PyPI sdist（GitHub 在当前网络不可达，以"固定版本 + sha256"替代 commit）
5. 路径参数：项目源码目录、sdist 缓存目录、产物目录

用户后续跑 120 或 500 个样本时，只需修改 DATASET_TARGET_SIZE，
无需改动任何业务代码；命令行 --target-size 优先级高于环境变量。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List

from pydantic import BaseModel, Field

from config.constants import (
    PROJECT_ROOT,
    EVAL_TARGET_METHOD_COUNT,
    EVAL_SIMPLE_RATIO,
    EVAL_MEDIUM_RATIO,
    EVAL_COMPLEX_RATIO,
)


# ============================================================
# 1. 项目候选数据模型（纯数据，不含任何下载/解析逻辑）
# ============================================================
class ProjectCandidate(BaseModel):
    """单个候选开源项目的来源元数据"""

    package: str = Field(description="PyPI 包名（同时用作本地项目目录名）")
    domain: str = Field(description="功能领域（6 个项目必须互不相同）")
    license: str = Field(description="许可证（仅接受 MIT / BSD / Apache 等宽松许可）")
    expected_version: str = Field(description="固定版本号（替代 commit，保证可复现）")
    pypi_url: str = Field(description="PyPI 项目页地址（清华镜像 simple 索引）")
    smoke_method: str = Field(
        default="",
        description="单方法冒烟验证所选的公开方法名（仅首个项目使用）",
    )
    alternates: List[str] = Field(
        default_factory=list,
        description="同领域备选包名（主包失败时按顺序替换）",
    )
    note: str = Field(default="", description="备注（许可证口径等）")


# ============================================================
# 2. 六个主候选项目（按优先级）
# ============================================================
# 筛选标准：1000～10000 行纯 Python、依赖少、自带 pytest 测试、宽松许可证、领域互不相同。
PROJECT_CANDIDATES: List[ProjectCandidate] = [
    ProjectCandidate(
        package="more-itertools",
        domain="迭代算法",
        license="MIT",
        expected_version="10.5.0",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/more-itertools/",
        smoke_method="one",
        alternates=["toolz", "iteration_utilities"],
        note="无第三方运行时依赖，单方法冒烟首选",
    ),
    ProjectCandidate(
        package="python-dateutil",
        domain="日期时间",
        license="Apache-2.0 OR BSD-3-Clause",
        expected_version="2.9.0.post0",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/python-dateutil/",
        alternates=["pytz", "arrow"],
        note="双许可证，取宽松许可分支",
    ),
    ProjectCandidate(
        package="sqlparse",
        domain="SQL 解析",
        license="BSD-3-Clause",
        expected_version="0.5.3",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/sqlparse/",
        alternates=["sqlglot", "moz-sql-parser"],
        note="",
    ),
    ProjectCandidate(
        package="pyparsing",
        domain="解析器构建",
        license="MIT",
        expected_version="3.2.1",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/pyparsing/",
        alternates=["parsimonious", "lark"],
        note="",
    ),
    ProjectCandidate(
        package="click",
        domain="命令行",
        license="BSD-3-Clause",
        expected_version="8.1.8",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/click/",
        alternates=["typer", "docopt"],
        note="",
    ),
    ProjectCandidate(
        package="packaging",
        domain="版本与依赖",
        license="Apache-2.0 OR BSD-2-Clause",
        expected_version="24.2",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/packaging/",
        alternates=["semver", "dephell-versioning"],
        note="双许可证，取宽松许可分支",
    ),
]


# ============================================================
# 3. 同领域备选项目（主候选不可用时按顺序替换）
# ============================================================
ALTERNATE_CANDIDATES: List[ProjectCandidate] = [
    ProjectCandidate(
        package="cachetools",
        domain="缓存",
        license="MIT",
        expected_version="5.5.0",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/cachetools/",
        note="备选：缓存数据结构",
    ),
    ProjectCandidate(
        package="sortedcontainers",
        domain="数据结构",
        license="Apache-2.0",
        expected_version="2.4.0",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/sortedcontainers/",
        note="备选：有序容器",
    ),
    ProjectCandidate(
        package="cerberus",
        domain="数据校验",
        license="MIT",
        expected_version="1.3.7",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/cerberus/",
        note="备选：模式校验",
    ),
    ProjectCandidate(
        package="tenacity",
        domain="重试控制",
        license="Apache-2.0",
        expected_version="9.0.0",
        pypi_url="https://pypi.tuna.tsinghua.edu.cn/simple/tenacity/",
        note="备选：重试策略",
    ),
]


# ============================================================
# 4. 评测集构建配置
# ============================================================
class DatasetConfig(BaseModel):
    """阶段四评测集构建的全部可调参数"""

    # ---- 运行模式 ----
    mode: str = Field(default="smoke", description="smoke / full")

    # ---- 抽样规模 ----
    target_size: int = Field(
        default=EVAL_TARGET_METHOD_COUNT, gt=0, description="主选样本目标量（默认 120）"
    )
    seed: int = Field(default=42, description="分层抽样固定随机种子")
    sample_ratio: float = Field(
        default=1.15,
        gt=1.0,
        description="候选池放大比例：round(target × ratio)，多出部分标记为备用样本",
    )
    review_ratio: float = Field(
        default=0.2, gt=0.0, le=1.0, description="真值标注抽样复核比例（20%）"
    )

    # ---- 分层比例（论文 3.2 节口径） ----
    simple_ratio: float = Field(default=EVAL_SIMPLE_RATIO, description="简单层占比 30%")
    medium_ratio: float = Field(default=EVAL_MEDIUM_RATIO, description="中等层占比 50%")
    complex_ratio: float = Field(default=EVAL_COMPLEX_RATIO, description="复杂层占比 20%")

    # ---- 方法提取门槛 ----
    inventory_min: int = Field(
        default=200, gt=0, description="候选方法池目标下限（不足时记录 shortage）"
    )
    min_effective_lines: int = Field(
        default=3, gt=0, description="方法最少有效代码行数（剔除单行包装函数）"
    )

    # ---- 冒烟模式 ----
    smoke_target_size: int = Field(default=1, gt=0, description="smoke 模式目标样本量")

    # ---- 路径 ----
    project_root: Path = Field(
        default=PROJECT_ROOT / "data" / "projects",
        description="项目源码根目录（下载/解压产物）",
    )
    sdist_dir_name: str = Field(default="_sdists", description="sdist 缓存子目录名")
    output_dir: Path = Field(
        default=PROJECT_ROOT / "outputs" / "dataset",
        description="评测集产物目录（CSV / JSON）",
    )

    # ---- 项目来源 ----
    offline: bool = Field(default=False, description="离线模式：只用本地已解压项目")
    pypi_index: str = Field(
        default="https://pypi.tuna.tsinghua.edu.cn/simple",
        description="PyPI 索引根地址（清华镜像；GitHub 不可达时的替代来源）",
    )
    download_timeout: int = Field(default=180, gt=0, description="单个 sdist 下载超时（秒）")

    # ---- 可行性验证 ----
    pytest_collect_timeout: int = Field(
        default=120, gt=0, description="pytest --collect-only 超时（秒）"
    )
    test_keywords: List[str] = Field(
        default_factory=lambda: ["tests", "test", "testing"],
        description="测试目录名关键词（用于判定是否自带 pytest 测试）",
    )

    # ---- 项目清单 ----
    candidates: List[ProjectCandidate] = Field(
        default_factory=lambda: list(PROJECT_CANDIDATES),
        description="六个主候选项目",
    )
    alternates: List[ProjectCandidate] = Field(
        default_factory=lambda: list(ALTERNATE_CANDIDATES),
        description="同领域备选项目",
    )

    @property
    def sdist_dir(self) -> Path:
        """sdist 缓存目录（project_root/_sdists）"""
        return self.project_root / self.sdist_dir_name

    def scaled_size(self) -> int:
        """按失败余量放大后的候选取样量：round(target × sample_ratio)"""
        return max(self.target_size, int(round(self.target_size * self.sample_ratio)))

    def layer_ratios(self) -> Dict[str, float]:
        """分层比例字典（键为打标器输出的中文等级）"""
        return {
            "简单": self.simple_ratio,
            "中等": self.medium_ratio,
            "复杂": self.complex_ratio,
        }


# ============================================================
# 5. 环境变量读取与单例
# ============================================================
def _env_str(key: str, default: str) -> str:
    """读取字符串环境变量"""
    value = os.environ.get(key)
    return value if value is not None else default


def _env_int(key: str, default: int) -> int:
    """读取整数环境变量"""
    value = os.environ.get(key)
    return int(value) if value is not None and value.strip() else default


def _env_float(key: str, default: float) -> float:
    """读取浮点数环境变量"""
    value = os.environ.get(key)
    return float(value) if value is not None and value.strip() else default


def _env_bool(key: str, default: bool) -> bool:
    """读取布尔环境变量（true/false/1/0/yes/no/on/off）"""
    value = os.environ.get(key)
    if value is None:
        return default
    return value.strip().lower() in ("true", "1", "yes", "on")


def _env_path(key: str, default: Path) -> Path:
    """读取路径环境变量（支持相对/绝对路径）"""
    value = os.environ.get(key)
    return Path(value) if value else default


def load_dataset_config(overrides: Dict[str, object] | None = None) -> DatasetConfig:
    """
    从环境变量构建配置，并允许调用方（命令行）覆盖。

    参数:
        overrides: 需要覆盖的字段（命令行参数优先于环境变量）
    """
    config = DatasetConfig(
        mode=_env_str("DATASET_MODE", "smoke"),
        target_size=_env_int("DATASET_TARGET_SIZE", EVAL_TARGET_METHOD_COUNT),
        seed=_env_int("DATASET_SEED", 42),
        sample_ratio=_env_float("DATASET_SAMPLE_RATIO", 1.15),
        review_ratio=_env_float("DATASET_REVIEW_RATIO", 0.2),
        inventory_min=_env_int("DATASET_INVENTORY_MIN", 200),
        min_effective_lines=_env_int("DATASET_MIN_LOC", 3),
        smoke_target_size=_env_int("DATASET_SMOKE_TARGET", 1),
        project_root=_env_path(
            "DATASET_PROJECT_ROOT", PROJECT_ROOT / "data" / "projects"
        ),
        output_dir=_env_path(
            "DATASET_OUTPUT_DIR", PROJECT_ROOT / "outputs" / "dataset"
        ),
        offline=_env_bool("DATASET_OFFLINE", False),
        pypi_index=_env_str(
            "DATASET_PYPI_INDEX", "https://pypi.tuna.tsinghua.edu.cn/simple"
        ),
        download_timeout=_env_int("DATASET_DOWNLOAD_TIMEOUT", 180),
        pytest_collect_timeout=_env_int("DATASET_PYTEST_TIMEOUT", 120),
    )
    if overrides:
        config = config.model_copy(update=overrides)
    return config


@lru_cache(maxsize=1)
def get_dataset_config() -> DatasetConfig:
    """获取评测集配置单例（首次调用时读取环境变量）"""
    return load_dataset_config()


__all__ = [
    "ProjectCandidate",
    "PROJECT_CANDIDATES",
    "ALTERNATE_CANDIDATES",
    "DatasetConfig",
    "load_dataset_config",
    "get_dataset_config",
]
