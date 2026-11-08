"""
受控缺陷集构建脚本（步骤 48，阶段五）
=====================================
从评测集主选样本（is_backup=false）按复杂度分层抽取 N 个方法，
对每个方法按"场景-方法特征"匹配注入 1 个规则化缺陷：

- 特征匹配优先级：float_precision（含 round/isclose）→ exception_path（含 raise）
  → null_input（含空值/边界守卫）→ extreme_value（含数值比较）；
- 若特征匹配的场景无候选点，按启用场景顺序回退；全部失败则跳过并记录；
- 注入开关与场景由 --scenarios / EXP_DEFECT_SCENARIOS 控制，不做无脑全注入。

产物（默认 outputs/defects/）：
- <sample_id>_defect.py   缺陷版本（可直接执行）
- <sample_id>_orig.py     成对的原始版本（同上下文提取，便于成对加载）
- defects_manifest.json   缺陷清单（diff、注入点、成对文件路径、跳过原因）
- review_checklist.csv    人工确认表（confirmed 列留空待填）

命令行:
    python -m scripts.build_defect_set --size 25 --seed 42
    python -m scripts.build_defect_set --scenarios null_input,exception_path --dry-run
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.dataset import get_dataset_config
from config.experiment import ALL_SCENARIOS, ExperimentConfig, load_experiment_config
from modules.dataset_builder import LAYER_ORDER, SampleRow, normalize_level, read_eval_csv
from modules.defect_injector import DefectInjector
from utils.helpers import safe_filename
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================
# 1. 分层抽样
# ============================================================
def stratified_sample(
    rows: Sequence[SampleRow],
    size: int,
    seed: int,
    layer_ratios: dict[str, float],
) -> List[SampleRow]:
    """
    按复杂度分层（简单/中等/复杂比例）从主选样本中抽取 size 个。

    某层不足时差额由其余层补齐；固定种子保证可复现。
    """
    layers: dict[str, List[SampleRow]] = {layer: [] for layer in LAYER_ORDER}
    for row in rows:
        layers.setdefault(normalize_level(row.complexity_level), []).append(row)

    rng = random.Random(seed)
    for layer_rows in layers.values():
        rng.shuffle(layer_rows)

    # 按目标比例做最大余数法分配
    total_ratio = sum(layer_ratios.values()) or 1.0
    quotas: dict[str, int] = {}
    fractions: List[tuple[float, str]] = []
    for layer in LAYER_ORDER:
        exact = size * layer_ratios.get(layer, 0.0) / total_ratio
        quotas[layer] = int(exact)
        fractions.append((exact - int(exact), layer))
    remainder = size - sum(quotas.values())
    for _, layer in sorted(fractions, key=lambda item: -item[0])[:remainder]:
        quotas[layer] += 1

    picked: List[SampleRow] = []
    for layer in LAYER_ORDER:
        picked.extend(layers.get(layer, [])[: quotas[layer]])

    # 不足部分从剩余候选补齐
    if len(picked) < size:
        picked_ids = {row.sample_id for row in picked}
        pool = [row for layer in LAYER_ORDER for row in layers.get(layer, [])
                if row.sample_id not in picked_ids]
        picked.extend(pool[: size - len(picked)])
    return picked[:size]


def iter_stratified(
    rows: Sequence[SampleRow],
    seed: int,
    layer_ratios: dict[str, float],
) -> Iterable[SampleRow]:
    """
    按复杂度分层比例的轮询顺序产出候选样本（不截断）。

    真实代码中相当一部分方法没有任何可注入候选点（无守卫/raise/边界比较），
    因此构建缺陷集采用"分层轮询遍历 + 跳过不可注入样本"策略：
    按层比例依次考察，直到注满 size 或主选样本耗尽（耗尽时如实记录缺口）。
    """
    layers: dict[str, List[SampleRow]] = {layer: [] for layer in LAYER_ORDER}
    for row in rows:
        layers.setdefault(normalize_level(row.complexity_level), []).append(row)
    rng = random.Random(seed)
    for layer_rows in layers.values():
        rng.shuffle(layer_rows)

    # 层出现顺序按目标比例加权展开（如 3:5:2 → 每 10 步 简单×3 中等×5 复杂×2）
    total_ratio = sum(layer_ratios.values()) or 1.0
    per_round = {
        layer: max(1, round(layer_ratios.get(layer, 0.0) * 10 / total_ratio))
        for layer in LAYER_ORDER
    }
    indices = {layer: 0 for layer in LAYER_ORDER}
    while True:
        progressed = False
        for layer in LAYER_ORDER:
            for _ in range(per_round[layer]):
                pool = layers.get(layer, [])
                if indices[layer] < len(pool):
                    yield pool[indices[layer]]
                    indices[layer] += 1
                    progressed = True
        if not progressed:
            return


# ============================================================
# 2. 场景-方法特征匹配
# ============================================================
_FEATURE_PRIORITY: List[str] = [
    "float_precision",
    "exception_path",
    "null_input",
    "extreme_value",
]


def match_scenario(
    injector: DefectInjector, source_code: str
) -> Optional[str]:
    """
    按方法特征匹配注入场景：按特征优先级找第一个存在候选点的启用场景。

    返回:
        场景名；所有启用场景均无候选点时返回 None
    """
    supported = set(injector.supported_scenarios(source_code))
    for scenario in _FEATURE_PRIORITY:
        if scenario in supported:
            return scenario
    for scenario in injector.scenarios:
        if scenario in supported:
            return scenario
    return None


# ============================================================
# 3. 源码定位
# ============================================================
def _resolve_project_file(project: str, version: str, rel_file: str) -> Path:
    """解析样本文件绝对路径：data/projects/<project>-<version>/<file>（含回退）"""
    root = get_dataset_config().project_root
    candidates: List[Path] = []
    if version:
        candidates.append(root / f"{project}-{version}" / rel_file)
    candidates.extend(sorted(root.glob(f"{project}-*/{rel_file}")))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"无法定位样本文件: {project}-{version}/{rel_file}")


def _extract_context(source_file: Path, class_name: Optional[str], method_name: str) -> str:
    """提取带 import 上下文的方法源码（与 run_experiment 同口径）"""
    from scripts.run_baseline import extract_method_source

    qualified = f"{class_name}.{method_name}" if class_name else method_name
    code_context, _sample = extract_method_source(source_file, qualified)
    return code_context


# ============================================================
# 4. 主构建流程
# ============================================================
def build_defect_set(
    size: int,
    seed: int,
    scenarios: Sequence[str],
    eval_csv: Path,
    output_dir: Path,
) -> dict:
    """
    构建受控缺陷集并落盘。

    分层轮询遍历主选样本，对首个匹配到候选点的方法注入 1 个缺陷，
    直到注满 size 个或主选样本耗尽（不可注入的样本记入 skipped）。

    返回:
        汇总字典（injected / skipped / examined / 输出路径），供 CLI 与离线验收使用
    """
    rows = [row for row in read_eval_csv(eval_csv) if not row.is_backup]
    if not rows:
        raise ValueError(f"评测集主选样本为空: {eval_csv}")

    ratios = get_dataset_config().layer_ratios()
    injector = DefectInjector(scenarios=scenarios, seed=seed)

    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_entries: List[dict] = []
    skipped: List[dict] = []
    examined = 0

    for row in iter_stratified(rows, seed, ratios):
        if len(manifest_entries) >= size:
            break
        examined += 1
        entry_base = {
            "sample_id": row.sample_id,
            "project": row.project,
            "file": row.file,
            "class_name": row.class_name or "",
            "method_name": row.method_name,
            "complexity_level": row.complexity_level,
        }
        try:
            source_file = _resolve_project_file(row.project, row.source_version, row.file)
            original_context = _extract_context(source_file, row.class_name, row.method_name)
        except Exception as exc:  # noqa: BLE001 - 单样本失败不中断整体
            skipped.append(entry_base | {"reason": f"source_error: {type(exc).__name__}: {exc}"})
            continue

        scenario = match_scenario(injector, original_context)
        if scenario is None:
            skipped.append(entry_base | {"reason": "no_candidate: 启用场景均无候选点"})
            continue

        defect_id = f"{row.sample_id}::{scenario}"
        result = injector.inject(
            original_context, scenario=scenario, seed=seed, defect_id=defect_id
        )
        if result is None:
            skipped.append(entry_base | {"reason": f"inject_failed: {scenario}"})
            continue

        stem = safe_filename(row.sample_id)
        defect_file = output_dir / f"{stem}_defect.py"
        original_file_out = output_dir / f"{stem}_orig.py"
        defect_file.write_text(result.defective_source + "\n", encoding="utf-8")
        original_file_out.write_text(original_context.strip() + "\n", encoding="utf-8")

        record = result.record
        manifest_entries.append(
            entry_base
            | {
                "defect_id": record.defect_id,
                "scenario": record.scenario,
                "defect_type": record.defect_type,
                "lineno": record.lineno,
                "original_snippet": record.original_snippet,
                "injected_snippet": record.injected_snippet,
                "diff": record.diff,
                "validated": record.validated,
                "defect_file": str(defect_file),
                "original_context_file": str(original_file_out),
                "original_source_file": str(source_file),
            }
        )

    manifest = {
        "size_requested": size,
        "size_achieved": len(manifest_entries),
        "seed": seed,
        "scenarios": list(scenarios),
        "eval_csv": str(eval_csv),
        "examined_count": examined,
        "injected_count": len(manifest_entries),
        "skipped_count": len(skipped),
        "note": "受控缺陷集，仅用于 DR/F1 受控验证，非主结果",
        "defects": manifest_entries,
        "skipped": skipped,
    }
    manifest_path = output_dir / "defects_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    checklist_path = output_dir / "review_checklist.csv"
    with checklist_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["sample_id", "defect_type", "diff", "confirmed"]
        )
        writer.writeheader()
        for entry in manifest_entries:
            writer.writerow(
                {
                    "sample_id": entry["sample_id"],
                    "defect_type": entry["defect_type"],
                    "diff": entry["diff"],
                    "confirmed": "",
                }
            )

    return {
        "injected": len(manifest_entries),
        "skipped": len(skipped),
        "examined": examined,
        "manifest": str(manifest_path),
        "checklist": str(checklist_path),
        "output_dir": str(output_dir),
    }


# ============================================================
# 5. CLI
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    config = load_experiment_config()
    parser = argparse.ArgumentParser(description="受控缺陷集构建（步骤 48）")
    parser.add_argument("--size", type=int, default=config.defect_set_size,
                        help=f"缺陷集规模（默认 {config.defect_set_size}）")
    parser.add_argument("--seed", type=int, default=config.defect_seed,
                        help=f"分层抽样与注入种子（默认 {config.defect_seed}）")
    parser.add_argument("--scenarios", default=",".join(config.defect_scenarios),
                        help="逗号分隔的启用场景：" + ",".join(ALL_SCENARIOS))
    parser.add_argument("--eval-csv", default=str(config.eval_csv),
                        help="评测集 CSV（默认 outputs/dataset/eval_set_120.csv）")
    parser.add_argument("--output-dir", default=str(config.defects_dir),
                        help="产物目录（默认 outputs/defects）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印分层抽样与场景匹配计划，不落盘")
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    scenarios = [item.strip() for item in args.scenarios.split(",") if item.strip()]
    unknown = [name for name in scenarios if name not in ALL_SCENARIOS]
    if unknown:
        print(f"[错误] 未知缺陷场景: {unknown}", file=sys.stderr)
        return 2

    eval_csv = Path(args.eval_csv)
    if not eval_csv.is_absolute():
        eval_csv = PROJECT_ROOT / eval_csv
    if not eval_csv.exists():
        print(f"[错误] 评测集 CSV 不存在: {eval_csv}", file=sys.stderr)
        return 2
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = PROJECT_ROOT / output_dir

    if args.dry_run:
        rows = [row for row in read_eval_csv(eval_csv) if not row.is_backup]
        injector = DefectInjector(scenarios=scenarios, seed=args.seed)
        print(f"主选样本 {len(rows)}，目标注入 {args.size}，启用场景 {scenarios}")
        injected = 0
        for row in iter_stratified(rows, args.seed, get_dataset_config().layer_ratios()):
            if injected >= args.size:
                break
            try:
                source_file = _resolve_project_file(row.project, row.source_version, row.file)
                context = _extract_context(source_file, row.class_name, row.method_name)
                scenario = match_scenario(injector, context)
            except Exception as exc:  # noqa: BLE001
                scenario = None
                print(f"[dry-run] {row.sample_id} [{row.complexity_level}] → "
                      f"(源码错误: {type(exc).__name__})")
                continue
            if scenario is None:
                print(f"[dry-run] {row.sample_id} [{row.complexity_level}] → (无候选，跳过)")
            else:
                injected += 1
                print(f"[dry-run] {row.sample_id} [{row.complexity_level}] → "
                      f"{scenario}  (#{injected})")
        print(f"[dry-run] 预计可注入 {min(injected, args.size)}/{args.size}")
        return 0

    summary = build_defect_set(args.size, args.seed, scenarios, eval_csv, output_dir)
    print(
        f"受控缺陷集构建完成：注入 {summary['injected']} 个，"
        f"考察 {summary.get('examined', '-')} 个，跳过 {summary['skipped']} 个\n"
        f"  manifest: {summary['manifest']}\n"
        f"  人工确认表: {summary['checklist']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
