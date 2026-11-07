"""
项目初选与可行性验证（步骤 43 / 44）
=====================================
GitHub 在当前网络下不可达，因此项目来源改为 **PyPI sdist 源码包**
（`https://pypi.tuna.tsinghua.edu.cn/simple/<pkg>/`），以"固定版本 + sha256"
替代 commit，保证可复现性。本模块提供四个能力：

1. 候选与最终项目注册表（数据来自 config/dataset.py，业务代码零硬编码）
2. download_sdist(pkg, dest)  → 下载并校验 sha256，返回 ProjectArtifact
3. extract_sdist(artifact, root) → 安全解压并定位源码包根目录
4. verify_project(root) → 统计源码行数、tests 目录、许可证文件，
   并用 `pytest --collect-only -q` 做可行性探测（不真跑用例）

⚠️ 说明：`--collect-only` 只做收集，不执行测试函数；依赖缺失时记录
deps_missing，不抛异常，避免单个项目阻断整批构建。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urljoin
from typing import Iterable, List, Optional

from pydantic import BaseModel, Field

from config.dataset import DatasetConfig, ProjectCandidate, get_dataset_config
from utils.helpers import write_json
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 数据模型
# ============================================================
class ProjectArtifact(BaseModel):
    """下载完成后的 sdist 产物元数据"""

    package: str = Field(description="PyPI 包名")
    version: str = Field(description="固定版本号")
    sdist_filename: str = Field(description="sdist 文件名")
    sdist_path: Path = Field(description="本地 sdist 文件路径")
    sha256: str = Field(description="sdist 的 sha256 校验和")
    license: str = Field(description="许可证标识")
    source: str = Field(default="pypi_sdist", description="来源标记（GitHub 不可达时的替代）")
    download_url: str = Field(default="", description="实际下载地址")

    @property
    def short_sha(self) -> str:
        """sha256 前 8 位，用于 CSV 中的 commit 标识"""
        return self.sha256[:8]

    @property
    def commit_id(self) -> str:
        """可复现标识：version + 短 sha（替代 commit hash）"""
        return f"{self.version}+{self.short_sha}"


class ProjectCheck(BaseModel):
    """单个项目的可行性验证结果（步骤 44）"""

    package: str = Field(description="项目包名")
    domain: str = Field(default="", description="功能领域")
    version: str = Field(default="", description="固定版本号")
    sha256: str = Field(default="", description="sdist 校验和")
    license: str = Field(default="", description="许可证")
    source: str = Field(default="pypi_sdist", description="来源")
    sdist_filename: str = Field(default="", description="sdist 文件名")
    extract_dir: str = Field(default="", description="解压后的源码根目录")
    status: str = Field(default="ok", description="ok / missing / failed")
    loc: int = Field(default=0, description="源码有效行数（剔除测试与非库代码）")
    py_files: int = Field(default=0, description="参与统计的 .py 文件数")
    has_tests: bool = Field(default=False, description="是否自带 tests 目录或 test_*.py")
    test_status: str = Field(
        default="not_tested",
        description="pytest 收集状态：collected / no_tests / collection_error / deps_missing / timeout",
    )
    collected_tests: int = Field(default=0, description="pytest --collect-only 收集到的用例数")
    deps_missing: bool = Field(default=False, description="是否因第三方依赖缺失导致收集失败")
    license_file: str = Field(default="", description="许可证文件名")
    notes: str = Field(default="", description="补充说明（失败原因等）")

    def to_record(self) -> dict:
        """转为 projects.json 中一条记录（字段顺序固定，便于人工核对）"""
        return {
            "project": self.package,
            "domain": self.domain,
            "version": self.version,
            "sha256": self.sha256,
            "license": self.license,
            "source": self.source,
            "sdist_filename": self.sdist_filename,
            "extract_dir": self.extract_dir,
            "status": self.status,
            "loc": self.loc,
            "py_files": self.py_files,
            "has_tests": self.has_tests,
            "test_status": self.test_status,
            "collected_tests": self.collected_tests,
            "deps_missing": self.deps_missing,
            "license_file": self.license_file,
            "notes": self.notes,
        }


# ============================================================
# 2. 目录与候选工具
# ============================================================
def _all_candidates(config: DatasetConfig) -> List[ProjectCandidate]:
    """主候选 + 备选项目的合并视图"""
    return list(config.candidates) + list(config.alternates)


def get_candidate(package: str, config: Optional[DatasetConfig] = None) -> ProjectCandidate:
    """
    按包名查找候选项目元数据。

    异常:
        KeyError: 包名既不在主候选也不在备选清单中
    """
    cfg = config or get_dataset_config()
    for candidate in _all_candidates(cfg):
        if candidate.package == package:
            return candidate
    raise KeyError(f"未知候选项目: {package}")


def resolve_existing_project(
    package: str, config: Optional[DatasetConfig] = None
) -> Optional[Path]:
    """
    在 project_root 下查找已解压的项目源码根目录（供 --offline 使用）。

    判定口径：目录名以包名（连字符转下划线）开头，且包含 pyproject.toml、
    setup.py 或同名的包目录。
    """
    cfg = config or get_dataset_config()
    if not cfg.project_root.exists():
        return None
    normalized = package.replace("-", "_").lower()
    for child in sorted(cfg.project_root.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        name = child.name.lower()
        if not (name.startswith(package.lower()) or name.startswith(normalized)):
            continue
        if _looks_like_project_root(child):
            return child
    return None


def _looks_like_project_root(path: Path) -> bool:
    """判断目录是否为 Python 项目根（含打包文件或同名源码包）"""
    markers = ("pyproject.toml", "setup.py", "setup.cfg")
    if any((path / marker).exists() for marker in markers):
        return True
    return any(child.is_dir() and (child / "__init__.py").exists() for child in path.iterdir())


# ============================================================
# 3. 下载 sdist（PyPI 清华镜像）
# ============================================================
def _index_url(candidate: ProjectCandidate, config: DatasetConfig) -> str:
    """构造 simple 索引地址"""
    return f"{config.pypi_index.rstrip('/')}/{candidate.package}/"


def _sha256_of(path: Path) -> str:
    """计算文件 sha256（分块读取，避免大文件占用内存）"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_sdist_href(html: str, version: str) -> tuple[str, str]:
    """
    从 simple 索引页中定位指定版本的 .tar.gz 链接。

    返回:
        (相对 URL, 索引页声明的 sha256)；索引页未带 hash 时第二项为空串

    异常:
        ValueError: 页面中不存在该版本的 sdist
    """
    pattern = re.compile(r'href="([^"]+)"')
    for match in pattern.finditer(html):
        href = match.group(1)
        if not href.endswith(".tar.gz") and ".tar.gz#" not in href:
            continue
        if f"-{version}.tar.gz" not in href:
            continue
        sha = ""
        if "#sha256=" in href:
            sha = href.split("#sha256=", 1)[1].strip()
        return href.split("#", 1)[0], sha
    raise ValueError(f"索引页中未找到版本 {version} 的 sdist")


