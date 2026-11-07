"""
批量方法提取（步骤 45）
=====================================
递归扫描项目库源码目录，提取**公开函数/方法**作为候选方法池：

1. 顶层 `def`（非 `_` 开头）与类中的公开方法（非 `_` 开头）；
2. 跳过 tests/、`__pycache__`、setup.py、conftest.py 等非库代码；
3. 用现有 `CodeParser` / `ComplexityCalculator` 打标：
   loc、cc、complexity_level（简单/中等/复杂）、function_type（与打标器一致）；
4. 过滤装饰器产物（property / cached_property / setter / deleter / overload）
   与单行包装函数（有效代码行数 < config.min_effective_lines）。

输出 `outputs/dataset/inventory.csv`，作为步骤 46 分层抽样的候选池。
"""

from __future__ import annotations

import ast
import csv
import textwrap
from pathlib import Path
from typing import Iterable, List, Optional

from pydantic import BaseModel, Field

from config.dataset import DatasetConfig, get_dataset_config
from modules.complexity_calculator import ComplexityCalculator
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 数据模型
# ============================================================
class MethodEntry(BaseModel):
    """候选方法池中的一条方法级记录"""

    project: str = Field(description="项目名")
    domain: str = Field(default="", description="功能领域")
    file: str = Field(description="相对项目根的源码路径（POSIX 分隔符）")
    class_name: Optional[str] = Field(default=None, description="类名（模块级函数为 None）")
    method_name: str = Field(description="方法名")
    qualified_name: str = Field(description="限定名：Class.method 或 method")
    signature: str = Field(default="", description="函数签名（含参数与返回注解）")
    loc: int = Field(default=0, description="方法有效代码行数")
    cyclomatic_complexity: int = Field(default=1, description="圈复杂度")
    complexity_level: str = Field(default="简单", description="复杂度等级：简单/中等/复杂")
    function_type: str = Field(default="其他", description="功能类型（打标器口径）")
    start_line: int = Field(default=1, description="方法起始行号（含装饰器）")
    source_version: str = Field(default="", description="来源版本号")
    source_sha256: str = Field(default="", description="来源 sdist 的 sha256")


INVENTORY_FIELDS: List[str] = [
    "project",
    "domain",
    "file",
    "class_name",
    "method_name",
    "qualified_name",
    "signature",
    "loc",
    "cyclomatic_complexity",
    "complexity_level",
    "function_type",
    "start_line",
    "source_version",
    "source_sha256",
]


# ============================================================
# 2. 扫描规则
# ============================================================
_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".github",
        ".tox",
        ".venv",
        "venv",
        "build",
        "dist",
        "docs",
        "doc",
        "examples",
        "example",
        "_build",
        ".mypy_cache",
        ".pytest_cache",
    }
)
_SKIP_FILES = frozenset({"setup.py", "setup.cfg", "conftest.py", "noxfile.py", "conf.py"})
_SKIP_DECORATORS = frozenset(
    {"property", "cached_property", "setter", "deleter", "getter", "overload"}
)


