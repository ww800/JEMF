"""
阶段四离线验收（步骤 43～47）
=====================================
完全离线、不调用真实模型、不花 Token：

1. 内置玩具项目 → 扫描 → inventory 字段与数量校验；
2. smoke 模式抽样 1 个方法 → CSV 行数与字段齐全；
3. 标注草案可生成、20% 分层复核比例正确；
4. target=120 / 500 的项目配额与分层配额计算正确（含合成池整链路抽样）；
5. 取 more-itertools 的 `one`（无第三方依赖），用 FakeLLM 跑一次 Pipeline(B1)，
   断言 status=completed、RoundRecord/RunRecord 落盘、指标合法、Token 有值、
   且真实 LLM 工厂未被调用（无网络）；
6. 若真实产物 eval_set_120.csv 已存在，校验主选行数、分层与项目分布。

运行:
    python -m scripts.verify_phase4
"""

from __future__ import annotations

import ast
import csv
import json
import sys
import tempfile
import textwrap
import traceback
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.pipeline as pipeline_module
from config.dataset import DatasetConfig, load_dataset_config
from core.pipeline import Pipeline
from core.recorder import Recorder
from models.record import SampleRecord
from modules.dataset_builder import (
    EVAL_FIELDS,
    LAYER_ORDER,
    compute_layer_targets,
    compute_quotas,
    normalize_level,
    read_eval_csv,
    select_rows,
    write_eval_csv,
)
from modules.ground_truth import (
    build_annotations,
    select_review_sample,
    write_annotation_csv,
    write_review_csv,
)
from modules.project_registry import get_candidate, resolve_existing_project
from modules.project_scanner import MethodEntry, scan_project
from scripts.build_dataset import create_toy_project
from scripts.verify_phase3 import FakeLLM

RESULTS: list[tuple[str, bool, str]] = []


# ============================================================
# 0. 检查框架
# ============================================================
def run_check(name: str, func) -> None:
    """执行单项检查并记录 PASS/FAIL"""
    try:
        detail = func() or ""
        RESULTS.append((name, True, detail))
        print(f"[PASS] {name}: {detail}")
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
        traceback.print_exc()


def _toy_config(tmp_root: Path, **overrides) -> DatasetConfig:
    """构造指向临时目录的评测集配置（不影响真实产物）"""
    config = load_dataset_config(
        {
            "output_dir": tmp_root,
            "project_root": tmp_root / "projects",
        }
    )
    if overrides:
        config = config.model_copy(update=overrides)
    return config


# ============================================================
# 1. 玩具项目扫描
# ============================================================
def check_toy_scan(tmp_root: Path) -> str:
    """玩具项目应抽出 4 个公开方法，且字段 / 打标齐全"""
    project = create_toy_project(tmp_root / "toy_scan")
    entries = scan_project(
        project,
        project="toy-lib",
        domain="玩具验证",
        version="0.1.0",
        sha256="0" * 64,
        config=_toy_config(tmp_root),
    )
    assert len(entries) == 4, f"玩具项目应提取 4 个方法，实际 {len(entries)}"
    names = {entry.method_name for entry in entries}
    assert names == {"add", "classify", "divide", "increment"}, f"方法集合异常: {names}"
    classify = next(entry for entry in entries if entry.method_name == "classify")
    assert classify.complexity_level == "中等", f"classify 等级异常: {classify.complexity_level}"
    assert classify.cyclomatic_complexity >= 4, "classify 圈复杂度偏低"
    assert classify.function_type in {"逻辑判断", "其他"}, classify.function_type
    for entry in entries:
        assert entry.loc >= 3, f"{entry.qualified_name} loc={entry.loc} 低于门槛"
        assert entry.signature.startswith(entry.method_name + "("), entry.signature
        assert entry.start_line > 0
    return f"4 个方法：{', '.join(sorted(names))}"


