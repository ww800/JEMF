#!/usr/bin/env bash
# ============================================================
# 批量实验启动器（可断点续跑 + 看门狗 + 自动重启）
# 适用：Linux / macOS 服务器；Windows 请用 Git Bash 或 WSL
#
# 用法：
#   bash deploy/run_batch.sh                 # 默认全配置、前 3 个复杂样本（验收跑）
#   CONFIGS=all LIMIT=0 bash deploy/run_batch.sh   # 全量 120 样本（LIMIT=0 表示不限）
#   COMPLEXITY=complex CONC=12 bash deploy/run_batch.sh
#   SEED=42,2024,2025 CONC=8 bash deploy/run_batch.sh  # 多种子（逗号分隔）
#   PROBE_FILE=none CONC=4 bash deploy/run_batch.sh     # 忽略探测结果，手动指定并发
#   BATCH=qwenplus_full bash deploy/run_batch.sh         # 固定批次名，跨天续跑目录不变
#
# 说明：
#   - 依赖 .done 断点续跑：中断后重跑本脚本即可，已完成任务自动跳过
#   - 每轮外层 timeout 防挂死；轮次之间自动重启，直到不再有进展
#   - 日志写入 outputs/logs/batch_*.log（不要用 tee，断连会连带杀死进程）
#   - BATCH：可选。设置后导出为 JEMF_RUN_BATCH，run_id 用固定批次名替代当天日期，
#     避免跨零点重跑时新建 run 目录、断点失效；不设置则沿用旧行为（当天日期）。
# ============================================================
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1
ROOT="$(pwd)"
PY="${PY:-python}"
CONFIGS="${CONFIGS:-all}"
LIMIT="${LIMIT:-3}"
COMPLEXITY="${COMPLEXITY:-complex}"
SEED="${SEED:-42}"
ROUND_TIMEOUT="${ROUND_TIMEOUT:-6h}"
MAX_ROUNDS="${MAX_ROUNDS:-100}"
CSV="${CSV:-outputs/reports/batch_summary.csv}"
PROBE_FILE="${PROBE_FILE:-outputs/reports/concurrency_probe.json}"

# 固定批次名：设置 BATCH 则导出给 run_experiment.py 的 build_run_id，
# 让整批实验始终落在同一个 run 目录；不设置则保持默认（当天日期），完全向后兼容。
BATCH="${BATCH:-}"
if [ -n "$BATCH" ]; then
  export JEMF_RUN_BATCH="$BATCH"
fi

# 并发档位：显式 CONC 优先；否则读并发探测结果；都没有则用保守默认 4。
# 并发上限因平台/账号/网络而异，实测探测（scripts/probe_concurrency.py）优于写死。
if [ -z "${CONC:-}" ]; then
  if [ "$PROBE_FILE" != "none" ] && [ -f "$PROBE_FILE" ]; then
    CONC="$("$PY" - "$PROBE_FILE" <<'PYEOF' 2>/dev/null
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    print(int(data.get("recommended_concurrency") or 4))
except Exception:
    print(4)
PYEOF
)"
    if [ -z "$CONC" ]; then CONC=4; fi
  else
    CONC=4
  fi
fi

mkdir -p outputs/logs outputs/reports
STAMP="$(date +%Y%m%d_%H%M%S)"
LOG="outputs/logs/batch_${STAMP}.log"

ARG_LIMIT=()
if [ "$LIMIT" != "0" ]; then ARG_LIMIT=(--limit "$LIMIT"); fi
ARG_CX=()
if [ -n "$COMPLEXITY" ] && [ "$COMPLEXITY" != "all" ]; then ARG_CX=(--complexity "$COMPLEXITY"); fi

# 种子参数：SEED 支持逗号分隔的多种子，映射为 --seeds；单值保持 --seed 兼容
ARG_SEED=()
if [[ "$SEED" == *","* ]]; then
  ARG_SEED=(--seeds "$SEED")
else
  ARG_SEED=(--seed "$SEED")
fi

echo "[batch] 启动时间 $(date '+%F %T')" | tee -a "$LOG"
echo "[batch] 配置=$CONFIGS 复杂度=${COMPLEXITY:-all} 样本数=$LIMIT 种子=$SEED 并发=$CONC（探测文件=$PROBE_FILE）批次=${BATCH:-默认日期}" | tee -a "$LOG"
echo "[batch] 日志: $ROOT/$LOG" | tee -a "$LOG"

prev_done=-1
for ((round = 1; round <= MAX_ROUNDS; round++)); do
  echo "[batch] ==== 第 $round 轮 $(date '+%F %T') ====" >>"$LOG"
  timeout "$ROUND_TIMEOUT" "$PY" -u -m scripts.run_experiment \
    --config "$CONFIGS" "${ARG_CX[@]}" "${ARG_LIMIT[@]}" \
    "${ARG_SEED[@]}" --llm-concurrency "$CONC" \
    --output-csv "$CSV" >>"$LOG" 2>&1
  rc=$?

  done_now=$(cat outputs/runs/*/.done 2>/dev/null | wc -l | tr -d ' ')
  echo "[batch] 第 $round 轮结束 rc=$rc 累计完成标记=$done_now" | tee -a "$LOG"

  if [ "$rc" -eq 0 ]; then
    echo "[batch] 全部任务完成，退出（$(date '+%F %T')）" | tee -a "$LOG"
    exit 0
  fi
  if [ "$done_now" -eq "$prev_done" ]; then
    echo "[batch] 本轮无进展（rc=$rc），可能是数据或配置问题，停止并保留现场" | tee -a "$LOG"
    exit "$rc"
  fi
  prev_done="$done_now"
  echo "[batch] 有进展但未跑完，10 秒后续跑…" | tee -a "$LOG"
  sleep 10
done

echo "[batch] 达到最大轮次 $MAX_ROUNDS，退出" | tee -a "$LOG"
exit 1
