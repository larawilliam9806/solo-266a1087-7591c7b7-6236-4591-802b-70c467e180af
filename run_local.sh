#!/usr/bin/env bash
# 本地（无 Docker / 无 Flask 环境）一键启动：网页 + worker 两个进程。
# 生产环境请使用 docker compose up --build。
set -euo pipefail

cd "$(dirname "$0")"
export LOG_ROOT="${LOG_ROOT:-$(pwd)/samples}"
export DATA_DIR="${DATA_DIR:-$(pwd)/data}"
mkdir -p "$DATA_DIR/outputs"

echo "启动 worker …"
python3 -I app/worker.py &
WEB_PID=""
cleanup() {
  [ -n "$WEB_PID" ] && kill "$WEB_PID" 2>/dev/null || true
  jobs -p | xargs -r kill 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "启动网页（标准库垫片） http://127.0.0.1:8000 …"
python3 -I run_local.py &
WEB_PID=$!
wait "$WEB_PID"
