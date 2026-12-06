#!/usr/bin/env bash
# 面单水损事故（临签换正式件号）· 一键可复跑示例：
#   1. 使用独立的 data/incident_demo.db（每次先清空）启动 FastAPI；
#   2. 运行 scripts/incident_demo.py 第一阶段剧本：
#      开案整组扣留并取消旧预约释放运力；LT-W-02 表面 3 候选、结合整组
#      却唯一换回 PKG-INC-C；错误换签被拒；C/D 解扣恢复派送；
#      扣留期间确认去处/发布门牌；成批更正（坏更正回滚、好更正钉到 D）；
#      8 线程并发换签唯一赢家；案件停在 2/5 已换；
#   3. 杀掉后端，用同一个 SQLite 文件重启；
#   4. 运行 incident_demo.py --verify：核对持久化并续办剩余 3 张临签、
#      办结案件、恢复 A/B 派送，再用新案件登记同一已解扣件 E 的再次事故。
#
# 依赖：Python 3.11+、fastapi、uvicorn（见 requirements.txt）、curl。
# 可用 PYTHON=/path/to/python 指定解释器；PORT=8017 改端口。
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
PORT="${PORT:-8017}"
BASE_URL="http://127.0.0.1:${PORT}"
export DELIVERY_DB="${DELIVERY_DB:-$PROJECT_ROOT/data/incident_demo.db}"
LOG_FILE="${LOG_FILE:-/tmp/delivery-incident-demo-uvicorn.log}"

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
echo "########## 第一阶段：水损案件剧本（关键强制配对 + 并发） ##########"
"$PY" "$SCRIPT_DIR/incident_demo.py" --base-url "$BASE_URL"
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
echo "########## 第三阶段：重启后持久化核对 + 续办未换完案件 + 同件新事故 ##########"
"$PY" "$SCRIPT_DIR/incident_demo.py" --base-url "$BASE_URL" --verify
VERIFY_RC=$?
if [ "$VERIFY_RC" -ne 0 ]; then
  echo "重启核对失败（rc=$VERIFY_RC）" >&2
  exit "$VERIFY_RC"
fi

echo
echo "🎉 面单水损事故示例全部通过：多候选临签被整组唯一强制换回、"
echo "   已确定身份的件先恢复派送、其余件留柜、更正/换签/并发规则与重启续办一致。"
echo "   数据库保留在 $DELIVERY_DB，可继续用 curl 访问 $BASE_URL/docs（incidents 标签）"
exit 0
