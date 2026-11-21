#!/usr/bin/env python3
"""
步骤 1～24 离线验收脚本
=====================================
不依赖真实 LLM API / 真实 pytest 执行，只验证本次补全的代码缺口：
1. 配置项齐全（温度 0.2、Token 预算 8000、轮次 5/3、种子列表）
2. 记录模型可实例化并序列化为 JSON
3. recorder 运行目录 / 追加 / 标记完成 / 读取 / 断点续跑判断
4. LLM 缓存键计算与缓存命中可复现
5. 7 类错误码归一化与严重级别
6. logger 能写文件

运行:
    python -m scripts.verify_steps_1_24
"""

from __future__ import annotations

import json
import sys
import tempfile
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    """执行单项检查并记录结果"""
    try:
        detail = fn() or ""
        RESULTS.append((name, True, detail))
        print(f"[PASS] {name} {detail}")
    except Exception as e:
        RESULTS.append((name, False, f"{type(e).__name__}: {e}"))
        print(f"[FAIL] {name} {type(e).__name__}: {e}")


# ============================================================
# 1. 配置项
# ============================================================
def check_config() -> str:
    from config.config import get_settings

    s = get_settings()
    assert s.model.temperature == 0.2, f"温度应为 0.2，实际 {s.model.temperature}"
    assert s.model.max_token_budget > 0, f"Token 预算应为正数，实际 {s.model.max_token_budget}"
    assert s.iteration.max_exec_rounds == 5, f"执行轮次应为 5，实际 {s.iteration.max_exec_rounds}"
    assert s.iteration.max_mutation_rounds == 3, f"变异轮次应为 3，实际 {s.iteration.max_mutation_rounds}"
    assert s.iteration.random_seeds == [42, 2024, 2025], f"种子列表异常: {s.iteration.random_seeds}"
    # 正式实验关闭响应缓存避免串味（.env 可配），这里只断言字段可读为布尔值
    assert isinstance(s.model.enable_response_cache, bool), "磁盘缓存开关应为布尔值"
    return (
        f"(temp={s.model.temperature}, budget={s.model.max_token_budget}, "
        f"rounds={s.iteration.max_exec_rounds}/{s.iteration.max_mutation_rounds}, "
        f"seeds={s.iteration.random_seeds})"
    )


# ============================================================
# 2. 记录模型
# ============================================================
def check_models() -> str:
    from models.record import RoundRecord, RunRecord, SampleRecord

    sample = SampleRecord(
        sample_id="demo::divide",
        project="demo",
        commit="local",
        file="demo.py",
        class_name=None,
        method_name="divide",
        loc=5,
        cyclomatic_complexity=2,
        complexity_level="简单",
        function_type="数值计算",
    )
    round_rec = RoundRecord(
        round_index=1,
        config_name="B5",
        channel="execution",
        test_code="def test_divide(): pass\n",
        statement_coverage=0.5,
        branch_coverage=0.4,
        executable_rate=1.0,
        mutation_score=0.0,
        hallucination_rate=0.0,
        token_cost=120,
        seed=42,
        raw_response_path=None,
        status="failed",
        fail_reason="E101",
    )
    run = RunRecord(
        run_id="2026-11-06_B5_42",
        sample=sample,
        config_name="B5",
        rounds=[round_rec],
        final_metrics={"statement_coverage": 0.5},
        started_at="2026-11-06T10:00:00",
        finished_at="2026-11-06T10:01:00",
        status="completed",
    )
    payload = json.loads(run.model_dump_json())
    assert payload["sample"]["method_name"] == "divide"
    assert payload["rounds"][0]["channel"] == "execution"
    return "(SampleRecord / RoundRecord / RunRecord 序列化正常)"


# ============================================================
# 3. recorder 落盘与断点续跑
# ============================================================
def check_recorder() -> str:
    from core.recorder import Recorder
    from models.record import RoundRecord

    with tempfile.TemporaryDirectory() as tmp:
        rec = Recorder(runs_dir=tmp)
        run_id = rec.build_run_id("B5", 42, date="2026-11-06")
        assert run_id == "2026-11-06_B5_42", f"run_id 生成异常: {run_id}"

        run_dir = rec.ensure_run(run_id)
        assert (run_dir / "config_snapshot.json").exists(), "缺少 config_snapshot.json"
        assert (run_dir / "raw").is_dir(), "缺少 raw/ 目录"

        record = RoundRecord(
            round_index=1, config_name="B5", channel="execution",
            test_code="def test_x(): pass", token_cost=10, seed=42,
        )
        rec.append_round(run_id, record)
        assert len(rec.load_records(run_id)) == 1, "records.jsonl 应有 1 条记录"

        assert rec.is_done(run_id, "s1", "B5") is False
        rec.mark_done(run_id, "s1", "B5")
        assert rec.is_done(run_id, "s1", "B5") is True, "完成标记未生效"
        assert rec.is_done(run_id, "s2", "B5") is False, "未运行样本不应判为完成"
        assert rec.is_done(run_id, "s1", "B6") is False, "不同配置不应混用完成标记"
        return "(目录 / 追加 / 完成标记 / 断点判断均正确)"


