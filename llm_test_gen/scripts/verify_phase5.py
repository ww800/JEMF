"""
阶段五离线验收脚本（步骤 48～54）
=====================================
全程离线：不调用真实 LLM、不联网。覆盖：

1. 缺陷注入四场景（空输入/极值/异常路径/浮点精度）AST 注入与校验，
   并验证与变异引擎不同源（极值场景为数值偏移而非运算符替换）；
2. DR / Precision / F1 计算口径（本地 pytest 子进程执行玩具代码）；
3. 受控缺陷集构建（玩具项目 + 合成评测集 CSV：分层抽样、产物落盘、成对加载）；
4. 多维样本筛选（limit / sample-ids / complexity / projects / include-backup）；
5. 汇总、统计检验、成本分析三脚本（构造假 RunRecord 写入临时 runs 目录，
   校验 wilcoxon 对已知分布的方向与 Cliff's δ）；
6. 若 outputs/dataset/eval_set_120.csv 存在：真实评测集 --limit 5 --dry-run 冒烟。

命令行:
    python -m scripts.verify_phase5
"""

from __future__ import annotations

import ast
import csv
import json
import sys
import tempfile
import traceback
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 强制离线，避免任何意外网络访问
import os

os.environ.setdefault("DATASET_OFFLINE", "true")

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} {detail}")


# ============================================================
# 1. 缺陷注入（步骤 48）
# ============================================================
TOY_GUARD = '''def dedup(items):
    """空输入守卫示例"""
    if items is None:
        return []
    return sorted(set(items))
'''

TOY_BOUNDARY = '''def clamp(x, n):
    """极值边界示例"""
    if x < n:
        return x
    return n
'''

TOY_RAISE = '''def divide(a, b):
    """异常路径示例"""
    if b == 0:
        raise ValueError("除数不能为零")
    return a / b
'''

TOY_ROUND = '''def average(a, b):
    """浮点精度示例"""
    return round((a + b) / 2, 2)
'''


def verify_defect_injector() -> None:
    print("\n== 步骤 48a：缺陷注入四场景 ==")
    from modules.defect_injector import DefectInjector

    injector = DefectInjector(seed=42)

    result = injector.inject(TOY_GUARD, scenario="null_input", defect_id="T1")
    ok = (
        result is not None
        and result.record.validated
        and result.record.defect_type == "guard_branch_removal"
        and "items is None" in result.record.diff
        and ast.parse(result.defective_source) is not None
    )
    check("空输入：守卫分支整支删除并通过语法校验", ok,
          f"got {result.record.defect_type if result else None}")

    result = injector.inject(TOY_BOUNDARY, scenario="extreme_value", defect_id="T2")
    ok = (
        result is not None
        and result.record.defect_type == "boundary_shift"
        and "n - 1" in result.defective_source  # 数值偏移
        and "<" in result.defective_source
        and "<=" not in result.defective_source  # 运算符未被替换（与 mutator ROR 不同源）
        and ast.parse(result.defective_source) is not None
    )
    check("极值：比较边界数值偏移（运算符不变，与变异引擎不同源）", ok,
          f"got {result.defective_source if result else None}")

    result = injector.inject(TOY_RAISE, scenario="exception_path", defect_id="T3")
    ok = (
        result is not None
        and result.record.defect_type == "raise_deletion"
        and "raise" not in result.defective_source
        and ast.parse(result.defective_source) is not None
    )
    check("异常路径：raise 删除并通过语法校验", ok,
          f"got {result.defective_source if result else None}")

    result = injector.inject(TOY_ROUND, scenario="float_precision", defect_id="T4")
    ok = (
        result is not None
        and result.record.defect_type == "rounding_removal"
        and "round(" not in result.defective_source
        and ast.parse(result.defective_source) is not None
    )
    check("浮点精度：round 去包装并通过语法校验", ok,
          f"got {result.defective_source if result else None}")

    # 注入开关：场景白名单生效，不做无脑全注入
    limited = DefectInjector(scenarios=["null_input"], seed=42)
    check("场景开关：未启用场景拒绝注入",
          limited.inject(TOY_RAISE, scenario="exception_path") is None)
    check("无候选场景返回 None（不伪造缺陷）",
          injector.inject(TOY_ROUND, scenario="null_input") is None)
    try:
        DefectInjector(scenarios=["no_such_scenario"])
        check("未知场景抛出 ValueError", False)
    except ValueError:
        check("未知场景抛出 ValueError", True)