def _existing_sdist(candidate: ProjectCandidate, dest: Path) -> Optional[Path]:
    """查找本地已下载的同版本 sdist（断点续跑/离线复用）"""
    if not dest.exists():
        return None
    for path in dest.glob("*.tar.gz"):
        if f"-{candidate.expected_version}.tar.gz" in path.name:
            return path
    return None


def download_sdist(
    package: str,
    dest: str | Path,
    config: Optional[DatasetConfig] = None,
) -> ProjectArtifact:
    """
    下载指定包的 sdist 源码包（优先复用本地缓存）。

    参数:
        package: PyPI 包名
        dest: sdist 保存目录
        config: 评测集配置（默认读取单例）

    异常:
        FileNotFoundError: 离线模式下本地无缓存
        ValueError: 索引页缺少指定版本，或 sha256 校验失败
        urllib.error.URLError: 网络不可达
    """
    cfg = config or get_dataset_config()
    candidate = get_candidate(package, cfg)
    target_dir = Path(dest)
    target_dir.mkdir(parents=True, exist_ok=True)

    existing = _existing_sdist(candidate, target_dir)
    if existing is not None:
        logger.info("复用本地 sdist: %s", existing.name)
        return ProjectArtifact(
            package=candidate.package,
            version=candidate.expected_version,
            sdist_filename=existing.name,
            sdist_path=existing,
            sha256=_sha256_of(existing),
            license=candidate.license,
            source="pypi_sdist",
            download_url="",
        )

    if cfg.offline:
        raise FileNotFoundError(
            f"离线模式且本地缺少 {package}=={candidate.expected_version} 的 sdist"
        )

    index_url = _index_url(candidate, cfg)
    logger.info("读取 PyPI simple 索引: %s", index_url)
    with urllib.request.urlopen(index_url, timeout=cfg.download_timeout) as response:
        html = response.read().decode("utf-8", "ignore")

    href, expected_sha = _find_sdist_href(html, candidate.expected_version)
    download_url = urljoin(index_url, href)
    filename = unquote(href.rsplit("/", 1)[-1])
    target = target_dir / filename

    logger.info("下载 sdist: %s", download_url)
    with urllib.request.urlopen(download_url, timeout=cfg.download_timeout) as response:
        data = response.read()
    target.write_bytes(data)

    actual_sha = _sha256_of(target)
    if expected_sha and actual_sha != expected_sha:
        target.unlink(missing_ok=True)
        raise ValueError(f"sha256 校验失败: 期望 {expected_sha}，实际 {actual_sha}")

    logger.info("sdist 下载完成: %s（sha256=%s）", target.name, actual_sha[:12])
    return ProjectArtifact(
        package=candidate.package,
        version=candidate.expected_version,
        sdist_filename=target.name,
        sdist_path=target,
        sha256=actual_sha,
        license=candidate.license,
        source="pypi_sdist",
        download_url=download_url,
    )


