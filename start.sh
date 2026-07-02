#!/bin/bash
# 长沙中考志愿填报系统 启动脚本
# 用法: ./start.sh [port]

PORT=${1:-5199}
BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_DIR="$BASE_DIR/src"
LOG_DIR="$BASE_DIR/logs"
PID_FILE="$BASE_DIR/app.pid"

mkdir -p "$LOG_DIR"

# 日志函数
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"; }

# 检查端口
if ss -tlnp | grep -q ":$PORT "; then
    log "❌ 端口 $PORT 已被占用"
    ss -tlnp | grep ":$PORT"
    exit 1
fi

# 初始化数据库
log "📊 初始化数据库..."
cd "$SRC_DIR"
python3 -c "
import sys; sys.path.insert(0,'.')
from rank_update_service import init_db, load_schools_from_json, get_conn
from pathlib import Path
init_db()
conn = get_conn()
count = load_schools_from_json(Path('../data/schools_2026_v1.json'), conn)
conn.close()
print(f'已加载 {count} 所学校基础数据')
" >> "$LOG_DIR/startup.log" 2>&1

# 启动
log "🚀 启动服务: http://0.0.0.0:$PORT"
cd "$SRC_DIR"
nohup python3 app_v5.py >> "$LOG_DIR/app.log" 2>&1 &
echo $! > "$PID_FILE"

sleep 3

# 验证
if curl -sf "http://localhost:$PORT/" > /dev/null; then
    log "✅ 服务已启动 PID:$(cat $PID_FILE)"
    log "🌐 前台: http://localhost:$PORT"
    log "📈 管理后台: http://localhost:$PORT/admin/rank"
    log "📄 API文档: http://localhost:$PORT/api/stats"
else
    log "❌ 启动失败，请查看日志:"
    tail -20 "$LOG_DIR/app.log"
    exit 1
fi