"""
评测集构建统一入口（步骤 43～47）
=====================================
一条命令完成"项目初选 → 可行性验证 → 批量方法提取 → 分层抽样 → 真值标注"：

    python -m scripts.build_dataset --mode smoke              # 内置玩具项目，1 个方法
    python -m scripts.build_dataset --mode full --target-size 120
    python -m scripts.build_dataset --mode full --target-size 500
    python -m scripts.build_dataset --mode full --offline     # 只用本地已解压项目

全部参数来自 config/dataset.py（环境变量 DATASET_MODE / DATASET_TARGET_SIZE /
DATASET_SEED / DATASET_OFFLINE / DATASET_PROJECT_ROOT / DATASET_SAMPLE_RATIO 等）。
命令行 --target-size 优先级高于环境变量；真实项目扫描与抽样不调用任何模型。

产物（outputs/dataset/）：
    projects.json         项目来源与验证结果
    inventory.csv         候选方法池
    eval_set_{N}.csv      评测集（主选 + 备用）
    annotation_draft.csv  真值标注草案
    review_sample.csv     20% 分层复核样本
    manifest.json         构建清单与 shortage 记录
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# 允许 `python scripts/build_dataset.py` 与 `python -m scripts.build_dataset` 两种方式
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.dataset import DatasetConfig, ProjectCandidate, load_dataset_config
from modules.dataset_builder import select_rows, write_eval_csv
from modules.ground_truth import (
    ANNOTATION_METHOD_NOTE,
    build_annotations,
    select_review_sample,
    write_annotation_csv,
    write_review_csv,
)
from modules.project_registry import (
    ProjectCheck,
    download_sdist,
    extract_sdist,
    resolve_existing_project,
    verify_project,
    write_projects_registry,
)
from modules.project_scanner import MethodEntry, scan_project, write_inventory_csv
from utils.helpers import write_json
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 内置玩具项目（smoke 模式，不触碰真实项目）
# ============================================================
TOY_PROJECT_FILES: Dict[str, str] = {
    "toy_lib/__init__.py": "",
    "toy_lib/arithmetic.py": (
        '"""玩具项目：算术与分类方法（冒烟验证专用）"""\n'
        "\n"
        "\n"
        "def add(a: int, b: int) -> int:\n"
        '    """返回两数之和。"""\n'
        "    return a + b\n"
        "\n"
        "\n"
        "def classify(score: int) -> str:\n"
        '    """按分数返回等级 A/B/C/D/F。"""\n'
        "    if score >= 90:\n"
        '        return "A"\n'
        "    elif score >= 80:\n"
        '        return "B"\n'
        "    elif score >= 60:\n"
        '        return "C"\n'
        "    elif score >= 40:\n"
        '        return "D"\n'
        "    else:\n"
        '        return "F"\n'
        "\n"
        "\n"
        "def divide(a: float, b: float) -> float:\n"
        '    """返回 a / b；除数为零时抛 ValueError。"""\n'
        "    if b == 0:\n"
        '        raise ValueError("除数不能为零")\n'
        "    return a / b\n"
    ),
    "toy_lib/counter.py": (
        '"""玩具项目：带状态类（验证类方法提取）"""\n'
        "\n"
        "\n"
        "class Counter:\n"
        '    """简单计数器。"""\n'
        "\n"
        "    def __init__(self, start: int = 0) -> None:\n"
        "        self.value = start\n"
        "\n"
        "    def increment(self, step: int = 1) -> int:\n"
        '        """自增并返回当前值。"""\n'
        "        self.value += step\n"
        "        return self.value\n"
    ),
    "pyproject.toml": (
        "[project]\n"
        'name = "toy-lib"\n'
        'version = "0.1.0"\n'
        'description = "smoke test fixture"\n'
    ),
    "LICENSE": "MIT License\n",
}


def create_toy_project(root: str | Path) -> Path:
    """
    在指定目录写出内置玩具项目，返回项目根目录。

    参数:
        root: 目标目录（不存在时自动创建）
    """
    target = Path(root)
    for relative, content in TOY_PROJECT_FILES.items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return target


# ============================================================
# 2. 项目准备（下载 / 解压 / 验证，含备选替换）
# ============================================================
def _prepare_project(
    candidate: ProjectCandidate,
    config: DatasetConfig,
) -> Tuple[Optional[ProjectCheck], Optional[Path]]:
    """
    准备单个项目：本地复用 → 下载 sdist → 解压 → 可行性验证。

    失败时返回 (None, None)，由调用方决定是否启用备选项目。
    """
    local = resolve_existing_project(candidate.package, config)
    artifact = None
    if local is None:
        if config.offline:
            logger.warning("离线模式跳过未解压项目: %s", candidate.package)
            return None, None
        try:
            artifact = download_sdist(candidate.package, config.sdist_dir, config)
            local = extract_sdist(artifact, config.project_root, config)
        except Exception as exc:  # noqa: BLE001 - 单个项目失败不阻断整批
            logger.error("项目 %s 下载/解压失败: %s", candidate.package, exc)
            return None, None
    else:
        logger.info("复用本地项目: %s", local)
        try:
            artifact = download_sdist(candidate.package, config.sdist_dir, config)
        except Exception:  # noqa: BLE001 - 离线且无 sdist 时仍可验证本地源码
            artifact = None

    check = verify_project(
        local,
        package=candidate.package,
        domain=candidate.domain,
        version=artifact.version if artifact else candidate.expected_version,
        sha256=artifact.sha256 if artifact else "",
        license_name=candidate.license,
        sdist_filename=artifact.sdist_filename if artifact else "",
        config=config,
    )
    print(
        f"  [项目] {check.package:<18} loc={check.loc:<6} "
        f"tests={str(check.has_tests):<5} pytest={check.test_status}"
        + (f"({check.collected_tests})" if check.collected_tests else "")
    )
    return check, Path(local)


def prepare_projects(
    config: DatasetConfig,
) -> Tuple[List[ProjectCheck], Dict[str, Path], List[ProjectCheck]]:
    """
    按优先级准备 6 个项目；主项目不可用时按同组备选清单替换。

    返回:
        (成功项目检查结果, 项目名→源码根目录, 失败/跳过的检查记录)
    """
    checks: List[ProjectCheck] = []
    roots: Dict[str, Path] = {}
    failed: List[ProjectCheck] = []
    used_packages: set[str] = set()

    for candidate in config.candidates:
        if candidate.package in used_packages:
            continue
        used_packages.add(candidate.package)
        check, root = _prepare_project(candidate, config)
        if check is not None and root is not None:
            checks.append(check)
            roots[candidate.package] = root
            continue

        failed.append(
            ProjectCheck(
                package=candidate.package,
                domain=candidate.domain,
                version=candidate.expected_version,
                license=candidate.license,
                status="failed",
                notes="下载/解压/验证失败，已尝试启用备选项目",
            )
        )
        # ---- 按同组备选清单替换（保持领域互不相同） ----
        for alternate in config.alternates:
            if alternate.package in used_packages:
                continue
            used_packages.add(alternate.package)
            alt_check, alt_root = _prepare_project(alternate, config)
            if alt_check is not None and alt_root is not None:
                checks.append(alt_check)
                roots[alternate.package] = alt_root
                break
    return checks, roots, failed


# ============================================================
# 3. smoke 模式
# ============================================================
def build_smoke(config: DatasetConfig, output_dir: Path) -> int:
    """
    只用内置玩具项目跑通完整链路（目标 1 个方法）。

    输出写入 output_dir/smoke，避免覆盖真实评测集产物。
    """
    smoke_dir = output_dir / "smoke"
    with tempfile.TemporaryDirectory(prefix="phase4_smoke_") as tmp:
        project_root = create_toy_project(Path(tmp) / "toy")
        check = verify_project(
            project_root,
            package="toy-lib",
            domain="玩具验证",
            version="0.1.0",
            sha256="offline",
            license_name="MIT",
            config=config,
        )
        entries = scan_project(
            project_root,
            project="toy-lib",
            domain="玩具验证",
            version="0.1.0",
            sha256="offline" * 8,
            config=config,
        )
        write_inventory_csv(entries, smoke_dir / "inventory.csv")

        rows, result = select_rows(
            entries, config.smoke_target_size, config.seed, config
        )
        write_eval_csv(rows, smoke_dir / f"eval_set_{config.smoke_target_size}.csv")

        selected_ids = {row.sample_id for row in rows}
        selected_entries = [
            entry
            for entry in entries
            if f"{entry.project}::{entry.file}::{entry.qualified_name}" in selected_ids
        ]
        drafts = build_annotations(selected_entries, {"toy-lib": project_root})
        write_annotation_csv(drafts, smoke_dir / "annotation_draft.csv")
        reviews = select_review_sample(drafts, config.review_ratio, config.seed, config)
        write_review_csv(reviews, smoke_dir / "review_sample.csv")

        write_projects_registry([check], smoke_dir / "projects.json")
        write_json(
            smoke_dir / "manifest.json",
            {
                "mode": "smoke",
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "target_size": config.smoke_target_size,
                "seed": config.seed,
                "projects": [check.to_record()],
                "inventory_count": len(entries),
                "dataset_rows": len(rows),
                "dataset_primary": result.primary_count,
                "dataset_backup": result.backup_count,
                "layer_distribution": result.layer_distribution,
                "shortage": result.shortage,
                "annotation_note": ANNOTATION_METHOD_NOTE,
            },
        )

    print(
        f"smoke 完成：方法池 {len(entries)}，评测集 {len(rows)} 行，"
        f"标注 {len(drafts)}，复核 {len(reviews)}"
    )
    return len(rows)


# ============================================================
# 4. full 模式
# ============================================================
def build_full(config: DatasetConfig, output_dir: Path) -> int:
    """
    真实项目全量构建：6 个项目 → inventory → 评测集 → 标注草案 → 复核样本。
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"开始构建评测集：target={config.target_size} seed={config.seed} "
          f"offline={config.offline}")

    checks, roots, failed = prepare_projects(config)
    write_projects_registry(checks + failed, output_dir / "projects.json")
    if not checks:
        print("[FAIL] 没有任何可用项目，无法构建评测集")
        return 1

    # ---- 步骤 45：批量方法提取 ----
    entries: List[MethodEntry] = []
    for check in checks:
        root = roots[check.package]
        entries.extend(
            scan_project(
                root,
                project=check.package,
                domain=check.domain,
                version=check.version,
                sha256=check.sha256,
                config=config,
            )
        )
    write_inventory_csv(entries, output_dir / "inventory.csv")
    inventory_shortage = max(0, config.inventory_min - len(entries))
    print(f"候选方法池：{len(entries)} 条（目标 ≥{config.inventory_min}）")

    # ---- 步骤 46：分层抽样 ----
    rows, result = select_rows(entries, config.target_size, config.seed, config)
    eval_path = output_dir / f"eval_set_{config.target_size}.csv"
    write_eval_csv(rows, eval_path)
    print(
        f"评测集：主选 {result.primary_count} + 备用 {result.backup_count} = "
        f"{len(rows)} 行（目标 {config.target_size}）"
    )

    # ---- 步骤 47：真值标注 + 20% 复核 ----
    entry_map: Dict[str, MethodEntry] = {}
    for entry in entries:
        entry_map[f"{entry.project}::{entry.file}::{entry.qualified_name}"] = entry
    selected_entries = [
        entry_map[row.sample_id] for row in rows if row.sample_id in entry_map
    ]
    drafts = build_annotations(selected_entries, roots)
    write_annotation_csv(drafts, output_dir / "annotation_draft.csv")
    reviews = select_review_sample(drafts, config.review_ratio, config.seed, config)
    write_review_csv(reviews, output_dir / "review_sample.csv")
    print(f"标注草案：{len(drafts)} 条；复核样本：{len(reviews)} 条")

    # ---- manifest ----
    write_json(
        output_dir / "manifest.json",
        {
            "mode": "full",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "target_size": config.target_size,
            "scaled_size": result.scaled_size,
            "seed": config.seed,
            "sample_ratio": config.sample_ratio,
            "layer_ratios": config.layer_ratios(),
            "source_policy": (
                "GitHub 在当前网络不可达（Connection was reset），"
                "项目来源=PyPI sdist（清华镜像），以固定版本 + sha256 替代 commit"
            ),
            "projects": [check.to_record() for check in checks],
            "failed_projects": [check.to_record() for check in failed],
            "inventory": {
                "file": str(output_dir / "inventory.csv"),
                "count": len(entries),
                "target_min": config.inventory_min,
                "shortage": inventory_shortage,
            },
            "dataset": {
                "file": str(eval_path),
                "rows": len(rows),
                "primary_count": result.primary_count,
                "backup_count": result.backup_count,
                "project_quotas": result.project_quotas,
                "project_distribution": result.project_distribution,
                "layer_distribution": result.layer_distribution,
            },
            "annotation": {
                "file": str(output_dir / "annotation_draft.csv"),
                "count": len(drafts),
                "review_file": str(output_dir / "review_sample.csv"),
                "review_count": len(reviews),
                "review_ratio": config.review_ratio,
                "note": ANNOTATION_METHOD_NOTE,
            },
            "shortage": result.shortage,
        },
    )

    if inventory_shortage > 0:
        print(
            f"[提示] 候选方法池不足 {config.inventory_min} 条，"
            f"缺口 {inventory_shortage}，可在 manifest.json 中查看。"
        )
    if result.shortage:
        print(f"[提示] 抽样存在 {len(result.shortage)} 个项目级缺口，已写入 manifest.json。")
    return 0


