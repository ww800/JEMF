"""
分层抽样（步骤 46）
=====================================
在步骤 45 的候选方法池上构造方法级评测集：

1. 分层比例固定：简单 30% / 中等 50% / 复杂 20%（论文 3.2 节）；
2. 项目等额配额：`per_project = ceil(target_size / n_projects)`，
   配额之和精确等于 target_size（120 → 每项目 20）；
3. 抽样在**全体候选池内按层**执行，并按项目配额做二次约束：
   某项目在目标层不足时，从该项目其他层补齐；仍不足则记录 shortage，不静默丢样本；
4. 固定随机种子（默认 42），可复现；
5. 预留 10%～20% 失败余量：按 `round(target × 1.15)` 取候选，
   多出部分以 `is_backup=True` 标记，主选/备用均保留在 CSV 中。

输出 `outputs/dataset/eval_set_{target_size}.csv`，字段严格对齐 `SampleRecord`，
并额外携带 `source_version`、`source_sha256`、`is_backup` 三列。
"""

from __future__ import annotations

import csv
import random
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

from config.dataset import DatasetConfig, get_dataset_config
from models.record import SampleRecord
from modules.project_scanner import MethodEntry
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 数据模型
# ============================================================
class SampleRow(BaseModel):
    """评测集 CSV 的一行：SampleRecord + 来源版本 + 主选/备用标记"""

    sample_id: str
    project: str
    commit: str
    file: str
    class_name: Optional[str] = None
    method_name: str
    loc: int = 0
    cyclomatic_complexity: int = 1
    complexity_level: str = "简单"
    function_type: str = "其他"
    source_version: str = ""
    source_sha256: str = ""
    is_backup: bool = False

    def to_sample_record(self) -> SampleRecord:
        """转换为既有 SampleRecord（保证与阶段三 Pipeline 完全兼容）"""
        return SampleRecord(
            sample_id=self.sample_id,
            project=self.project,
            commit=self.commit,
            file=self.file,
            class_name=self.class_name,
            method_name=self.method_name,
            loc=self.loc,
            cyclomatic_complexity=self.cyclomatic_complexity,
            complexity_level=self.complexity_level,
            function_type=self.function_type,
        )


class DatasetResult(BaseModel):
    """抽样结果汇总（供 manifest 与验收脚本使用）"""

    target_size: int = 0
    scaled_size: int = 0
    primary_count: int = 0
    backup_count: int = 0
    layer_distribution: Dict[str, int] = Field(default_factory=dict)
    project_distribution: Dict[str, int] = Field(default_factory=dict)
    project_quotas: Dict[str, int] = Field(default_factory=dict)
    shortage: List[Dict[str, object]] = Field(default_factory=list)

    @property
    def rows_written(self) -> int:
        """实际写入 CSV 的行数（主选 + 备用）"""
        return self.primary_count + self.backup_count


EVAL_FIELDS: List[str] = [
    "sample_id",
    "project",
    "commit",
    "file",
    "class_name",
    "method_name",
    "loc",
    "cyclomatic_complexity",
    "complexity_level",
    "function_type",
    "source_version",
    "source_sha256",
    "is_backup",
]

LAYER_ORDER: List[str] = ["简单", "中等", "复杂"]


# ============================================================
# 2. 配额与分层工具（纯函数，便于单测）
# ============================================================
def normalize_level(level: str) -> str:
    """把复杂度等级统一为打标器口径（简单/中等/复杂）"""
    text = str(level or "").strip().lower()
    if text in ("简单", "low", "simple"):
        return "简单"
    if text in ("中等", "medium", "mid"):
        return "中等"
    if text in ("复杂", "high", "complex"):
        return "复杂"
    return "中等"