# ============================================================
# 2. smoke 抽样与 CSV 字段
# ============================================================
def check_smoke_sampling(tmp_root: Path) -> str:
    """smoke 目标 1：CSV 1 行，字段严格齐全且通过 SampleRecord 校验"""
    project = create_toy_project(tmp_root / "toy_sample")
    config = _toy_config(tmp_root, smoke_target_size=1)
    entries = scan_project(
        project,
        project="toy-lib",
        domain="玩具验证",
        version="0.1.0",
        sha256="1" * 64,
        config=config,
    )
    rows, result = select_rows(entries, config.smoke_target_size, config.seed, config)
    assert len(rows) == 1, f"smoke 应抽 1 行，实际 {len(rows)}"
    assert result.primary_count == 1 and result.backup_count == 0

    csv_path = write_eval_csv(rows, tmp_root / "eval_set_1.csv")
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        header = next(csv.reader(handle))
    assert header == EVAL_FIELDS, f"CSV 表头不符: {header}"
    loaded = read_eval_csv(csv_path)
    assert len(loaded) == 1
    loaded[0].to_sample_record()  # 字段合法性由 SampleRecord 兜底
    assert loaded[0].sample_id == rows[0].sample_id
    assert loaded[0].commit.count("+") == 1, "commit 应为 version+短 sha"
    return f"1 行，{len(header)} 个字段"


# ============================================================
# 3. 标注草案与 20% 复核
# ============================================================
def check_annotation_and_review(tmp_root: Path) -> str:
    """标注三类字段可生成；复核按 20% 分层抽取"""
    project = create_toy_project(tmp_root / "toy_annotation")
    config = _toy_config(tmp_root, review_ratio=0.2)
    entries = scan_project(
        project,
        project="toy-lib",
        domain="玩具验证",
        version="0.1.0",
        sha256="2" * 64,
        config=config,
    )
    drafts = build_annotations(entries, {"toy-lib": project})
    assert len(drafts) == len(entries), "标注数量与样本数不一致"
    for draft in drafts:
        assert draft.expected_behavior.strip(), f"{draft.sample_id} 缺少预期行为"
        assert draft.draft_source in {"docstring", "ast", "heuristic"}
        assert draft.confidence in {"high", "medium", "low"}
        parsed = json.loads(draft.exception_types)
        assert isinstance(parsed, list), f"{draft.sample_id} exception_types 非列表"
    divide = next(draft for draft in drafts if draft.method_name == "divide")
    assert divide.exception_types == '["ValueError"]', divide.exception_types
    classify = next(draft for draft in drafts if draft.method_name == "classify")
    assert classify.boundary_conditions, "classify 缺少边界条件"

    reviews = select_review_sample(drafts, config.review_ratio, config.seed, config)
    assert 0 < len(reviews) <= max(1, round(len(drafts) * config.review_ratio)), len(reviews)

    annotation_path = write_annotation_csv(drafts, tmp_root / "annotation_draft.csv")
    review_path = write_review_csv(reviews, tmp_root / "review_sample.csv")
    with annotation_path.open("r", encoding="utf-8", newline="") as handle:
        header = next(csv.reader(handle))
    assert "expected_behavior" in header and "draft_source" in header
    with review_path.open("r", encoding="utf-8", newline="") as handle:
        review_rows = list(csv.DictReader(handle))
    assert all(row["review_status"] == "pending" for row in review_rows)
    return f"标注 {len(drafts)} 条，复核 {len(reviews)} 条"


# ============================================================
# 4. 配额计算（120 / 500）
# ============================================================
def _synthetic_pool(n_projects: int = 6, per_project: int = 30) -> list[MethodEntry]:
    """合成候选池：每项目 10 简单 / 15 中等 / 5 复杂"""
    pool: list[MethodEntry] = []
    for index in range(n_projects):
        project = f"proj{index:02d}"
        for layer, count in (("简单", 10), ("中等", 15), ("复杂", 5)):
            for item in range(count):
                pool.append(
                    MethodEntry(
                        project=project,
                        domain=f"domain{index}",
                        file=f"mod/item{item}.py",
                        class_name=None,
                        method_name=f"func_{layer}_{item}",
                        qualified_name=f"func_{layer}_{item}",
                        signature=f"func_{layer}_{item}()",
                        loc=5,
                        cyclomatic_complexity={"简单": 2, "中等": 4, "复杂": 8}[layer],
                        complexity_level=layer,
                        function_type="其他",
                        start_line=1,
                        source_version="1.0",
                        source_sha256="a" * 64,
                    )
                )
    return pool


