"""
阶段六离线验收脚本（步骤 56～59）
=====================================
全程离线：不调用真实 LLM、不联网。覆盖：

1. 消融配置校验（步骤 56/57）：
   - B9 的 enable_filter=False、其余开关与 B8 一致；
   - B10 的 enable_joint_selection=False、其余与 B8 一致；
   - B9/B10 的 primary_comparison=False；
   - get_profile("B9"/"B10") 不抛错；
   - statistical_tests.primary_baselines() 自动排除 B9/B10。

2. 贡献分解（步骤 58）：
   构造假记录（B7/B8/B9/B10 各若干 SampleRecord 写入临时 runs 目录，
   B8 MS 最高、B9/B10 介于 B7 和 B8 之间），跑 contribution_decomp，
   断言 hf_contrib + selection_contrib + routing_contrib ≈ total_gain（容差 1e-6），
   且百分比之和≈100%。

3. α 敏感性（步骤 59）：
   验证 run_sensitivity.parse_alphas 生成 {0.2, 0.3, 0.4, 0.5, 0.6}，
   并验证 --dry-run 正常输出 α 列表与样本数。

4. 调度规则敏感性：
   验证 monkeypatch HARD_ERROR_CODES 后路由变化：
   - 默认集合下，含 SyntaxError 的结果走 R1 execution；
   - 清空硬错误集合后，同样输入走 R4 none。

命令行:
    python -m scripts.verify_phase6
"""

from __future__ import annotations

import csv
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
# 1. 消融配置校验（步骤 56/57）
# ============================================================
def verify_ablation_profiles() -> None:
    print("\n== 步骤 56/57：消融配置 B9/B10 校验 ==")
    from config.profiles import get_profile, list_profiles
    from scripts.statistical_tests import primary_baselines

    b8 = get_profile("B8")
    b9 = get_profile("B9")
    b10 = get_profile("B10")

    # B9 = JEMF w/o HF：仅 enable_filter=False
    check("B9 enable_filter=False", b9.enable_filter is False, f"got {b9.enable_filter}")
    check("B9 其余开关与 B8 一致（routing/exec/mutation/h2）",
          b9.enable_routing == b8.enable_routing
          and b9.enable_execution_feedback == b8.enable_execution_feedback
          and b9.enable_mutation_feedback == b8.enable_mutation_feedback
          and b9.enable_joint_selection == b8.enable_joint_selection
          and b9.h2_flag_feedback == b8.h2_flag_feedback,
          f"got routing={b9.enable_routing} exec={b9.enable_execution_feedback} "
          f"mut={b9.enable_mutation_feedback} sel={b9.enable_joint_selection} "
          f"h2={b9.h2_flag_feedback}")
    check("B9 max_total_rounds=8", b9.max_total_rounds == 8, f"got {b9.max_total_rounds}")
    check("B9 mutation_feedback_mode=extended",
          b9.mutation_feedback_mode == "extended",
          f"got {b9.mutation_feedback_mode}")
    check("B9 display_name='JEMF w/o HF'",
          b9.display_name == "JEMF w/o HF",
          f"got {b9.display_name}")
    check("B9 primary_comparison=False",
          b9.primary_comparison is False,
          f"got {b9.primary_comparison}")

    # B10 = JEMF w/o Selection：仅 enable_joint_selection=False
    check("B10 enable_joint_selection=False",
          b10.enable_joint_selection is False,
          f"got {b10.enable_joint_selection}")
    check("B10 其余开关与 B8 一致（filter/routing/exec/mutation/h2）",
          b10.enable_filter == b8.enable_filter
          and b10.enable_routing == b8.enable_routing
          and b10.enable_execution_feedback == b8.enable_execution_feedback
          and b10.enable_mutation_feedback == b8.enable_mutation_feedback
          and b10.h2_flag_feedback == b8.h2_flag_feedback,
          f"got filter={b10.enable_filter} routing={b10.enable_routing} "
          f"exec={b10.enable_execution_feedback} mut={b10.enable_mutation_feedback} "
          f"h2={b10.h2_flag_feedback}")
    check("B10 max_total_rounds=8", b10.max_total_rounds == 8, f"got {b10.max_total_rounds}")
    check("B10 display_name='JEMF w/o Selection'",
          b10.display_name == "JEMF w/o Selection",
          f"got {b10.display_name}")
    check("B10 primary_comparison=False",
          b10.primary_comparison is False,
          f"got {b10.primary_comparison}")

    # get_profile 不抛错
    try:
        get_profile("B9")
        get_profile("B10")
        check("get_profile('B9'/'B10') 不抛错", True)
    except Exception as exc:  # noqa: BLE001
        check("get_profile('B9'/'B10') 不抛错", False, str(exc))

    # list_profiles 包含 B9/B10
    check("list_profiles() 包含 B9、B10",
          "B9" in list_profiles() and "B10" in list_profiles(),
          f"got {list_profiles()}")

    # statistical_tests.primary_baselines 自动排除 B9/B10
    baselines = primary_baselines()
    check("primary_baselines() 排除 B9/B10",
          "B9" not in baselines and "B10" not in baselines,
          f"got {baselines}")


