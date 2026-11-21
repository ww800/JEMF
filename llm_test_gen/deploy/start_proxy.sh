#!/usr/bin/env bash
# ============================================================
# 启动 WorkBuddy 积分通道转换服务（OpenAI 兼容，监听 127.0.0.1:8756）
#
# 前置：Node 18+（推荐 20/22）
#   未安装： curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt install -y nodejs
#           （或 conda install -c conda-forge nodejs）
#
# 用法：
#   bash deploy/start_proxy.sh start    # 后台启动（写 logs/proxy.log，记录 PID）
#   bash deploy/start_proxy.sh stop
#   bash deploy/start_proxy.sh status
# ============================================================
set -uo pipefail

cd "$(dirname "$0")/../wb_llm_proxy" || exit 1
PIDFILE="proxy.pid"
LOG="proxy.log"
PORT="${PORT:-8756}"

start() {
  if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "[proxy] 已在运行 PID=$(cat "$PIDFILE")"
    return 0
  fi
  if ! command -v node >/dev/null 2>&1; then
    echo "[proxy] 未找到 node，请先安装 Node 18+（见脚本头部注释）"
    return 1
  fi
  if [ ! -d node_modules ]; then
    echo "[proxy] 首次运行，安装依赖…"
    npm install @tencent-ai/workbuddy-cloud-sdk@dev --no-audit --no-fund || return 1
  fi
  nohup node proxy.js >"$LOG" 2>&1 &
  echo $! >"$PIDFILE"
  sleep 2
  if curl -sf "http://127.0.0.1:${PORT}/v1/models" >/dev/null; then
    echo "[proxy] 启动成功 PID=$(cat "$PIDFILE")，日志 $LOG"
  else
    echo "[proxy] 启动失败，查看 $LOG"
    return 1
  fi
}

stop() {
  if [ -f "$PIDFILE" ]; then
    kill "$(cat "$PIDFILE")" 2>/dev/null && echo "[proxy] 已停止"
    rm -f "$PIDFILE"
  else
    echo "[proxy] 没有 PID 文件，可能未启动"
  fi
}

status() {
  if curl -sf "http://127.0.0.1:${PORT}/v1/models" >/dev/null; then
    echo "[proxy] 运行中 → http://127.0.0.1:${PORT}/v1"
  else
    echo "[proxy] 未运行"
  fi
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; sleep 1; start ;;
  status) status ;;
  *) echo "用法: $0 {start|stop|restart|status}"; exit 1 ;;
esac