# ============================================================
# 5. 命令行入口
# ============================================================
def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析命令行参数（未指定的项沿用环境变量/默认配置）"""
    parser = argparse.ArgumentParser(description="评测集构建统一入口（步骤 43～47）")
    parser.add_argument(
        "--mode",
        choices=["smoke", "full"],
        default=None,
        help="运行模式：smoke（内置玩具项目）/ full（真实项目）",
    )
    parser.add_argument(
        "--target-size",
        type=int,
        default=None,
        help="目标样本量（默认 120；优先级高于 DATASET_TARGET_SIZE）",
    )
    parser.add_argument("--seed", type=int, default=None, help="随机种子（默认 42）")
    parser.add_argument(
        "--offline",
        action="store_true",
        default=None,
        help="离线模式：只用本地已解压项目，不联网",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """主入口：构建配置 → 分发 smoke/full → 返回退出码"""
    args = parse_args(argv)
    overrides: Dict[str, object] = {}
    if args.mode:
        overrides["mode"] = args.mode
    if args.target_size is not None:
        overrides["target_size"] = args.target_size
    if args.seed is not None:
        overrides["seed"] = args.seed
    if args.offline:
        overrides["offline"] = True

    config = load_dataset_config(overrides)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    try:
        if config.mode == "smoke":
            built = build_smoke(config, config.output_dir)
            return 0 if built > 0 else 1
        return build_full(config, config.output_dir)
    except Exception as exc:  # noqa: BLE001 - 顶层异常打印后非零退出
        logger.exception("评测集构建失败: %s", exc)
        print(f"[FAIL] 构建异常: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