# ============================================================
# 2. 贡献分解（步骤 58，构造假记录）
# ============================================================
def _seed_fake_runs(runs_dir: Path) -> None:
    """
    写入 B7/B8/B9/B10 × 6 样本 × 3 种子的假 RunRecord。
    MS 排序：B8(0.90) > B9(0.80) > B10(0.75) > B7(0.60)
    即：B8 关 HF(B9) 降 0.10；B8 关筛选(B10) 降 0.15；B7 比 B8 低 0.30。
    """
    from core.recorder import Recorder
    from models.record import RunRecord, SampleRecord

    ms_table = {
        "B7": [0.60, 0.62, 0.58, 0.65, 0.55, 0.60],
        "B8": [0.90, 0.88, 0.92, 0.85, 0.95, 0.90],
        "B9": [0.80, 0.78, 0.82, 0.75, 0.85, 0.80],   # B8 w/o HF
        "B10": [0.75, 0.73, 0.77, 0.70, 0.80, 0.75],  # B8 w/o Selection
    }
    tc_table = {"B7": 2000, "B8": 3000, "B9": 3200, "B10": 2800}
    num_tests_table = {"B7": 5, "B8": 8, "B9": 9, "B10": 12}
    seeds = [42, 2024, 2025]

    recorder = Recorder(runs_dir=runs_dir)
    for config in ("B7", "B8", "B9", "B10"):
        for seed in seeds:
            run_id = f"20261108_{config}_{seed}"
            for idx, sample_id in enumerate([f"s{i}" for i in range(1, 7)]):
                sample = SampleRecord(
                    sample_id=sample_id, project="fake",
                    file=f"pkg/{sample_id}.py", method_name="m",
                    loc=10, cyclomatic_complexity=3,
                )
                ms = ms_table[config][idx]
                nt = num_tests_table[config]
                metrics = {
                    "seed": seed,
                    "rounds": 2,
                    "statement_coverage": ms + 0.05,
                    "branch_coverage": ms,
                    "executable_rate": 0.9,
                    "mutation_score": ms,
                    "hallucination_rate": 0.1,
                    "token_cost": tc_table[config],
                    "total": nt,
                    "passed_count": nt,
                    "failed_count": 0,
                    "errors_count": 0,
                    "xfailed_count": 0,
                    "status": "completed",
                    "fail_reason": "",
                }
                record = RunRecord(
                    run_id=run_id, sample=sample, config_name=config,
                    rounds=[], final_metrics=metrics,
                    started_at="2026-11-08T12:00:00",
                    finished_at="2026-11-08T12:01:00",
                    status="completed",
                    prompt_mode="zero_shot", model_name="fake",
                )
                recorder.save_run_record(record, filename=f"samples/{sample_id}.json")


