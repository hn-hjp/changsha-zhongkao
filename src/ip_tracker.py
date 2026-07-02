#!/usr/bin/env python3
"""
IP访问追踪模块
记录所有访问中考志愿填报系统的IP地址，并提供统计API
"""
import sqlite3
import threading
from datetime import datetime, date
from pathlib import Path
from typing import Optional, Dict, List, Any

# 数据库路径（与 rank_update_service 共用）
BASE_DIR = Path(__file__).parent.parent
# --- 连接池（线程安全，每60秒刷新） ---
import time
_pool_conn = None
_pool_ts = 0
_pool_lock = threading.Lock()
_POOL_TTL = 60

# 连接池封装：让 close() 调用无效，保护底层连接不被误关
class _PooledConnWrapper:
    """封装池连接，忽略 close() 调用，防止误关"""
    def __init__(self, conn):
        self._conn = conn
    def __getattr__(self, name):
        return getattr(self._conn, name)
    def close(self):
        pass  # 静默忽略，不关闭真实连接

def _get_db_conn():
    global _pool_conn, _pool_ts
    now = time.time()
    if _pool_conn is not None and now - _pool_ts < _POOL_TTL:
        # 健康检查：验证连接仍可用
        try:
            _pool_conn.execute("SELECT 1")
            return _pool_conn
        except Exception:
            _pool_conn = None  # 强制重建
    with _pool_lock:
        if _pool_conn is None or now - _pool_ts >= _POOL_TTL:
            _pool_conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=30)
            _pool_conn.row_factory = sqlite3.Row
            _pool_ts = now
    return _PooledConnWrapper(_pool_conn)

DB_PATH = BASE_DIR / "data" / "changsha_zhongkao_rank.db"

_lock = threading.Lock()


def _get_conn() -> sqlite3.Connection:
    """获取数据库连接"""
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_ip_tracker():
    """初始化IP追踪表"""
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ip_access_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip_address TEXT NOT NULL,
            endpoint TEXT,
            method TEXT,
            user_agent TEXT,
            referer TEXT,
            access_time TEXT NOT NULL,
            access_date TEXT NOT NULL
        )
    """)
    # 索引加速查询
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ip_access_date ON ip_access_log(access_date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ip_access_time ON ip_access_log(access_time)")
    conn.commit()
    conn.close()


def log_ip_access(ip_address: str, endpoint: str = "", method: str = "GET",
                  user_agent: str = "", referer: str = "") -> None:
    """记录一次IP访问"""
    if not ip_address or ip_address in ("127.0.0.1", "::1", "localhost"):
        return
    with _lock:
        conn = _get_conn()
        cur = conn.cursor()
        now = datetime.now()
        access_time = now.strftime("%Y-%m-%d %H:%M:%S")
        access_date = now.strftime("%Y-%m-%d")
        cur.execute("""
            INSERT INTO ip_access_log (ip_address, endpoint, method, user_agent, referer, access_time, access_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (ip_address, endpoint, method, user_agent, referer, access_time, access_date))
        conn.commit()
        conn.close()


def get_access_stats(days: int = 7) -> Dict[str, Any]:
    """获取访问统计"""
    conn = _get_conn()
    cur = conn.cursor()

    today = date.today()
    start_date = (today.replace(day=1)).strftime("%Y-%m-%d")  # 本月1日

    # 本月总访问次数
    cur.execute("SELECT COUNT(*) FROM ip_access_log WHERE access_date >= ?", (start_date,))
    month_total = cur.fetchone()[0]

    # 本月独立IP数
    cur.execute("SELECT COUNT(DISTINCT ip_address) FROM ip_access_log WHERE access_date >= ?", (start_date,))
    month_unique_ips = cur.fetchone()[0]

    # 最近N天每日访问量
    cur.execute("""
        SELECT access_date, COUNT(*) as cnt, COUNT(DISTINCT ip_address) as ip_cnt
        FROM ip_access_log
        WHERE access_date >= ?
        GROUP BY access_date
        ORDER BY access_date DESC
    """, (start_date,))
    daily_stats = [dict(row) for row in cur.fetchall()]

    # 独立IP按日期分布
    daily_unique = {}
    for d in daily_stats:
        daily_unique[d["access_date"]] = d["ip_cnt"]

    # TOP IP（本月访问量）
    cur.execute("""
        SELECT ip_address, COUNT(*) as cnt, MAX(access_time) as last_seen
        FROM ip_access_log
        WHERE access_date >= ?
        GROUP BY ip_address
        ORDER BY cnt DESC
        LIMIT 20
    """, (start_date,))
    top_ips = [dict(row) for row in cur.fetchall()]

    # 总独立IP数
    cur.execute("SELECT COUNT(DISTINCT ip_address) FROM ip_access_log")
    total_unique = cur.fetchone()[0]

    conn.close()

    return {
        "month_total": month_total,
        "month_unique_ips": month_unique_ips,
        "total_unique_ips": total_unique,
        "daily_stats": daily_stats,
        "daily_unique": daily_unique,
        "top_ips": top_ips,
        "start_date": start_date,
        "today": today.strftime("%Y-%m-%d"),
    }


def get_ip_detail(ip_address: str, limit: int = 50) -> List[Dict[str, Any]]:
    """获取指定IP的访问明细"""
    conn = _get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT ip_address, endpoint, method, user_agent, access_time, access_date
        FROM ip_access_log
        WHERE ip_address = ?
        ORDER BY access_time DESC
        LIMIT ?
    """, (ip_address, limit))
    rows = [dict(row) for row in cur.fetchall()]
    conn.close()
    return rows


def get_real_ip() -> str:
    """从Flask请求中获取真实IP"""
    from flask import request
    # 优先从 X-Forwarded-For 获取（反向代理场景）
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        # 取第一个IP（最原始的客户端IP）
        return forwarded.split(",")[0].strip()
    # 其次 X-Real-IP
    real_ip = request.headers.get("X-Real-IP", "")
    if real_ip:
        return real_ip.strip()
    # 最后用 remote_addr
    return request.remote_addr or "0.0.0.0"


# 初始化
init_ip_tracker()
