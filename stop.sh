#!/bin/bash
# 停止服务
BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$BASE_DIR/app.pid"
if [ -f "$PID_FILE" ]; then
    kill $(cat "$PID_FILE") 2>/dev/null && echo "已停止 PID:$(cat $PID_FILE)"
    rm -f "$PID_FILE"
else
    pkill -f "python3 app.py" && echo "已停止" || echo "无运行中的进程"
fi