def check_quota_math() -> str:
    """120 / 500 的项目配额与分层配额必须正确"""
    quotas_120 = compute_quotas(6, 120)
    assert quotas_120 == [20] * 6, f"120 配额异常: {quotas_120}"
    quotas_500 = compute_quotas(6, 500)
    assert sum(quotas_500) == 500, f"500 配额总和异常: {quotas_500}"
    assert all(value in (83, 84) for value in quotas_500), quotas_500

    layers_120 = compute_layer_targets(120, {"简单": 0.3, "中等": 0.5, "复杂": 0.2})
    assert layers_120 == {"简单": 36, "中等": 60, "复杂": 24}, layers_120
    layers_500 = compute_layer_targets(500, {"简单": 0.3, "中等": 0.5, "复杂": 0.2})
    assert sum(layers_500.values()) == 500, layers_500
    assert abs(layers_500["简单"] - 150) <= 1 and abs(layers_500["复杂"] - 100) <= 1

    config = load_dataset_config({"target_size": 120})
    rows, result = select_rows(_synthetic_pool(), 120, 42, config)
    primary = [row for row in rows if not row.is_backup]
    assert len(primary) == 120, f"合成池主选异常: {len(primary)}"
    counts = {project: 0 for project in result.project_quotas}
    for row in primary:
        counts[row.project] += 1
    assert set(counts.values()) == {20}, f"项目分布异常: {counts}"
    layer_counts = {layer: 0 for layer in LAYER_ORDER}
    for row in primary:
        layer_counts[normalize_level(row.complexity_level)] += 1
    assert layer_counts == layers_120, f"合成池分层异常: {layer_counts}"
    return f"120→{quotas_120}；500→{quotas_500}；分层={layer_counts}"


# ============================================================
# 5. 真实方法 + FakeLLM 的 Pipeline 单方法冒烟
# ============================================================
def _method_source(path: Path, entry: MethodEntry) -> str:
    """按 AST 定位方法并截取源码（用于 Pipeline 的 target_code）"""
    source = path.read_text(encoding="utf-8", errors="ignore")
    tree = ast.parse(source)
    lines = source.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != entry.method_name:
            continue
        start = min([node.lineno] + [d.lineno for d in node.decorator_list])
        if start != entry.start_line:
            continue
        return textwrap.dedent("\n".join(lines[start - 1:node.end_lineno]))
    raise AssertionError(f"未定位到 {entry.qualified_name}")


def check_pipeline_smoke(tmp_root: Path) -> str:
    """
    取 more-itertools 的 one，用 FakeLLM 跑一次 Pipeline(B1)。

    通过替换 core.pipeline.get_llm_client 为"调用即失败"，
    证明全程无真实 LLM/网络请求。
    """
    root = resolve_existing_project("more-itertools")
    assert root is not None, "未找到 more-itertools 本地源码，请先运行 full 构建"
    candidate = get_candidate("more-itertools")
    entries = scan_project(
        root,
        project="more-itertools",
        domain=candidate.domain,
        version=candidate.expected_version,
        sha256="",
        config=load_dataset_config(),
    )
    target = next(
        (entry for entry in entries if entry.method_name == "one"),
        None,
    )
    assert target is not None, "more-itertools 中未找到 one 方法"

    source_path = root / target.file
    target_code = _method_source(source_path, target)
    assert "def one(" in target_code
    test_code = (
        "import pytest\n\n"
        "def test_one_single():\n"
        "    assert one([1]) == 1\n\n"
        "def test_one_empty():\n"
        "    with pytest.raises(ValueError):\n"
        "        one([])\n\n"
        "def test_one_many():\n"
        "    with pytest.raises(ValueError):\n"
        "        one([1, 2])\n"
    )
    fake = FakeLLM({"one": test_code}, {"one": test_code})
    sample = SampleRecord(
        sample_id=f"{target.project}::{target.file}::{target.qualified_name}",
        project=target.project,
        commit=f"{target.source_version}+{target.source_sha256[:8]}",
        file=target.file,
        method_name=target.method_name,
        loc=target.loc,
        cyclomatic_complexity=target.cyclomatic_complexity,
        complexity_level=target.complexity_level,
        function_type=target.function_type,
    )

    original_factory = pipeline_module.get_llm_client
    pipeline_module.get_llm_client = lambda *args, **kwargs: _raise_no_network()
    try:
        recorder = Recorder(tmp_root / "runs")
        run_id = recorder.build_run_id("B1", 42)
        result = Pipeline(
            target_code=target_code,
            sample=sample,
            config_name="B1",
            seed=42,
            recorder=recorder,
            llm_client=fake,
            run_id=run_id,
            force=True,
        ).run()
    finally:
        pipeline_module.get_llm_client = original_factory

    assert result.status == "completed", f"status={result.status} reason={result.fail_reason}"
    assert result.rounds >= 1, "未产出轮次"
    metrics = result.final_metrics
    for key in (
        "statement_coverage",
        "branch_coverage",
        "executable_rate",
        "mutation_score",
        "hallucination_rate",
    ):
        value = float(metrics.get(key, 0.0))
        assert 0.0 <= value <= 1.0, f"{key}={value} 越界"
    assert int(metrics.get("token_cost", 0)) > 0, "Token 记账为 0"
    assert int(result.token_usage.get("total_tokens", 0)) > 0, "Token usage 为 0"

    rounds = recorder.load_round_records(run_id)
    assert rounds, "未落盘 RoundRecord"
    assert all(0.0 <= record.mutation_score <= 1.0 for record in rounds)
    run_files = list((recorder.get_run_dir(run_id) / "samples").glob("*.json"))
    assert run_files, "未落盘 RunRecord"
    payload = json.loads(run_files[0].read_text(encoding="utf-8"))
    assert payload.get("status") == "completed"

    assert fake.calls >= 1, "FakeLLM 未被调用"
    assert fake.base_url.startswith("fake://"), "疑似真实网络客户端"
    return (
        f"status={result.status}, rounds={result.rounds}, "
        f"SC={metrics['statement_coverage']:.2f}, BC={metrics['branch_coverage']:.2f}, "
        f"ER={metrics['executable_rate']:.2f}, MS={metrics['mutation_score']:.2f}, "
        f"TC={metrics['token_cost']}"
    )