# ============================================================
# 4. 解压并定位源码根目录
# ============================================================
def extract_sdist(
    artifact: ProjectArtifact,
    root: str | Path,
    config: Optional[DatasetConfig] = None,
) -> Path:
    """
    安全解压 sdist，并返回源码包根目录。

    参数:
        artifact: download_sdist 的返回值
        root: 解压根目录（通常为 data/projects）
        config: 评测集配置

    规则:
        1. sdist 顶层通常只有一个 `<name>-<version>/` 目录；
        2. 若已解压（存在同名目录且含打包文件），直接复用，实现幂等；
        3. 使用 tarfile 的 data 过滤器，拒绝路径穿越与特殊文件。
    """
    cfg = config or get_dataset_config()
    root_path = Path(root)
    root_path.mkdir(parents=True, exist_ok=True)

    existing = resolve_existing_project(artifact.package, cfg) if root_path == cfg.project_root else None
    if existing is not None:
        logger.info("复用已解压项目: %s", existing)
        return existing

    with tarfile.open(artifact.sdist_path, "r:gz") as tar:
        members = tar.getmembers()
        top_names = {member.name.split("/", 1)[0] for member in members if member.name}
        for member in members:
            # 拒绝绝对路径与 .. 路径穿越
            if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise ValueError(f"sdist 含非法路径: {member.name}")
        tar.extractall(root_path, filter="data")

    candidates = [root_path / name for name in top_names if (root_path / name).is_dir()]
    for path in candidates:
        if _looks_like_project_root(path):
            logger.info("解压完成，源码根目录: %s", path)
            return path
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError(f"sdist {artifact.sdist_filename} 未找到唯一源码根目录: {candidates}")


# ============================================================
# 5. 可行性验证（源码规模 / tests / 许可证 / pytest 收集）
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
        "site-packages",
        "node_modules",
        "_build",
        ".mypy_cache",
        ".pytest_cache",
        "docs",
        "doc",
        "examples",
        "example",
    }
)
_SKIP_FILES = frozenset({"setup.py", "setup.cfg", "conftest.py", "noxfile.py"})


def _iter_source_files(root: Path, config: DatasetConfig) -> Iterable[Path]:
    """遍历参与统计的库源码文件（排除 tests / 打包脚本 / 示例目录）"""
    test_dirs = {name.lower() for name in config.test_keywords}
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        parts = {part.lower() for part in relative.parts}
        if parts & _SKIP_DIRS:
            continue
        if parts & test_dirs:
            continue
        if path.name in _SKIP_FILES or path.name.startswith("test_"):
            continue
        yield path


def _count_loc(files: Iterable[Path]) -> tuple[int, int]:
    """统计源码有效行数（非空行）与文件数"""
    loc = 0
    count = 0
    for path in files:
        count += 1
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        loc += sum(1 for line in lines if line.strip())
    return loc, count


def _find_tests(root: Path, config: DatasetConfig) -> bool:
    """判断项目是否自带 pytest 测试（tests 目录或 test_*.py）"""
    test_dirs = {name.lower() for name in config.test_keywords}
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        parts = {part.lower() for part in relative.parts[:-1]}
        if parts & test_dirs:
            return True
        if path.name.startswith("test_"):
            return True
    return False


def _find_license_file(root: Path) -> str:
    """查找许可证文件（LICENSE / COPYING / NOTICE）"""
    for child in root.iterdir():
        name = child.name.lower()
        if child.is_file() and (
            name.startswith("license") or name.startswith("copying") or name.startswith("notice")
        ):
            return child.name
    for child in root.iterdir():
        if child.is_dir() and child.name.upper() == "LICENSES":
            return f"{child.name}/"
    return ""