def verify_defect_evaluator() -> None:
    print("\n== 步骤 48b：DR / Precision / F1 口径 ==")
    from modules.defect_evaluator import evaluate_defect_detection
    from modules.defect_injector import DefectInjector

    injector = DefectInjector(seed=42)
    injected = injector.inject(TOY_RAISE, scenario="exception_path", defect_id="D1")
    defective = injected.defective_source
    suite_detect = (
        "def test_divide_zero():\n"
        "    try:\n"
        "        divide(1, 0)\n"
        "        assert False, '应抛出 ValueError'\n"
        "    except ValueError:\n"
        "        pass\n"
    )
    summary = evaluate_defect_detection(
        suite_detect, [("D1", TOY_RAISE, defective)]
    )
    check("检出：缺陷版本测试失败、原始版本通过 → DR=1, P=1, F1=1",
          summary.total == 1 and summary.detected == 1
          and summary.false_positives == 0
          and abs(summary.detection_rate - 1.0) < 1e-9
          and abs(summary.precision - 1.0) < 1e-9
          and abs(summary.f1 - 1.0) < 1e-9,
          f"got {summary}")

    # 同一套件在原始版本也失败 → 记误报，Precision 下降
    suite_unstable = (
        "def test_wrong():\n"
        "    assert divide(1, 2) == 999\n"
    )
    summary = evaluate_defect_detection(
        suite_unstable, [("D1", TOY_RAISE, defective)]
    )
    check("误报：套件在原始版本失败 → Precision=检出/(检出+误报)=1/2",
          summary.detected == 1 and summary.false_positives == 1
          and abs(summary.precision - 0.5) < 1e-9,
          f"got precision={summary.precision}")


# ============================================================
# 2. 受控缺陷集构建（步骤 48c）
# ============================================================
def _write_synthetic_eval_csv(path: Path, rows: list[dict]) -> None:
    from modules.dataset_builder import EVAL_FIELDS

    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=EVAL_FIELDS)
        writer.writeheader()
        for row in rows:
            full = {field: "" for field in EVAL_FIELDS}
            full.update(row)
            full["is_backup"] = "true" if row.get("is_backup") else "false"
            writer.writerow(full)


