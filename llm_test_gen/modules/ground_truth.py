"""
真值标注（步骤 47）
=====================================
为评测集的每个方法生成三类标注草案：

1. `expected_behavior`：一句话描述预期行为，优先取 docstring 首行；
   无 docstring 时按签名与 return 语句生成；
2. `boundary_conditions`：从 if/while 条件提取边界值，并按参数默认值补充
   空值 / 极值场景；
3. `exception_types`：从 raise 语句提取异常类型；无 raise 写 `[]`。

每条标注带 `draft_source`（docstring / ast / heuristic）与 `confidence`
（high / medium / low），便于后续人工复核。

复核采用"作者标注 + 抽样复核"：按 20% 比例、**按复杂度层分层随机**抽取，
输出 `review_sample.csv`（review_status=pending，等待人工填写）。

⚠️ 口径说明：本文档只声明"作者标注 + 抽样复核"，若最终仅有单人标注，
论文不写一致性系数 α；本模块不计算、不虚构任何一致性指标。
"""

from __future__ import annotations

import ast
import csv
import json
import random
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from config.dataset import DatasetConfig
from modules.dataset_builder import LAYER_ORDER, apportion, normalize_level
from modules.project_scanner import MethodEntry
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 0. 口径说明常量（写入 manifest，避免论文误用一致性系数）
# ============================================================
ANNOTATION_METHOD_NOTE: str = (
    "作者标注 + 抽样复核草案（自动生成，需人工复核）；"
    "若仅有单人标注，论文不写一致性系数 α，本流程不计算该指标。"
)


# ============================================================
# 1. 数据模型
# ============================================================
class AnnotationDraft(BaseModel):
    """一条方法级真值标注草案"""

    sample_id: str = Field(description="样本标识（与评测集一致）")
    project: str = Field(default="", description="项目名")
    file: str = Field(default="", description="相对源码路径")
    class_name: Optional[str] = Field(default=None, description="类名")
    method_name: str = Field(default="", description="方法名")
    complexity_level: str = Field(default="简单", description="复杂度等级")
    signature: str = Field(default="", description="方法签名")
    expected_behavior: str = Field(default="", description="预期行为（一句话）")
    boundary_conditions: str = Field(default="", description="边界条件（分号分隔）")
    exception_types: str = Field(default="[]", description="异常类型（JSON 列表字符串）")
    draft_source: str = Field(
        default="heuristic", description="草案来源：docstring / ast / heuristic"
    )
    confidence: str = Field(default="low", description="置信度：high / medium / low")


ANNOTATION_FIELDS: List[str] = [
    "sample_id",
    "project",
    "file",
    "class_name",
    "method_name",
    "complexity_level",
    "signature",
    "expected_behavior",
    "boundary_conditions",
    "exception_types",
    "draft_source",
    "confidence",
]

REVIEW_FIELDS: List[str] = ANNOTATION_FIELDS + [
    "review_status",
    "reviewer",
    "review_note",
]