def compute_quotas(n_projects: int, target_size: int) -> List[int]:
    """
    计算每个项目的等额配额：per_project = ceil(target / n_projects)。

    配额之和精确等于 target_size：若 ceil 后总和超出，从尾部项目逐个减 1
    （项目数少于目标量时不会出现负配额）。120 / 6 → 每项目 20。
    """
    if n_projects <= 0:
        return []
    if target_size <= 0:
        return [0] * n_projects
    per_project = -(-target_size // n_projects)  # ceil 除法
    quotas = [per_project] * n_projects
    overflow = sum(quotas) - target_size
    index = n_projects - 1
    while overflow > 0 and index >= 0:
        if quotas[index] > 0:
            quotas[index] -= 1
            overflow -= 1
        index -= 1
        if index < 0 and overflow > 0:
            break
    underflow = target_size - sum(quotas)
    index = 0
    while underflow > 0 and index < n_projects:
        quotas[index] += 1
        underflow -= 1
        index += 1
    return quotas


def compute_layer_targets(total: int, ratios: Dict[str, float]) -> Dict[str, int]:
    """
    按分层比例把总数分配到各层（最大余数法，余数优先给"中等"层）。

    参数:
        total: 待分配总数
        ratios: 分层比例（简单/中等/复杂）
    """
    if total <= 0:
        return {layer: 0 for layer in LAYER_ORDER}
    weights = {layer: max(0.0, float(ratios.get(layer, 0.0))) for layer in LAYER_ORDER}
    weight_sum = sum(weights.values()) or 1.0
    exact = {layer: total * weights[layer] / weight_sum for layer in LAYER_ORDER}
    targets = {layer: int(exact[layer]) for layer in LAYER_ORDER}
    remainder = total - sum(targets.values())
    # 余数从大到小分配；同余数时优先中等层（更贴近 50% 的论文口径）
    priority = sorted(
        LAYER_ORDER,
        key=lambda layer: (
            -(exact[layer] - targets[layer]),
            0 if layer == "中等" else 1,
            LAYER_ORDER.index(layer),
        ),
    )
    for layer in priority[:remainder]:
        targets[layer] += 1
    return targets


def apportion(total: int, quotas: Sequence[int]) -> List[int]:
    """
    把某一层的总量按项目配额比例分配到各项目（最大余数法）。

    保证各项目分得之和精确等于 total，用于"全局按层抽样 + 项目配额约束"。
    """
    n = len(quotas)
    if n == 0 or total <= 0:
        return [0] * n
    quota_sum = sum(quotas) or 1
    exact = [total * quota / quota_sum for quota in quotas]
    result = [int(value) for value in exact]
    remainder = total - sum(result)
    order = sorted(range(n), key=lambda index: (-(exact[index] - result[index]), index))
    for index in order[:remainder]:
        result[index] += 1
    return result


def _shuffled(entries: List[MethodEntry], seed: int) -> List[MethodEntry]:
    """按固定种子打乱候选顺序（不影响输入列表）"""
    copied = list(entries)
    random.Random(seed).shuffle(copied)
    return copied


def _make_sample_id(entry: MethodEntry) -> str:
    """构造稳定唯一的样本标识：project::file::qualified_name"""
    return f"{entry.project}::{entry.file}::{entry.qualified_name}"


def _to_row(entry: MethodEntry, is_backup: bool) -> SampleRow:
    """候选方法 → 评测集行（commit = version + sha256 短标识）"""
    commit = f"{entry.source_version}+{entry.source_sha256[:8]}"
    row = SampleRow(
        sample_id=_make_sample_id(entry),
        project=entry.project,
        commit=commit,
        file=entry.file,
        class_name=entry.class_name,
        method_name=entry.method_name,
        loc=entry.loc,
        cyclomatic_complexity=entry.cyclomatic_complexity,
        complexity_level=normalize_level(entry.complexity_level),
        function_type=entry.function_type,
        source_version=entry.source_version,
        source_sha256=entry.source_sha256,
        is_backup=is_backup,
    )
    # 用既有 SampleRecord 做一次字段校验，尽早暴露不合法数据
    row.to_sample_record()
    return row


# ============================================================
# 3. 主抽样流程
# ============================================================
def _layered_selection(
    entries: List[MethodEntry],
    project_quotas: Dict[str, int],
    layer_ratios: Dict[str, float],
    seed: int,
) -> tuple[List[MethodEntry], Dict[str, int], List[Dict[str, object]]]:
    """实际的分层+配额抽样实现（见 select_rows 的调用说明）"""
    projects = sorted(project_quotas.keys())
    total_quota = sum(project_quotas.values())
    layer_targets = compute_layer_targets(total_quota, layer_ratios)

    # 每层总量按项目配额比例分配到项目，得到 (项目, 层) 上限
    caps: Dict[str, Dict[str, int]] = {project: {} for project in projects}
    for layer in LAYER_ORDER:
        shares = apportion(layer_targets[layer], [project_quotas[p] for p in projects])
        for project, share in zip(projects, shares):
            caps[project][layer] = share

    selected: List[MethodEntry] = []
    selected_ids: set[str] = set()
    selected_by_project: Dict[str, int] = {project: 0 for project in projects}
    selected_by_project_layer: Dict[str, Dict[str, int]] = {
        project: {layer: 0 for layer in LAYER_ORDER} for project in projects
    }

    # ---- 阶段 A：逐层在全体候选池内抽样 ----
    for layer_index, layer in enumerate(LAYER_ORDER):
        pool = [entry for entry in entries if normalize_level(entry.complexity_level) == layer]
        for entry in _shuffled(pool, seed + layer_index * 97):
            if selected_by_project[entry.project] >= project_quotas[entry.project]:
                continue
            if selected_by_project_layer[entry.project][layer] >= caps[entry.project][layer]:
                continue
            sample_id = _make_sample_id(entry)
            if sample_id in selected_ids:
                continue
            selected.append(entry)
            selected_ids.add(sample_id)
            selected_by_project[entry.project] += 1
            selected_by_project_layer[entry.project][layer] += 1

    # ---- 阶段 B：项目内不足时用该项目其他层补齐 ----
    remaining_budget = total_quota - len(selected)
    by_project: Dict[str, List[MethodEntry]] = {project: [] for project in projects}
    for entry in entries:
        if entry.project in by_project:
            by_project[entry.project].append(entry)

    for project in projects:
        gap = project_quotas[project] - selected_by_project[project]
        if gap <= 0 or remaining_budget <= 0:
            continue
        pool = [
            entry
            for entry in _shuffled(by_project[project], seed + 211)
            if _make_sample_id(entry) not in selected_ids
        ]
        for entry in pool:
            if gap <= 0 or remaining_budget <= 0:
                break
            selected.append(entry)
            selected_ids.add(_make_sample_id(entry))
            selected_by_project[project] += 1
            gap -= 1
            remaining_budget -= 1

    shortage: List[Dict[str, object]] = []
    for project in projects:
        actual = selected_by_project[project]
        quota = project_quotas[project]
        if actual < quota:
            shortage.append(
                {
                    "project": project,
                    "quota": quota,
                    "actual": actual,
                    "missing": quota - actual,
                    "reason": "项目内候选方法不足，已尝试跨层补齐",
                }
            )
    return selected, selected_by_project, shortage


def select_rows(
    entries: List[MethodEntry],
    target_size: int,
    seed: int,
    config: Optional[DatasetConfig] = None,
) -> tuple[List[SampleRow], DatasetResult]:
    """
    构造评测集主选 + 备用样本。

    参数:
        entries: 候选方法池（步骤 45 输出）
        target_size: 主选目标量（CSV 目标列口径）
        seed: 固定随机种子
        config: 评测集配置（比例 / 余量）

    返回:
        (CSV 行, 抽样汇总)
    """
    cfg = config or get_dataset_config()
    if target_size <= 0:
        raise ValueError("target_size 必须为正整数")
    if not entries:
        result = DatasetResult(target_size=target_size, scaled_size=cfg.scaled_size())
        result.shortage.append({"project": "*", "reason": "候选方法池为空"})
        return [], result

    projects = sorted({entry.project for entry in entries})
    ratios = cfg.layer_ratios()

    # ---- 主选：target_size ----
    primary_quotas = dict(zip(projects, compute_quotas(len(projects), target_size)))
    primary_entries, primary_actual, primary_shortage = _layered_selection(
        entries, primary_quotas, ratios, seed
    )

    # ---- 备用：round(target × ratio) − target ----
    scaled_size = max(target_size, int(round(target_size * cfg.sample_ratio)))
    backup_total = scaled_size - target_size
    used_ids = {_make_sample_id(entry) for entry in primary_entries}
    remaining_entries = [entry for entry in entries if _make_sample_id(entry) not in used_ids]

    backup_entries: List[MethodEntry] = []
    backup_shortage: List[Dict[str, object]] = []
    if backup_total > 0 and remaining_entries:
        backup_quotas = dict(zip(projects, compute_quotas(len(projects), backup_total)))
        backup_entries, _, backup_shortage = _layered_selection(
            remaining_entries, backup_quotas, ratios, seed + 500
        )

    rows = [_to_row(entry, False) for entry in primary_entries]
    rows.extend(_to_row(entry, True) for entry in backup_entries)

    layer_distribution: Dict[str, int] = {layer: 0 for layer in LAYER_ORDER}
    project_distribution: Dict[str, int] = {project: 0 for project in projects}
    for row in rows:
        layer_distribution[normalize_level(row.complexity_level)] += 1
        project_distribution[row.project] = project_distribution.get(row.project, 0) + 1

    result = DatasetResult(
        target_size=target_size,
        scaled_size=scaled_size,
        primary_count=len(primary_entries),
        backup_count=len(backup_entries),
        layer_distribution=layer_distribution,
        project_distribution=project_distribution,
        project_quotas=primary_quotas,
        shortage=primary_shortage + backup_shortage,
    )
    logger.info(
        "抽样完成：主选 %d / 备用 %d（目标 %d）",
        result.primary_count, result.backup_count, target_size,
    )
    return rows, result


# ============================================================
# 4. 落盘与读取
# ============================================================
def write_eval_csv(rows: List[SampleRow], output_path: str | Path) -> Path:
    """写出评测集 CSV（字段严格对齐 SampleRecord + 三个附加列）"""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=EVAL_FIELDS)
        writer.writeheader()
        for row in rows:
            payload = row.model_dump()
            payload["is_backup"] = "true" if row.is_backup else "false"
            writer.writerow({field: payload.get(field) for field in EVAL_FIELDS})
    logger.info("评测集已写入: %s（%d 行）", target, len(rows))
    return target