def _decorator_name(node: ast.AST) -> str:
    """提取装饰器名称（Name / Attribute / Call 三种形式）"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _decorator_name(node.func)
    return ""


def _is_non_callable_member(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """判断是否为 property / setter / overload 等非普通可调用成员"""
    for decorator in node.decorator_list:
        name = _decorator_name(decorator)
        if name in _SKIP_DECORATORS or name in {"setter", "deleter", "getter"}:
            return True
    return False


def _iter_source_files(root: Path, config: DatasetConfig) -> Iterable[Path]:
    """遍历参与方法提取的源码文件（跳过 tests / 打包脚本 / 示例）"""
    test_dirs = {name.lower() for name in config.test_keywords}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        parts = {part.lower() for part in relative.parts}
        if parts & _SKIP_DIRS or parts & test_dirs:
            continue
        if path.name in _SKIP_FILES or path.name.startswith("test_"):
            continue
        yield path


def _build_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """由 AST 生成可读签名：name(args) -> 返回注解"""
    try:
        args_text = ast.unparse(node.args)
    except Exception:  # noqa: BLE001 - 个别复杂默认值反解析失败时降级
        args_text = ""
    signature = f"{node.name}({args_text})"
    returns = node.returns
    if returns is not None:
        try:
            signature += f" -> {ast.unparse(returns)}"
        except Exception:  # noqa: BLE001
            pass
    return signature


def _effective_loc(lines: List[str], start: int, end: int) -> int:
    """统计方法区间内的有效代码行数（剔除空行与纯注释行）"""
    loc = 0
    for line in lines[start - 1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        loc += 1
    return loc


def _extract_method_source(lines: List[str], start: int, end: int) -> str:
    """截取方法源码并去除公共缩进，供 ComplexityCalculator 解析"""
    snippet = "\n".join(lines[start - 1:end])
    return textwrap.dedent(snippet)


# ============================================================
# 3. 单文件扫描
# ============================================================
def scan_file(
    path: Path,
    root: Path,
    project: str,
    domain: str = "",
    version: str = "",
    sha256: str = "",
    config: Optional[DatasetConfig] = None,
) -> List[MethodEntry]:
    """
    扫描单个 .py 文件中的公开函数与方法。

    参数:
        path: 源码文件绝对路径
        root: 项目源码根目录（用于生成相对路径）
        project / domain / version / sha256: 项目元数据
        config: 评测集配置（方法门槛）
    """
    cfg = config or get_dataset_config()
    try:
        source = path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(source)
    except (SyntaxError, OSError, ValueError) as exc:
        logger.warning("跳过无法解析的源码文件 %s: %s", path, exc)
        return []

    lines = source.splitlines()
    relative = path.relative_to(root).as_posix()
    entries: List[MethodEntry] = []

    targets: List[tuple[ast.FunctionDef | ast.AsyncFunctionDef, Optional[str]]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            targets.append((node, None))
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    targets.append((child, node.name))

    for node, class_name in targets:
        if node.name.startswith("_"):
            continue
        if _is_non_callable_member(node):
            continue

        start = min(
            [node.lineno] + [decorator.lineno for decorator in node.decorator_list]
        )
        end = node.end_lineno or node.lineno
        loc = _effective_loc(lines, start, end)
        if loc < cfg.min_effective_lines:
            continue

        signature = _build_signature(node)
        snippet = _extract_method_source(lines, start, end)
        try:
            complexity = ComplexityCalculator(snippet).calculate()
            cc = complexity.cyclomatic_complexity
            level = complexity.complexity_level
            function_type = complexity.function_type
        except ValueError:
            cc, level, function_type = 1, "简单", "其他"

        qualified = f"{class_name}.{node.name}" if class_name else node.name
        entries.append(
            MethodEntry(
                project=project,
                domain=domain,
                file=relative,
                class_name=class_name,
                method_name=node.name,
                qualified_name=qualified,
                signature=signature,
                loc=loc,
                cyclomatic_complexity=cc,
                complexity_level=level,
                function_type=function_type,
                start_line=start,
                source_version=version,
                source_sha256=sha256,
            )
        )
    return entries


def scan_project(
    root: str | Path,
    project: str,
    domain: str = "",
    version: str = "",
    sha256: str = "",
    config: Optional[DatasetConfig] = None,
) -> List[MethodEntry]:
    """
    扫描一个项目的全部源码文件，返回候选方法池。

    参数:
        root: 项目源码根目录
        project: 项目名
        domain / version / sha256: 元数据（写入 inventory）
    """
    cfg = config or get_dataset_config()
    root_path = Path(root)
    entries: List[MethodEntry] = []
    for path in _iter_source_files(root_path, cfg):
        entries.extend(
            scan_file(
                path,
                root_path,
                project=project,
                domain=domain,
                version=version,
                sha256=sha256,
                config=cfg,
            )
        )
    logger.info("项目 %s 扫描完成：%d 个公开方法", project, len(entries))
    return entries


# ============================================================
# 4. 落盘
# ============================================================
def write_inventory_csv(entries: List[MethodEntry], output_path: str | Path) -> Path:
    """将候选方法池写入 CSV（UTF-8，字段顺序固定）"""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=INVENTORY_FIELDS)
        writer.writeheader()
        for entry in entries:
            writer.writerow({field: getattr(entry, field) for field in INVENTORY_FIELDS})
    logger.info("候选方法池已写入: %s（%d 条）", target, len(entries))
    return target


def read_inventory_csv(path: str | Path) -> List[MethodEntry]:
    """读取候选方法池 CSV（供抽样与前序产物校验使用）"""
    source = Path(path)
    if not source.exists():
        return []
    with source.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    entries: List[MethodEntry] = []
    for row in rows:
        payload = {field: row.get(field, "") for field in INVENTORY_FIELDS}
        for field in ("loc", "cyclomatic_complexity", "start_line"):
            value = payload.get(field) or 0
            payload[field] = int(float(value))
        if not payload.get("class_name"):
            payload["class_name"] = None
        entries.append(MethodEntry(**payload))
    return entries


__all__ = [
    "MethodEntry",
    "INVENTORY_FIELDS",
    "scan_file",
    "scan_project",
    "write_inventory_csv",
    "read_inventory_csv",
]