def verify_contribution_decomposition(tmp: Path) -> None:
    print("\n== 步骤 58：贡献分解（假记录） ==")
    runs_dir = tmp / "runs"
    output_csv = tmp / "contribution_decomposition.csv"
    _seed_fake_runs(runs_dir)

    from scripts.contribution_decomp import run_decomposition

    summary = run_decomposition(runs_dir, output_csv, seeds=[42, 2024, 2025])
    check("贡献分解读取 72 条成功记录（4 配置 × 6 样本 × 3 种子）",
          summary["rows"] == 72, f"got {summary['rows']}")

    with output_csv.open("r", encoding="utf-8") as handle:
        rows = {row["metric"]: row for row in csv.DictReader(handle)}

    # MS 分解校验
    ms = rows["MS"]
    b7_ms = float(ms["B7"])
    b8_ms = float(ms["B8"])
    b9_ms = float(ms["B9"])
    b10_ms = float(ms["B10"])
    total_gain = float(ms["total_gain"])
    hf = float(ms["hf_contrib"])
    sel = float(ms["selection_contrib"])
    routing = float(ms["routing_contrib"])

    check("MS：B8 > B9 > B10 > B7（单调性）",
          b8_ms > b9_ms > b10_ms > b7_ms,
          f"B8={b8_ms} B9={b9_ms} B10={b10_ms} B7={b7_ms}")
    check("MS：total_gain = B8 - B7",
          abs(total_gain - (b8_ms - b7_ms)) < 1e-6,
          f"total_gain={total_gain} expected={b8_ms - b7_ms}")
    check("MS：hf_contrib = B8 - B9",
          abs(hf - (b8_ms - b9_ms)) < 1e-6,
          f"hf={hf} expected={b8_ms - b9_ms}")
    check("MS：selection_contrib = B8 - B10",
          abs(sel - (b8_ms - b10_ms)) < 1e-6,
          f"sel={sel} expected={b8_ms - b10_ms}")
    check("MS：hf + sel + routing ≈ total_gain（容差 1e-6）",
          abs(hf + sel + routing - total_gain) < 1e-6,
          f"sum={hf + sel + routing} total={total_gain}")

    hf_pct = float(ms["hf_pct"])
    sel_pct = float(ms["selection_pct"])
    routing_pct = float(ms["routing_pct"])
    check("MS：百分比之和 ≈ 100%",
          abs(hf_pct + sel_pct + routing_pct - 100.0) < 0.01,
          f"sum={hf_pct + sel_pct + routing_pct}%")

    # TC 分解同样应满足守恒
    tc = rows["TC"]
    tc_total = float(tc["total_gain"])
    tc_hf = float(tc["hf_contrib"])
    tc_sel = float(tc["selection_contrib"])
    tc_routing = float(tc["routing_contrib"])
    check("TC：hf + sel + routing ≈ total_gain",
          abs(tc_hf + tc_sel + tc_routing - tc_total) < 1e-6,
          f"sum={tc_hf + tc_sel + tc_routing} total={tc_total}")

    # num_tests 分解同样应满足守恒
    nt = rows["num_tests"]
    nt_total = float(nt["total_gain"])
    nt_hf = float(nt["hf_contrib"])
    nt_sel = float(nt["selection_contrib"])
    nt_routing = float(nt["routing_contrib"])
    check("num_tests：hf + sel + routing ≈ total_gain",
          abs(nt_hf + nt_sel + nt_routing - nt_total) < 1e-6,
          f"sum={nt_hf + nt_sel + nt_routing} total={nt_total}")

    # 缺失数据处理：只写 B7/B8，不写 B9/B10，验证 NaN 与 note
    runs_dir2 = tmp / "runs_partial"
    _seed_partial_runs(runs_dir2)
    output_csv2 = tmp / "contrib_partial.csv"
    run_decomposition(runs_dir2, output_csv2, seeds=[42, 2024, 2025])
    with output_csv2.open("r", encoding="utf-8") as handle:
        partial_rows = {row["metric"]: row for row in csv.DictReader(handle)}
    ms_partial = partial_rows["MS"]
    check("B9 缺失时 hf_contrib 为空（NaN）",
          ms_partial["hf_contrib"] == "",
          f"got {ms_partial['hf_contrib']!r}")
    check("B10 缺失时 selection_contrib 为空（NaN）",
          ms_partial["selection_contrib"] == "",
          f"got {ms_partial['selection_contrib']!r}")
    check("缺失时 note 列说明原因",
          "B9" in ms_partial["note"] and "B10" in ms_partial["note"],
          f"got note={ms_partial['note']!r}")


def _seed_partial_runs(runs_dir: Path) -> None:
    """只写 B7/B8，不写 B9/B10（测试缺失数据处理）"""
    from core.recorder import Recorder
    from models.record import RunRecord, SampleRecord

    ms_table = {
        "B7": [0.60, 0.62, 0.58, 0.65, 0.55, 0.60],
        "B8": [0.90, 0.88, 0.92, 0.85, 0.95, 0.90],
    }
    seeds = [42, 2024, 2025]
    recorder = Recorder(runs_dir=runs_dir)
    for config in ("B7", "B8"):
        for seed in seeds:
            run_id = f"20261108_{config}_{seed}"
            for idx, sample_id in enumerate([f"s{i}" for i in range(1, 7)]):
                sample = SampleRecord(
                    sample_id=sample_id, project="fake",
                    file=f"pkg/{sample_id}.py", method_name="m",
                    loc=10, cyclomatic_complexity=3,
                )
                ms = ms_table[config][idx]
                metrics = {
                    "seed": seed, "rounds": 2,
                    "statement_coverage": ms + 0.05,
                    "branch_coverage": ms, "executable_rate": 0.9,
                    "mutation_score": ms, "hallucination_rate": 0.1,
                    "token_cost": 2000 if config == "B7" else 3000,
                    "total": 8, "passed_count": 8, "failed_count": 0,
                    "errors_count": 0, "xfailed_count": 0,
                    "status": "completed", "fail_reason": "",
                }
                record = RunRecord(
                    run_id=run_id, sample=sample, config_name=config,
                    rounds=[], final_metrics=metrics,
                    started_at="2026-11-08T12:00:00",
                    finished_at="2026-11-08T12:01:00",
                    status="completed",
                    prompt_mode="zero_shot", model_name="fake",
                )
                recorder.save_run_record(record, filename=f"samples/{sample_id}.json")