def read_eval_csv(path: str | Path) -> List[SampleRow]:
    """读取评测集 CSV（用于产物校验与下游实验）"""
    source = Path(path)
    if not source.exists():
        return []
    with source.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows: List[SampleRow] = []
        for item in reader:
            rows.append(
                SampleRow(
                    sample_id=item["sample_id"],
                    project=item["project"],
                    commit=item["commit"],
                    file=item["file"],
                    class_name=item.get("class_name") or None,
                    method_name=item["method_name"],
                    loc=int(float(item.get("loc") or 0)),
                    cyclomatic_complexity=int(float(item.get("cyclomatic_complexity") or 1)),
                    complexity_level=item.get("complexity_level") or "简单",
                    function_type=item.get("function_type") or "其他",
                    source_version=item.get("source_version") or "",
                    source_sha256=item.get("source_sha256") or "",
                    is_backup=str(item.get("is_backup", "")).strip().lower()
                    in ("true", "1", "yes"),
                )
            )
    return rows


__all__ = [
    "SampleRow",
    "DatasetResult",
    "EVAL_FIELDS",
    "LAYER_ORDER",
    "normalize_level",
    "compute_quotas",
    "compute_layer_targets",
    "apportion",
    "select_rows",
    "write_eval_csv",
    "read_eval_csv",
]