def _parse_collected(output: str) -> int:
    """从 pytest 输出中解析收集到的用例数"""
    matches = re.findall(r"(\d+)\s+tests?\s+collected", output)
    if matches:
        return int(matches[-1])
    return sum(1 for line in output.splitlines() if "::" in line)


def _probe_pytest(root: Path, config: DatasetConfig) -> tuple[str, int, bool, str]:
    """
    用 pytest --collect-only 做可行性探测（不执行用例）。

    返回:
        (test_status, collected_tests, deps_missing, notes)
    """
    command = [
        sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "--no-header",
        str(root),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=config.pytest_collect_timeout,
            encoding="utf-8",
            errors="ignore",
        )
    except subprocess.TimeoutExpired:
        return "timeout", 0, False, f"收集超时（>{config.pytest_collect_timeout}s）"
    except OSError as exc:
        return "collection_error", 0, False, f"无法启动 pytest: {exc}"

    output = f"{completed.stdout}\n{completed.stderr}"
    collected = _parse_collected(output)
    deps_missing = bool(
        re.search(r"(ModuleNotFoundError|ImportError|No module named)", output)
    )

    if deps_missing:
        return "deps_missing", collected, True, "存在第三方依赖缺失，已记录但不阻断"
    if collected > 0 and completed.returncode == 0:
        return "collected", collected, False, ""
    if not collected and ("no tests ran" in output or "collected 0 items" in output):
        return "no_tests", 0, False, "未收集到测试用例"
    if collected > 0:
        return "collected", collected, False, "收集阶段存在非致命错误"
    return "collection_error", 0, False, "收集失败（详见日志）"


def verify_project(
    root: str | Path,
    package: str = "",
    domain: str = "",
    version: str = "",
    sha256: str = "",
    license_name: str = "",
    sdist_filename: str = "",
    config: Optional[DatasetConfig] = None,
) -> ProjectCheck:
    """
    对一个已解压项目执行可行性验证（步骤 44）。

    参数:
        root: 源码根目录
        package: 包名；缺省时取目录名
        domain / version / sha256 / license_name: 元数据回填
        config: 评测集配置
    """
    cfg = config or get_dataset_config()
    root_path = Path(root)
    if not root_path.exists():
        return ProjectCheck(
            package=package or root_path.name,
            domain=domain,
            version=version,
            sha256=sha256,
            license=license_name,
            sdist_filename=sdist_filename,
            status="missing",
            notes="源码目录不存在",
        )

    files = list(_iter_source_files(root_path, cfg))
    loc, py_files = _count_loc(files)
    has_tests = _find_tests(root_path, cfg)
    license_file = _find_license_file(root_path)

    if has_tests:
        test_status, collected, deps_missing, notes = _probe_pytest(root_path, cfg)
    else:
        test_status, collected, deps_missing, notes = "no_tests", 0, False, "项目无 tests 目录"

    return ProjectCheck(
        package=package or root_path.name,
        domain=domain,
        version=version,
        sha256=sha256,
        license=license_name,
        source="pypi_sdist",
        sdist_filename=sdist_filename,
        extract_dir=str(root_path),
        status="ok",
        loc=loc,
        py_files=py_files,
        has_tests=has_tests,
        test_status=test_status,
        collected_tests=collected,
        deps_missing=deps_missing,
        license_file=license_file,
        notes=notes,
    )


# ============================================================
# 6. 注册表落盘
# ============================================================
def write_projects_registry(checks: List[ProjectCheck], output_path: str | Path) -> Path:
    """
    将项目验证结果写入 outputs/dataset/projects.json。

    记录中如实写明 source=pypi_sdist、version、sha256、license、loc、test_status，
    并附 GitHub 不可达的说明，供论文与复现文档引用。
    """
    records = [check.to_record() for check in checks]
    payload = {
        "source_policy": (
            "GitHub 在当前网络不可达（git clone 返回 Connection was reset）；"
            "项目来源改为 PyPI sdist，以固定版本 + sha256 替代 commit，保证可复现。"
        ),
        "project_count": len(records),
        "projects": records,
    }
    return write_json(output_path, payload)


# ============================================================
# 7. 清理（供冒烟/测试删除临时解压目录）
# ============================================================
def remove_project_dir(path: str | Path) -> None:
    """删除指定的项目解压目录（仅供测试清理使用）"""
    target = Path(path)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)


__all__ = [
    "ProjectArtifact",
    "ProjectCheck",
    "get_candidate",
    "resolve_existing_project",
    "download_sdist",
    "extract_sdist",
    "verify_project",
    "write_projects_registry",
    "remove_project_dir",
]