# ============================================================
# 2. AST 工具（只遍历方法体，跳过嵌套函数/类）
# ============================================================
def _walk_method_body(node: ast.AST):
    """遍历方法体节点，但跳过嵌套函数、lambda 与嵌套类"""
    for child in ast.iter_child_nodes(node):
        if isinstance(
            child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        yield child
        yield from _walk_method_body(child)


def _find_node(
    source_path: Path, method_name: str, class_name: Optional[str], start_line: int
) -> Optional[ast.FunctionDef | ast.AsyncFunctionDef]:
    """
    在源码文件中定位目标方法。

    优先按 (类名, 方法名, 起始行) 精确匹配；失败时退化为同名方法。
    """
    try:
        tree = ast.parse(source_path.read_text(encoding="utf-8", errors="ignore"))
    except (SyntaxError, OSError):
        return None

    fallback: Optional[ast.FunctionDef | ast.AsyncFunctionDef] = None
    targets: List[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Optional[str]]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            targets.append((node, None))
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    targets.append((child, node.name))

    for node, owner in targets:
        if node.name != method_name:
            continue
        if class_name and owner != class_name:
            continue
        node_start = min([node.lineno] + [d.lineno for d in node.decorator_list])
        if node_start == start_line:
            return node
        if fallback is None:
            fallback = node
    return fallback


# ============================================================
# 3. 三类标注草案生成
# ============================================================
def _docstring_first_line(node: ast.AST) -> str:
    """取 docstring 首个非空行"""
    doc = ast.get_docstring(node)
    if not doc:
        return ""
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped.rstrip("。.") + "。"
    return ""


def _return_summary(node: ast.FunctionDef | ast.AsyncFunctionDef, limit: int = 3) -> str:
    """概括 return 语句：\"返回 a + b / None\" 这类短描述"""
    values: List[str] = []
    for child in _walk_method_body(node):
        if isinstance(child, ast.Return):
            text = ast.unparse(child.value) if child.value is not None else "None"
            if text not in values:
                values.append(text)
        if len(values) >= limit:
            break
    if not values:
        return ""
    return "返回 " + " / ".join(values) + "。"


def _expected_behavior(
    node: ast.FunctionDef | ast.AsyncFunctionDef, signature: str
) -> Tuple[str, str]:
    """
    生成预期行为描述与草案来源。

    返回:
        (描述文本, draft_source)
    """
    doc = _docstring_first_line(node)
    if doc:
        return doc, "docstring"

    returns = node.returns
    return_text = ""
    if returns is not None:
        try:
            return_text = f"返回 {ast.unparse(returns)}。"
        except Exception:  # noqa: BLE001
            return_text = ""
    reason = _return_summary(node)
    parts = [f"方法 {signature} 可正常调用"]
    if return_text:
        parts.append(return_text)
    elif reason:
        parts.append(reason)
    else:
        parts.append("执行其声明逻辑。")
    has_branch = any(
        isinstance(child, (ast.If, ast.For, ast.While, ast.Raise))
        for child in _walk_method_body(node)
    )
    return "".join(parts), "ast" if has_branch else "heuristic"


def _condition_hint(condition: ast.AST) -> str:
    """把一个分支条件转成带边界说明的短句"""
    try:
        text = ast.unparse(condition)
    except Exception:  # noqa: BLE001
        text = "<无法解析的条件>"
    hints: List[str] = []
    constants: List[str] = []

    for node in ast.walk(condition):
        if isinstance(node, ast.Compare):
            operator = type(node.ops[0]).__name__ if node.ops else ""
            if operator in ("Gt", "GtE", "Lt", "LtE"):
                hints.append("阈值边界")
            elif operator in ("Eq", "NotEq"):
                hints.append("等值边界")
            for comparator in node.comparators:
                if isinstance(comparator, ast.Constant):
                    constants.append(repr(comparator.value))
        elif isinstance(node, ast.Constant):
            constants.append(repr(node.value))

    detail: List[str] = []
    if constants:
        unique = []
        for value in constants:
            if value not in unique:
                unique.append(value)
        detail.append("取值 " + "/".join(unique[:3]))
    if "None" in constants:
        detail.append("空值 None")
    if "''" in constants or '""' in constants:
        detail.append("空字符串")
    if any(value in ("0", "1", "-1") for value in constants):
        detail.append("零值/单位值极值")
    label = "（" + "，".join(detail) + "）" if detail else ""
    hint = "、".join(dict.fromkeys(hints))
    return f"{text}{label}" + (f"，{hint}" if hint else "")


def _argument_boundaries(node: ast.FunctionDef | ast.AsyncFunctionDef) -> List[str]:
    """从参数默认值补充空值 / 空容器场景"""
    hints: List[str] = []
    defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
    positional = list(node.args.posonlyargs) + list(node.args.args)
    names = [arg.arg for arg in positional[-len(node.args.defaults):]] if node.args.defaults else []
    for name, default in zip(names, node.args.defaults):
        if isinstance(default, ast.Constant):
            if default.value is None:
                hints.append(f"参数 {name}=None（空值）")
            elif default.value in ("", 0, [], {}):
                hints.append(f"参数 {name}={default.value!r}（空值/极值）")
        elif isinstance(default, (ast.List, ast.Dict, ast.Set, ast.Tuple)) and not getattr(
            default, "elts", None
        ) and not getattr(default, "keys", None):
            hints.append(f"参数 {name}=空容器")
    for arg in positional:
        annotation = arg.annotation
        if annotation is None:
            continue
        try:
            annotation_text = ast.unparse(annotation)
        except Exception:  # noqa: BLE001
            continue
        if "Optional" in annotation_text or "None" in annotation_text:
            hints.append(f"参数 {arg.arg} 可为 None（空值）")
    return hints


def _boundary_conditions(node: ast.FunctionDef | ast.AsyncFunctionDef) -> List[str]:
    """汇总分支条件与参数空值场景（去重、限长，避免 CSV 字段过长）"""
    items: List[str] = []
    for child in _walk_method_body(node):
        if isinstance(child, (ast.If, ast.While)):
            hint = _condition_hint(child.test)
            if hint and hint not in items:
                items.append(hint)
    for hint in _argument_boundaries(node):
        if hint not in items:
            items.append(hint)
    return items[:6]


def _exception_types(node: ast.FunctionDef | ast.AsyncFunctionDef) -> List[str]:
    """从 raise 语句提取异常类型（去重，保持出现顺序）"""
    types: List[str] = []
    for child in _walk_method_body(node):
        if not isinstance(child, ast.Raise) or child.exc is None:
            continue
        exc = child.exc
        if isinstance(exc, ast.Call):
            exc = exc.func
        try:
            name = ast.unparse(exc)
        except Exception:  # noqa: BLE001
            continue
        if name and name not in types:
            types.append(name)
    return types


def _confidence(node: ast.AST, draft_source: str) -> str:
    """按草案来源与结构信息量给出置信度"""
    if draft_source == "docstring":
        return "high"
    has_branch = any(
        isinstance(child, (ast.If, ast.While, ast.Raise, ast.Tuple, ast.Compare))
        for child in _walk_method_body(node)
    )
    if has_branch and node.returns is not None:
        return "medium"
    if has_branch:
        return "medium"
    return "low"


# ============================================================
# 4. 批量标注
# ============================================================
def annotate_entry(entry: MethodEntry, source_root: Path) -> AnnotationDraft:
    """
    对单条候选方法生成标注草案。

    参数:
        entry: 候选方法（步骤 45）
        source_root: 该项目源码根目录（用于重新定位 AST）
    """
    source_path = source_root / entry.file
    node = _find_node(source_path, entry.method_name, entry.class_name, entry.start_line)
    if node is None:
        return AnnotationDraft(
            sample_id=f"{entry.project}::{entry.file}::{entry.qualified_name}",
            project=entry.project,
            file=entry.file,
            class_name=entry.class_name,
            method_name=entry.method_name,
            complexity_level=normalize_level(entry.complexity_level),
            signature=entry.signature,
            expected_behavior="（源码未能重新解析，待人工标注）",
            boundary_conditions="",
            exception_types="[]",
            draft_source="heuristic",
            confidence="low",
        )

    behavior, draft_source = _expected_behavior(node, entry.signature)
    boundaries = _boundary_conditions(node)
    exceptions = _exception_types(node)
    return AnnotationDraft(
        sample_id=f"{entry.project}::{entry.file}::{entry.qualified_name}",
        project=entry.project,
        file=entry.file,
        class_name=entry.class_name,
        method_name=entry.method_name,
        complexity_level=normalize_level(entry.complexity_level),
        signature=entry.signature,
        expected_behavior=behavior,
        boundary_conditions="；".join(boundaries),
        exception_types=json.dumps(exceptions, ensure_ascii=False),
        draft_source=draft_source,
        confidence=_confidence(node, draft_source),
    )


def build_annotations(
    entries: Sequence[MethodEntry],
    project_roots: Dict[str, Path],
) -> List[AnnotationDraft]:
    """
    批量生成标注草案。

    参数:
        entries: 评测集样本对应的候选方法
        project_roots: 项目名 → 源码根目录
    """
    drafts: List[AnnotationDraft] = []
    for entry in entries:
        root = project_roots.get(entry.project)
        if root is None:
            logger.warning("缺少项目源码目录，跳过标注: %s", entry.project)
            continue
        drafts.append(annotate_entry(entry, Path(root)))
    logger.info("标注草案生成完成：%d 条", len(drafts))
    return drafts


# ============================================================
# 5. 分层抽样复核（20%）
# ============================================================
def select_review_sample(
    drafts: Sequence[AnnotationDraft],
    ratio: float,
    seed: int,
    config: Optional[DatasetConfig] = None,
) -> List[AnnotationDraft]:
    """
    按复杂度层分层随机抽取复核样本。

    复核总量 = round(草案总数 × ratio)（至少 1 条），再按各层样本量比例
    分配（最大余数法）；当复核总量允许时，保证每个非空层至少 1 条。
    固定随机种子保证可复现；比例由 config.review_ratio 控制（默认 20%）。
    """
    if ratio <= 0 or not drafts:
        return []
    total = min(len(drafts), max(1, int(round(len(drafts) * ratio))))

    pools: Dict[str, List[AnnotationDraft]] = {
        layer: [
            draft
            for draft in drafts
            if normalize_level(draft.complexity_level) == layer
        ]
        for layer in LAYER_ORDER
    }
    active_layers = [layer for layer in LAYER_ORDER if pools[layer]]
    counts = dict(
        zip(
            LAYER_ORDER,
            apportion(total, [len(pools[layer]) for layer in LAYER_ORDER]),
        )
    )

    # 复核总量足以覆盖每个非空层时，从余数最大的层调剂，保证每层至少 1 条
    if total >= len(active_layers):
        for layer in active_layers:
            if counts[layer] >= 1:
                continue
            donor = max(
                active_layers,
                key=lambda name: (counts[name], len(pools[name]),
                                  -LAYER_ORDER.index(name)),
            )
            if counts[donor] > 1:
                counts[donor] -= 1
                counts[layer] = 1

    selected: List[AnnotationDraft] = []
    for layer_index, layer in enumerate(LAYER_ORDER):
        pool = pools[layer]
        if not pool or counts[layer] <= 0:
            continue
        random.Random(seed + layer_index * 131).shuffle(pool)
        selected.extend(pool[: counts[layer]])
    logger.info("复核样本抽取完成：%d / %d（比例 %.0f%%）", len(selected), len(drafts), ratio * 100)
    return selected


# ============================================================
# 6. 落盘
# ============================================================
def _write_csv(rows: List[Dict[str, object]], fields: List[str], path: str | Path) -> Path:
    """通用 CSV 写入（UTF-8）"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
    return target


def write_annotation_csv(
    drafts: Sequence[AnnotationDraft], output_path: str | Path
) -> Path:
    """写出标注草案 CSV"""
    rows = [draft.model_dump() for draft in drafts]
    return _write_csv(rows, ANNOTATION_FIELDS, output_path)


def write_review_csv(
    drafts: Sequence[AnnotationDraft], output_path: str | Path
) -> Path:
    """写出复核样本 CSV（review_status 初始为 pending，供人工填写）"""
    rows = []
    for draft in drafts:
        payload = draft.model_dump()
        payload.update({"review_status": "pending", "reviewer": "", "review_note": ""})
        rows.append(payload)
    return _write_csv(rows, REVIEW_FIELDS, output_path)


def read_annotation_csv(path: str | Path) -> List[AnnotationDraft]:
    """读取标注草案 CSV"""
    source = Path(path)
    if not source.exists():
        return []
    with source.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    drafts: List[AnnotationDraft] = []
    for row in rows:
        drafts.append(
            AnnotationDraft(
                sample_id=row.get("sample_id", ""),
                project=row.get("project", ""),
                file=row.get("file", ""),
                class_name=row.get("class_name") or None,
                method_name=row.get("method_name", ""),
                complexity_level=row.get("complexity_level", "简单"),
                signature=row.get("signature", ""),
                expected_behavior=row.get("expected_behavior", ""),
                boundary_conditions=row.get("boundary_conditions", ""),
                exception_types=row.get("exception_types", "[]"),
                draft_source=row.get("draft_source", "heuristic"),
                confidence=row.get("confidence", "low"),
            )
        )
    return drafts


__all__ = [
    "ANNOTATION_METHOD_NOTE",
    "AnnotationDraft",
    "ANNOTATION_FIELDS",
    "REVIEW_FIELDS",
    "annotate_entry",
    "build_annotations",
    "select_review_sample",
    "write_annotation_csv",
    "write_review_csv",
    "read_annotation_csv",
]