def verify_build_defect_set(tmp: Path) -> None:
    print("\n== 步骤 48c：受控缺陷集构建（玩具项目 + 合成评测集） ==")
    from config.dataset import load_dataset_config
    from scripts import build_defect_set as bds
    from scripts.build_dataset import create_toy_project

    # 玩具项目放到临时 data/projects/toy-lib-0.1.0，替换数据集配置单例
    projects_root = tmp / "data" / "projects"
    create_toy_project(projects_root / "toy-lib-0.1.0")
    toy_config = load_dataset_config({"project_root": projects_root})
    original_getter = bds.get_dataset_config
    bds.get_dataset_config = lambda: toy_config
    try:
        eval_csv = tmp / "toy_eval.csv"
        _write_synthetic_eval_csv(
            eval_csv,
            [
                {"sample_id": "toy-lib::arithmetic.add", "project": "toy-lib",
                 "file": "toy_lib/arithmetic.py", "method_name": "add",
                 "loc": 3, "cyclomatic_complexity": 1, "complexity_level": "简单",
                 "source_version": "0.1.0"},
                {"sample_id": "toy-lib::counter.Counter.increment", "project": "toy-lib",
                 "file": "toy_lib/counter.py", "class_name": "Counter",
                 "method_name": "increment",
                 "loc": 3, "cyclomatic_complexity": 1, "complexity_level": "简单",
                 "source_version": "0.1.0"},
                {"sample_id": "toy-lib::arithmetic.classify", "project": "toy-lib",
                 "file": "toy_lib/arithmetic.py", "method_name": "classify",
                 "loc": 10, "cyclomatic_complexity": 5, "complexity_level": "中等",
                 "source_version": "0.1.0"},
                {"sample_id": "toy-lib::arithmetic.classify#2", "project": "toy-lib",
                 "file": "toy_lib/arithmetic.py", "method_name": "classify",
                 "loc": 10, "cyclomatic_complexity": 5, "complexity_level": "中等",
                 "source_version": "0.1.0"},
                {"sample_id": "toy-lib::arithmetic.divide", "project": "toy-lib",
                 "file": "toy_lib/arithmetic.py", "method_name": "divide",
                 "loc": 5, "cyclomatic_complexity": 2, "complexity_level": "复杂",
                 "source_version": "0.1.0"},
                {"sample_id": "toy-lib::arithmetic.divide#backup", "project": "toy-lib",
                 "file": "toy_lib/arithmetic.py", "method_name": "divide",
                 "loc": 5, "cyclomatic_complexity": 2, "complexity_level": "复杂",
                 "source_version": "0.1.0", "is_backup": True},
            ],
        )
        output_dir = tmp / "defects"
        summary = bds.build_defect_set(
            size=4, seed=42, scenarios=["null_input", "extreme_value",
                                        "exception_path", "float_precision"],
            eval_csv=eval_csv, output_dir=output_dir,
        )
        # 玩具项目 5 个主选样本：classify×2 / divide 可注入，add / increment 无候选
        check("分层轮询遍历：注满可注入的 3 个，备用样本不进入缺陷集",
              summary["injected"] == 3 and summary["skipped"] == 2
              and summary["examined"] == 5,
              f"got {summary}")
        manifest = json.loads((output_dir / "defects_manifest.json").read_text(encoding="utf-8"))
        check("manifest 含缺陷清单与跳过原因",
              manifest["injected_count"] == 3 and manifest["skipped_count"] == 2
              and manifest["injected_count"] + manifest["skipped_count"]
              == manifest["examined_count"],
              f"injected={manifest['injected_count']} skipped={manifest['skipped_count']}")

        scenarios = {entry["scenario"] for entry in manifest["defects"]}
        check("场景-方法特征匹配命中（divide→异常路径 / classify→极值）",
              "exception_path" in scenarios and "extreme_value" in scenarios,
              f"got {scenarios}")

        entry = manifest["defects"][0]
        orig_path = Path(entry["original_context_file"])
        defect_path = Path(entry["defect_file"])
        check("缺陷版本与原始版本成对存在且均可解析",
              orig_path.is_file() and defect_path.is_file()
              and ast.parse(orig_path.read_text(encoding="utf-8")) is not None
              and ast.parse(defect_path.read_text(encoding="utf-8")) is not None)
        check("manifest 含 diff / 注入点 / 成对原始文件路径",
              entry["diff"] and entry["lineno"] > 0
              and Path(entry["original_source_file"]).is_file())

        with (output_dir / "review_checklist.csv").open("r", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        check("人工确认表生成（含空 confirmed 列）",
              len(rows) == manifest["injected_count"]
              and set(rows[0]) >= {"sample_id", "defect_type", "diff", "confirmed"}
              and all(row["confirmed"] == "" for row in rows))

        # 成对加载 + DR 计算闭环：divide 缺陷版本应被检出
        from modules.defect_evaluator import evaluate_defect_detection

        divide_entry = next(
            item for item in manifest["defects"] if item["scenario"] == "exception_path"
        )
        pair = (
            divide_entry["defect_id"],
            Path(divide_entry["original_context_file"]).read_text(encoding="utf-8"),
            Path(divide_entry["defect_file"]).read_text(encoding="utf-8"),
        )
        suite = (
            "def test_divide_zero():\n"
            "    try:\n"
            "        divide(1, 0)\n"
            "        assert False\n"
            "    except ValueError:\n"
            "        pass\n"
        )
        dr_summary = evaluate_defect_detection(suite, [pair])
        check("成对加载 + DR 计算闭环（检出率 1.0）",
              abs(dr_summary.detection_rate - 1.0) < 1e-9,
              f"got DR={dr_summary.detection_rate}")
    finally:
        bds.get_dataset_config = original_getter


# ============================================================
# 3. 多维样本筛选（步骤 49）
# ============================================================
def _make_args(extra: list[str]) -> "object":
    from scripts.run_experiment import build_parser

    return build_parser().parse_args(["--config", "B1", "--seed", "42", *extra])


def verify_sample_filters(tmp: Path) -> None:
    print("\n== 步骤 49：多维样本筛选 ==")
    from scripts.run_experiment import load_tasks

    csv_path = tmp / "samples.csv"
    _write_synthetic_eval_csv(
        csv_path,
        [
            {"sample_id": "s1", "project": "alpha", "file": "pkg/a.py",
             "method_name": "m1", "loc": 5, "cyclomatic_complexity": 2,
             "complexity_level": "简单"},
            {"sample_id": "s2", "project": "alpha", "file": "pkg/b.py",
             "method_name": "m2", "loc": 12, "cyclomatic_complexity": 6,
             "complexity_level": "中等"},
            {"sample_id": "s3", "project": "beta", "file": "pkg/c.py",
             "method_name": "m3", "loc": 30, "cyclomatic_complexity": 12,
             "complexity_level": "复杂"},
            {"sample_id": "s4", "project": "beta", "file": "pkg/d.py",
             "method_name": "m4", "loc": 8, "cyclomatic_complexity": 3,
             "complexity_level": "简单"},
            {"sample_id": "s5", "project": "gamma", "file": "pkg/e.py",
             "method_name": "m5", "loc": 20, "cyclomatic_complexity": 8,
             "complexity_level": "中等"},
            {"sample_id": "s6-backup", "project": "alpha", "file": "pkg/f.py",
             "method_name": "m6", "loc": 6, "cyclomatic_complexity": 2,
             "complexity_level": "简单", "is_backup": True},
        ],
    )
    base = ["--samples", str(csv_path)]

    tasks = load_tasks(_make_args(base))
    check("默认只跑主选（备用排除）", [t.sample_id for t in tasks] ==
          ["s1", "s2", "s3", "s4", "s5"], f"got {[t.sample_id for t in tasks]}")

    tasks = load_tasks(_make_args([*base, "--include-backup"]))
    check("--include-backup 放行备用样本", len(tasks) == 6, f"got {len(tasks)}")

    tasks = load_tasks(_make_args([*base, "--limit", "2"]))
    check("--limit 取筛选后前 N 个",
          [t.sample_id for t in tasks] == ["s1", "s2"],
          f"got {[t.sample_id for t in tasks]}")

    tasks = load_tasks(_make_args([*base, "--sample-ids", "s2,s6-backup"]))
    check("--sample-ids 最高优先级（即使备用也命中）",
          [t.sample_id for t in tasks] == ["s2", "s6-backup"],
          f"got {[t.sample_id for t in tasks]}")

    tasks = load_tasks(_make_args([*base, "--complexity", "simple"]))
    check("--complexity simple 只留简单层",
          [t.sample_id for t in tasks] == ["s1", "s4"],
          f"got {[t.sample_id for t in tasks]}")

    tasks = load_tasks(_make_args([*base, "--complexity", "simple,complex"]))
    check("--complexity 可逗号组合",
          [t.sample_id for t in tasks] == ["s1", "s3", "s4"],
          f"got {[t.sample_id for t in tasks]}")

    tasks = load_tasks(_make_args([*base, "--projects", "beta"]))
    check("--projects 按项目过滤",
          [t.sample_id for t in tasks] == ["s3", "s4"],
          f"got {[t.sample_id for t in tasks]}")

    tasks = load_tasks(_make_args([*base, "--limit", "2", "--complexity", "simple"]))
    check("组合筛选：complexity 后再 limit",
          [t.sample_id for t in tasks] == ["s1", "s4"],
          f"got {[t.sample_id for t in tasks]}")


def verify_manifest_writer(tmp: Path) -> None:
    print("\n== 步骤 49b：运行 manifest 落盘 ==")
    from config.experiment import load_experiment_config
    from scripts import run_experiment as rx

    exp_dir = tmp / "experiments"
    original_loader = rx.load_experiment_config
    rx.load_experiment_config = lambda: load_experiment_config(
        {"experiments_dir": exp_dir}
    )
    try:
        args = _make_args(["--samples", "outputs/dataset/eval_set_120.csv",
                           "--limit", "5", "--projects", "sqlparse"])
        from config.profiles import get_profile

        path = rx.write_run_manifest(
            "20261108_B1_42", "B1", 42, get_profile("B1"), [], args,
            "2026-11-08T12:00:00",
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        check("manifest 写入 outputs/experiments/<run_id>/manifest.json",
              path.name == "manifest.json" and path.parent.name == "20261108_B1_42"
              and path.parent.parent == exp_dir)
        check("manifest 含 config/seed/样本数/筛选条件/开始时间",
              payload["config"] == "B1" and payload["seed"] == 42
              and payload["sample_count"] == 0
              and payload["filters"]["limit"] == 5
              and payload["filters"]["projects"] == ["sqlparse"]
              and payload["filters"]["include_backup"] is False
              and payload["started_at"] == "2026-11-08T12:00:00")
        check("manifest 模型名来自 settings（B1 为 llm 源，允许为空占位）",
              "model_name" in payload)
    finally:
        rx.load_experiment_config = original_loader


# ============================================================
# 4. 汇总 / 统计检验 / 成本分析（步骤 50～54，构造假记录）
# ============================================================
def _seed_fake_runs(runs_dir: Path) -> None:
    """写入 3 配置 × 6 样本 × 3 种子的假 RunRecord（B8 > B7 > B1 严格递增）"""
    from core.recorder import Recorder
    from models.record import RunRecord, SampleRecord

    ms_table = {
        "B1": [0.30, 0.40, 0.35, 0.45, 0.25, 0.30],
        "B7": [0.60, 0.65, 0.55, 0.70, 0.50, 0.60],
        "B8": [0.90, 0.80, 0.85, 0.95, 0.70, 0.75],
    }
    tc = {"B1": 1000, "B7": 2000, "B8": 3000}
    locs = [5, 12, 30, 8, 15, 40]
    ccs = [3, 6, 12, 4, 15, 20]
    seeds = [42, 2024, 2025]

    recorder = Recorder(runs_dir=runs_dir)
    for config in ("B1", "B7", "B8"):
        for seed in seeds:
            run_id = f"20261108_{config}_{seed}"
            for idx, sample_id in enumerate([f"s{i}" for i in range(1, 7)]):
                failed = config == "B1" and sample_id == "s6" and seed == 42
                sample = SampleRecord(
                    sample_id=sample_id, project="fake", file=f"pkg/{sample_id}.py",
                    method_name="m", loc=locs[idx], cyclomatic_complexity=ccs[idx],
                )
                metrics = {
                    "seed": seed,
                    "rounds": 2,
                    "statement_coverage": ms_table[config][idx] + 0.05,
                    "branch_coverage": ms_table[config][idx],
                    "executable_rate": 0.9 if not failed else 0.0,
                    "mutation_score": ms_table[config][idx] if not failed else 0.0,
                    "hallucination_rate": 0.1,
                    "token_cost": tc[config],
                    "status": "failed" if failed else "completed",
                    "fail_reason": "pytest timeout expired" if failed else "",
                }
                record = RunRecord(
                    run_id=run_id, sample=sample, config_name=config,
                    rounds=[], final_metrics=metrics,
                    started_at="2026-11-08T12:00:00",
                    finished_at="2026-11-08T12:01:00",
                    status="failed" if failed else "completed",
                    prompt_mode="t", model_name="fake",
                )
                recorder.save_run_record(record, filename=f"samples/{sample_id}.json")


def verify_reports(tmp: Path) -> None:
    print("\n== 步骤 50～54：汇总 / 统计检验 / 成本分析（假记录） ==")
    runs_dir = tmp / "runs"
    reports_dir = tmp / "reports"
    _seed_fake_runs(runs_dir)

    from scripts.aggregate_results import classify_fail_reason, run_aggregation
    from scripts.cost_analysis import run_cost_analysis
    from scripts.statistical_tests import run_tests

    check("失败归因分类：timeout / budget / generation / persistent / other",
          classify_fail_reason("pytest timeout expired") == "timeout"
          and classify_fail_reason("token budget exhausted") == "budget_exhausted"
          and classify_fail_reason("empty_llm_response") == "generation_failed"
          and classify_fail_reason("执行持续失败") == "persistent_failure"
          and classify_fail_reason("FileNotFoundError") == "other")

    summary = run_aggregation(runs_dir, reports_dir, configs=["B1", "B7", "B8"],
                              seeds=[42, 2024, 2025])
    check("汇总读取 54 条记录（3 配置 × 6 样本 × 3 种子）",
          summary["rows"] == 54, f"got {summary['rows']}")

    with (reports_dir / "summary_all.csv").open("r", encoding="utf-8") as handle:
        rows = {row["config"]: row for row in csv.DictReader(handle)}
    check("summary_all：B8 的 MS 均值高于 B1",
          float(rows["B8"]["MS_mean"]) > float(rows["B1"]["MS_mean"]))
    check("summary_all：B1 成功率 = 17/18（1 条失败）",
          abs(float(rows["B1"]["success_rate"]) - 17 / 18) < 1e-3,
          f"got {rows['B1']['success_rate']}")

    with (reports_dir / "summary_success.csv").open("r", encoding="utf-8") as handle:
        rows = {row["config"]: row for row in csv.DictReader(handle)}
    check("summary_success：成功样本口径下 B1 n_runs=17",
          int(rows["B1"]["n_runs"]) == 17, f"got {rows['B1']['n_runs']}")

    with (reports_dir / "failure_attribution.csv").open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    timeout_row = next(
        (row for row in rows if row["config"] == "B1"
         and row["fail_category"] == "timeout"), None
    )
    check("failure_attribution：B1 timeout 计数 1 且占比 1.0",
          timeout_row is not None and int(timeout_row["count"]) == 1
          and abs(float(timeout_row["ratio_of_failures"]) - 1.0) < 1e-9,
          f"got {timeout_row}")

    with (reports_dir / "group_by_loc.csv").open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    groups = {row["group"] for row in rows}
    b8_small = next(row for row in rows
                    if row["config"] == "B8" and row["group"] == "小")
    b8_small_gain = float(b8_small["MS_gain_vs_B7"])
    check("group_by_loc：小/中/大分组齐全且 B8 相对 B7 增益为正",
          groups == {"小", "中", "大"} and b8_small_gain > 0,
          f"groups={groups} gain={b8_small_gain}")

    with (reports_dir / "group_by_cc.csv").open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    check("group_by_cc：<=5 / 5-10 / >10 分组齐全",
          {row["group"] for row in rows} == {"<=5", "5-10", ">10"},
          f"got {sorted({row['group'] for row in rows})}")

    sig_csv = reports_dir / "significance.csv"
    stat = run_tests(runs_dir, sig_csv, configs=["B1", "B7", "B8"],
                     seeds=[42, 2024, 2025])
    # ER 在两组均恒定 0.9 → 差值全 0，应如实 skipped（不伪造 p 值）
    check("统计检验：对照为 B1/B7（B4 人工上界已排除），ER 方差为 0 如实 skipped",
          stat["comparisons"] == 2 and stat["tests"] == 8 and stat["skipped"] == 2,
          f"got {stat}")
    with sig_csv.open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    er_rows = [row for row in rows if row["metric"] == "ER"]
    check("skipped 行记录原因（all zero differences）",
          all(row["significant"] == "skipped" and "zero" in row["note"]
              for row in er_rows),
          f"got {er_rows}")
    b8_vs_b1_ms = next(row for row in rows
                       if row["comparison"] == "B8 vs B1" and row["metric"] == "MS")
    check("Wilcoxon 方向正确：B8 严格优于 B1 → Cliff's δ=1 且 p=0.03125（n=6 全同号）",
          float(b8_vs_b1_ms["cliffs_delta"]) == 1.0
          and abs(float(b8_vs_b1_ms["p_value"]) - 0.03125) < 1e-6,
          f"got δ={b8_vs_b1_ms['cliffs_delta']} p={b8_vs_b1_ms['p_value']}")
    # 6 项有效检验全为 p=0.03125：Holm 校正后最小 p×6=0.1875 > 0.05
    # （n=6 时单侧最小 p 即 0.03125，本检查验证校正数学而非显著性本身）
    check("Holm-Bonferroni 校正数学正确：p_adj = min(1, p × 6) = 0.1875",
          abs(float(b8_vs_b1_ms["p_adjusted"]) - 0.1875) < 1e-6
          and float(b8_vs_b1_ms["p_adjusted"]) >= float(b8_vs_b1_ms["p_value"]),
          f"adj={b8_vs_b1_ms['p_adjusted']}")

    cost_csv = reports_dir / "cost_analysis.csv"
    cost = run_cost_analysis(runs_dir, cost_csv, configs=["B1", "B7", "B8"],
                             seeds=[42, 2024, 2025])
    with cost_csv.open("r", encoding="utf-8") as handle:
        rows = {row["config"]: row for row in csv.DictReader(handle)}
    check("成本分析：B8 相对 B1 的 TC 倍数 = 3.0",
          float(rows["B8"]["TC_multiple_vs_B1"]) == 3.0,
          f"got {rows['B8']['TC_multiple_vs_B1']}")
    check("成本分析：B8 每提升 1pp MS 所需 token = 3000/82.5 ≈ 36.36",
          abs(float(rows["B8"]["token_per_ms_point"]) - 36.36) < 0.01,
          f"got {rows['B8']['token_per_ms_point']}")
    check("幻觉过滤节约率 ρ：无记录时如实标记 unavailable",
          rows["B8"]["rho_savings_rate"] == "unavailable"
          and "unavailable" in cost["rho_status"],
          f"got {rows['B8']['rho_savings_rate']}")


# ============================================================
# 5. 真实评测集 dry-run 冒烟（数据存在时）
# ============================================================
def verify_real_eval_csv() -> None:
    print("\n== 步骤 49c：真实评测集 --limit 5 --dry-run 冒烟 ==")
    eval_csv = PROJECT_ROOT / "outputs" / "dataset" / "eval_set_120.csv"
    if not eval_csv.exists():
        print("  [SKIP] eval_set_120.csv 不存在，跳过真实筛选校验")
        return
    from scripts.run_experiment import main as run_main

    code = run_main(["--config", "B1", "--seed", "42", "--limit", "5", "--dry-run"])
    check("--limit 5 --dry-run 正常退出（exit 0）", code == 0, f"got {code}")


def main() -> int:
    print("=" * 60)
    print("阶段五离线验收（步骤 48～54，无 LLM / 无网络）")
    print("=" * 60)
    try:
        verify_defect_injector()
        verify_defect_evaluator()
        with tempfile.TemporaryDirectory(prefix="phase5_verify_") as tmpdir:
            tmp = Path(tmpdir)
            verify_build_defect_set(tmp)
            verify_sample_filters(tmp)
            verify_manifest_writer(tmp)
            verify_reports(tmp)
        verify_real_eval_csv()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("\n验收脚本自身异常中断")
        return 1

    print("\n" + "=" * 60)
    print(f"验收结果: {PASSED} PASS, {FAILED} FAIL")
    print("=" * 60)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