# ============================================================
# 3. α 敏感性（步骤 59）
# ============================================================
def verify_alpha_sensitivity() -> None:
    print("\n== 步骤 59：α 敏感性参数校验 ==")
    from scripts.run_sensitivity import parse_alphas, DEFAULT_ALPHAS

    alphas = parse_alphas(None)
    check("默认 α 列表 = {0.2, 0.3, 0.4, 0.5, 0.6}",
          alphas == list(DEFAULT_ALPHAS),
          f"got {alphas}")

    custom = parse_alphas("0.2,0.3,0.4,0.5,0.6")
    check("自定义 α 列表解析正确",
          custom == [0.2, 0.3, 0.4, 0.5, 0.6],
          f"got {custom}")

    try:
        parse_alphas("1.5")
        check("α 越界（>1）抛出 ValueError", False, "未抛出")
    except ValueError:
        check("α 越界（>1）抛出 ValueError", True)

    # dry-run 验证：用临时样本 CSV 跑 --dry-run
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, encoding="utf-8", newline=""
    ) as f:
        f.write("sample_id,project,file,method_name,loc,cyclomatic_complexity,complexity_level\n")
        f.write("s1,alpha,pkg/a.py,m1,5,2,简单\n")
        f.write("s2,alpha,pkg/b.py,m2,10,4,中等\n")
        tmp_csv = f.name

    try:
        from scripts.run_sensitivity import main as sens_main

        code = sens_main([
            "--samples", tmp_csv, "--limit", "2", "--dry-run",
        ])
        check("run_sensitivity --dry-run 正常退出（exit 0）",
              code == 0, f"got {code}")
    finally:
        Path(tmp_csv).unlink(missing_ok=True)


# ============================================================
# 4. 调度规则敏感性（monkeypatch HARD_ERROR_CODES）
# ============================================================
def verify_hard_error_monkeypatch() -> None:
    print("\n== 步骤 59：调度规则敏感性（HARD_ERROR_CODES monkeypatch） ==")
    from scripts.run_sensitivity import demonstrate_hard_error_monkeypatch

    # 默认集合：SyntaxError ∈ HARD_ERROR_CODES → R1 execution
    result = demonstrate_hard_error_monkeypatch(hard_error_codes=None)
    check("默认硬错误集合：SyntaxError → R1 execution",
          result["default_route"] == "execution" and result["default_rule"] == "R1",
          f"got route={result['default_route']} rule={result['default_rule']}")

    # 清空硬错误集合：SyntaxError 不再是硬错误 → R4 none
    check("清空硬错误集合后：同样输入 → R4 none",
          result["patched_route"] == "none" and result["patched_rule"] == "R4",
          f"got route={result['patched_route']} rule={result['patched_rule']}")

    check("monkeypatch 后路由确实变化",
          result["changed"] is True,
          f"got changed={result['changed']}")

    # 自定义集合：只保留 SyntaxError，验证仍走 R1
    result2 = demonstrate_hard_error_monkeypatch(hard_error_codes=["SyntaxError"])
    check("自定义集合含 SyntaxError → 仍走 R1 execution",
          result2["patched_route"] == "execution" and result2["patched_rule"] == "R1",
          f"got route={result2['patched_route']} rule={result2['patched_rule']}")

    # 自定义集合不含 SyntaxError → 走 R4
    result3 = demonstrate_hard_error_monkeypatch(hard_error_codes=["ImportError"])
    check("自定义集合不含 SyntaxError → 走 R4 none",
          result3["patched_route"] == "none" and result3["patched_rule"] == "R4",
          f"got route={result3['patched_route']} rule={result3['patched_rule']}")


# ============================================================
# 5. 主流程
# ============================================================
def main() -> int:
    print("=" * 60)
    print("阶段六离线验收（步骤 56～59，无 LLM / 无网络）")
    print("=" * 60)
    try:
        verify_ablation_profiles()
        with tempfile.TemporaryDirectory(prefix="phase6_verify_") as tmpdir:
            tmp = Path(tmpdir)
            verify_contribution_decomposition(tmp)
        verify_alpha_sensitivity()
        verify_hard_error_monkeypatch()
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