def _raise_no_network():
    """占位：真实 LLM 工厂被调用时立即失败"""
    raise AssertionError("检测到真实 LLM 工厂调用，冒烟必须完全离线")


# ============================================================
# 6. 真实 eval_set_120.csv 校验
# ============================================================
def check_eval_set_120() -> str:
    """真实产物存在时：主选 120 行、分层 36/60/24、每项目 20"""
    path = PROJECT_ROOT / "outputs" / "dataset" / "eval_set_120.csv"
    if not path.exists():
        return "产物不存在，跳过（先运行 --mode full --target-size 120）"
    rows = read_eval_csv(path)
    primary = [row for row in rows if not row.is_backup]
    backup = [row for row in rows if row.is_backup]
    assert len(primary) == 120, f"主选行数异常: {len(primary)}"
    assert len(rows) == 138, f"主选+备用应为 138，实际 {len(rows)}"
    layer_counts = {layer: 0 for layer in LAYER_ORDER}
    for row in primary:
        layer_counts[normalize_level(row.complexity_level)] += 1
    assert layer_counts == {"简单": 36, "中等": 60, "复杂": 24}, f"分层异常: {layer_counts}"
    project_counts: dict[str, int] = {}
    for row in primary:
        project_counts[row.project] = project_counts.get(row.project, 0) + 1
    assert len(project_counts) == 6, f"项目数异常: {project_counts}"
    assert set(project_counts.values()) == {20}, f"项目分布异常: {project_counts}"
    return (
        f"主选 120 / 备用 {len(backup)}；分层={layer_counts}；"
        f"项目={project_counts}"
    )


# ============================================================
# 7. 主入口
#============================================================
def main() -> int:
    """运行全部检查并返回退出码（任一 FAIL 即非零）"""
    with tempfile.TemporaryDirectory(prefix="verify_phase4_") as tmp:
        tmp_root = Path(tmp)
        run_check("玩具项目方法提取", lambda: check_toy_scan(tmp_root))
        run_check("smoke 抽样与 CSV 字段", lambda: check_smoke_sampling(tmp_root))
        run_check("标注草案与 20% 复核", lambda: check_annotation_and_review(tmp_root))
        run_check("120/500 配额计算", check_quota_math)
        run_check("真实方法 Pipeline 冒烟（FakeLLM）", lambda: check_pipeline_smoke(tmp_root))
        run_check("真实 eval_set_120 校验", check_eval_set_120)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    print("\n" + "=" * 60)
    print(f"阶段四验证汇总: PASS={passed} FAIL={failed}")
    print("=" * 60)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
