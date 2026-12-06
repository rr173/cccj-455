#!/usr/bin/env bash
# 预约承诺与派件安排 · 一键可复跑示例：
#   1. 使用独立的 data/reservation_demo.db（每次先清空）启动 FastAPI；
#   2. 运行 scripts/reservation_demo.py 剧本：
#      故事 A 已承诺预约换人才能接第二张；故事 B 挤掉其他承诺的领件被拒；
#      附加门牌版分拆自动取消未领预约；
#   3. 杀掉后端，用同一个 SQLite 文件重启；
#   4. 运行 reservation_demo.py --verify 核对重启后的持久化状态与计划。
#
# 依赖：Python 3.11+、fastapi、uvicorn（见 requirements.txt）、curl。
# 可用 PYTHON=/path/to/python 指定解释器；PORT=8015 改端口。
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_ROOT"

if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
elif python3 -c "import fastapi, uvicorn" >/dev/null 2>&1; then
  PY="python3"
elif [ -x "$PROJECT_ROOT/.venv/bin/python" ]; then
  PY="$PROJECT_ROOT/.venv/bin/python"
elif [ -x /tmp/dvenv/bin/python ]; then
  PY="/tmp/dvenv/bin/python"
else
  PY="python3"
fi
PORT="${PORT:-8015}"
BASE_URL="http://127.0.0.1:${PORT}"
export DELIVERY_DB="${DELIVERY_DB:-$PROJECT_ROOT/data/reservation_demo.db}"
LOG_FILE="${LOG_FILE:-/tmp/delivery-reservation-demo-uvicorn.log}"

echo "==> 项目根目录：$PROJECT_ROOT"
echo "==> Python：$PY"
"$PY" -c "import fastapi, uvicorn" 2>/dev/null || {
  echo "缺少 fastapi/uvicorn，请先安装：$PY -m pip install -r requirements.txt" >&2
  exit 3
}

echo "==> 重置示例数据库：$DELIVERY_DB"
rm -f "$DELIVERY_DB" "$DELIVERY_DB-wal" "$DELIVERY_DB-shm"

SRV_PID=""
start_server() {
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
      >"$LOG_FILE" 2>&1 &
  SRV_PID=$!
  echo "==> 后端已启动 PID=$SRV_PID 日志=$LOG_FILE"
  for _ in $(seq 1 80); do
    if curl -fsS --max-time 2 "$BASE_URL/health" >/dev/null 2>&1; then
      echo "==> 健康检查通过：$BASE_URL/health"
      return 0
    fi
    if ! kill -0 "$SRV_PID" 2>/dev/null; then
      echo "后端进程提前退出，日志末尾：" >&2
      tail -40 "$LOG_FILE" >&2
      return 1
    fi
    sleep 0.25
  done
  echo "等待后端就绪超时，日志末尾：" >&2
  tail -40 "$LOG_FILE" >&2
  return 1
}

stop_server() {
  if [ -n "$SRV_PID" ] && kill -0 "$SRV_PID" 2>/dev/null; then
    kill "$SRV_PID" 2>/dev/null || true
    for _ in $(seq 1 40); do
      kill -0 "$SRV_PID" 2>/dev/null || break
      sleep 0.25
    done
    kill -9 "$SRV_PID" 2>/dev/null || true
  fi
  SRV_PID=""
}
trap stop_server EXIT

start_server || exit 4

echo
echo "########## 第一阶段：预约承诺与派件剧本 ##########"
"$PY" "$SCRIPT_DIR/reservation_demo.py" --base-url "$BASE_URL"
SCENARIO_RC=$?
if [ "$SCENARIO_RC" -ne 0 ]; then
  echo "剧本断言失败（rc=$SCENARIO_RC），见上方输出与 $LOG_FILE" >&2
  exit "$SCENARIO_RC"
fi

echo
echo "########## 第二阶段：重启后端（同一数据库文件） ##########"
stop_server
sleep 1
start_server || exit 5

echo
echo "########## 第三阶段：重启后持久化核对 ##########"
"$PY" "$SCRIPT_DIR/reservation_demo.py" --base-url "$BASE_URL" --verify
VERIFY_RC=$?
if [ "$VERIFY_RC" -ne 0 ]; then
  echo "重启核对失败（rc=$VERIFY_RC）" >&2
  exit "$VERIFY_RC"
fi

echo
echo "🎉 预约承诺与派件安排示例全部通过：换人接第二张、挤兑领件被拒、门牌联动与重启持久化。"
echo "   数据库保留在 $DELIVERY_DB，可继续用 curl 访问 $BASE_URL/docs"
exit 0