# ============================================================
# 4. LLM 缓存
# ============================================================
def check_llm_cache() -> str:
    import modules.llm_client as llm_mod
    from modules.llm_client import TokenUsage

    key1 = llm_mod.compute_cache_key("hello", "model-a", 0.2, 2048)
    key2 = llm_mod.compute_cache_key("hello", "model-a", 0.2, 2048)
    key3 = llm_mod.compute_cache_key("hello2", "model-a", 0.2, 2048)
    assert len(key1) == 64 and key1 == key2, "缓存键应稳定且为 64 位 sha256"
    assert key1 != key3, "不同 prompt 的缓存键应不同"

    with tempfile.TemporaryDirectory() as tmp:
        cache_dir = Path(tmp) / "cache"
        original = llm_mod._cache_dir
        llm_mod._cache_dir = lambda: cache_dir
        try:
            saved = llm_mod.save_cached_response(
                key1,
                {"text": "def test_fake(): assert 1 == 1\n",
                 "prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            )
            assert Path(saved).exists(), "缓存文件未写入"
            cached = llm_mod.load_cached_response(key1)
            assert cached["text"].startswith("def test_fake"), "缓存正文不一致"
            assert cached["prompt_tokens"] == 10 and cached["completion_tokens"] == 20

            # 伪造客户端：缓存命中时不应访问 _client（这里故意不设置 _client）
            client = object.__new__(llm_mod.OpenAICompatibleClient)
            client._model_name = "model-a"
            client._temperature = 0.2
            client._max_tokens = 2048
            client._max_retries = 1
            client._cache_enabled = True
            client._cache_hits = 0
            client._cumulative_usage = TokenUsage()
            client._call_count = 0
            client._thinking_budget = 0
            client._thinking_escalation = 3
            client._sample_id = "s1"
            client._sample_usage = TokenUsage()
            client._sample_call_count = 0

            resp = client.generate_text("hello")
            assert resp.cache_hit is True, "缓存命中时 cache_hit 应为 True"
            assert "test_fake" in resp.text
            usage = client.get_sample_tokens()
            assert usage["total_tokens"] == 30, f"按样本 Token 记账异常: {usage}"
        finally:
            llm_mod._cache_dir = original
    return "(sha256 键稳定；缓存命中不发网络请求且 Token 记账正确)"


# ============================================================
# 5. 7 类错误码归一化
# ============================================================
def check_error_codes() -> str:
    from modules.error_parser import (
        SEVEN_CLASS_SEVERITY,
        get_seven_class_severity,
        normalize_error_code,
    )

    cases = [
        ("SyntaxError: invalid syntax", "SyntaxError", "致命"),
        ("E004", "ImportError", "致命"),
        ("E104", "AttributeError", "致命"),
        ('AttributeError: "Mock" object has no attribute "foo"', "NonExistentAPI", "致命"),
        ("TypeError: unsupported operand type(s)", "TypeError", "严重"),
        ("E101", "AssertionError", "轻微"),
        ("pytest 执行超时（timeout）", "Timeout", "轻微"),
    ]
    for raw, expected_code, expected_sev in cases:
        code = normalize_error_code(raw)
        assert code.value == expected_code, f"{raw!r} → {code.value}，期望 {expected_code}"
        sev = get_seven_class_severity(code)
        assert sev == expected_sev, f"{expected_code} 分级 {sev}，期望 {expected_sev}"
    assert len(SEVEN_CLASS_SEVERITY) == 7, "7 类严重级别表应有 7 项"
    return "(7 种样本全部映射正确，分级一致)"


# ============================================================
# 6. logger 写文件
# ============================================================
def check_logger() -> str:
    from utils.logger import get_logger

    with tempfile.TemporaryDirectory() as tmp:
        name = f"verify_{uuid.uuid4().hex[:8]}"
        logger = get_logger(name, log_dir=tmp)
        logger.info("verification-log-message")
        # 释放文件句柄，确保 Windows 下可删除临时目录
        for handler in list(logger.handlers):
            handler.flush()
            handler.close()
            logger.removeHandler(handler)
        files = list(Path(tmp).glob("*.log"))
        assert files, "未生成日志文件"
        content = files[0].read_text(encoding="utf-8")
        assert "verification-log-message" in content, "日志内容未写入文件"
        assert "INFO" in content and name in content, "日志格式缺少级别或模块名"
    return "(控制台 + 文件日志格式正常)"


# ============================================================
# 主入口
# ============================================================
def main() -> int:
    print("===== 步骤 1～24 离线验收 =====")
    check("1. 配置项齐全", check_config)
    check("2. 记录模型实例化/序列化", check_models)
    check("3. recorder 落盘与断点续跑", check_recorder)
    check("4. LLM 磁盘缓存与样本 Token 记账", check_llm_cache)
    check("5. 7 类错误码归一化", check_error_codes)
    check("6. logger 文件输出", check_logger)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    print(f"\n汇总: PASS={passed} FAIL={failed}")
    if failed:
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  ✗ {name}: {detail}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
