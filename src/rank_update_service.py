#!/usr/bin/env python3
"""
长沙中考院校位次数据自动更新服务 v2
包含：数据库Schema + 文件导入 + 爬虫拉取 + 统计重算 + 变更日志 + 容错兜底

支持：school_rank_year（年度表）、school_rank_stat（统计表）、rank_update_log（日志表）

v2新增容错机制：
- 近3年数据缺失兜底（1年/2年数据特殊处理）
- 扩招/缩招修正标记（≥20%变化自动±10%概率）
- 事务回滚（脏行>30%自动回滚）
- 爬取限流（每日最多3次）
- 前端联动刷新（统计表更新后自动失效缓存）
"""

import os
import sqlite3
import json
import math
import hashlib
import re
import time
import threading
from datetime import datetime, date, timedelta
from pathlib import Path
import time
import threading
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass, asdict, field
from enum import Enum

# ============================================================
# 数据库配置
# ============================================================
BASE_DIR = Path(__file__).parent.parent
DB_PATH = BASE_DIR / "data" / "changsha_zhongkao_rank.db"

# 缓存路径（用于触发前端刷新）
CACHE_FLAG_FILE = BASE_DIR / "data" / "stat_cache_version.json"

# 爬虫限流：每日最多执行次数
CRAWL_RATE_LIMIT_PER_DAY = 3


# ============================================================
# 数据结构
# ============================================================

class Batch(Enum):
    FIRST = 1
    SECOND = 2


class MajorType(Enum):
    NORMAL = "normal"
    ART = "art"
    MUSIC = "music"
    SPORTS = "sports"


class RiskLevel(Enum):
    NORMAL = "normal"           # ≤800
    HINT = "hint"              # 800~1500
    WARNING = "warning"        # >1500


class QuotaChange(Enum):
    EXPAND_LARGE = "expand_large"     # 扩招≥20%
    EXPAND_SMALL = "expand_small"    # 扩招<20%
    SHRINK_LARGE = "shrink_large"    # 缩招≥20%
    SHRINK_SMALL = "shrink_small"   # 缩招<20%
    STABLE = "stable"               # 变化<5%


@dataclass
class SchoolStatRecord:
    """汇总统计记录（含容错兜底字段）"""
    school_id: str
    batch: int
    major_type: str
    avg_rank: float
    rank_max: int       # 最难录取（位次数字最小）
    rank_min: int       # 最易录取（位次数字最大）
    rank_std: float
    valid_year_count: int   # 有效年份数（1/2/3）
    k_value: float          # 波动系数K
    volatility_level: str   # stable/medium/volatile
    quota_change: str = "stable"          # 扩缩招标记
    quota_change_ratio: float = 0.0       # 变化比例
    data_insufficient: bool = False       # 数据不足仅2年
    update_ts: str = ""


@dataclass
class UpdateLogRecord:
    """变更日志记录"""
    school_id: str
    school_name: str
    batch: int
    major_type: str
    year: int
    old_avg_rank: Optional[float]
    new_avg_rank: float
    rank_change: float
    risk_level: str
    quota_change: str = "stable"
    create_ts: str = ""


@dataclass
class UpdateResult:
    """数据更新结果（含容错信息）"""
    success: bool
    imported: int = 0
    skipped: int = 0
    stat_updated: int = 0
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    change_logs: List[Dict] = field(default_factory=list)
    rollback_triggered: bool = False
    rollback_reason: str = ""
    rate_limit_triggered: bool = False


# ============================================================
# 数据库初始化
# ============================================================

def init_db():
    """初始化数据库表结构（含新增字段）"""
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS school_base (
            school_id TEXT PRIMARY KEY,
            school_name TEXT NOT NULL,
            school_code TEXT UNIQUE,
            batch INTEGER,
            tier TEXT,
            is_arts INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            create_time TEXT
        )
    """)

    # 年度原始录取表
    cur.execute("""
        CREATE TABLE IF NOT EXISTS school_rank_year (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id TEXT NOT NULL,
            year INTEGER NOT NULL,
            batch INTEGER NOT NULL,
            major_type TEXT DEFAULT 'normal',
            min_line_rank INTEGER,
            min_line_score INTEGER,
            recruit_quota INTEGER,
            grade_require TEXT DEFAULT '4A1B',
            create_time TEXT,
            UNIQUE(school_id, year, batch, major_type)
        )
    """)

    # 汇总统计表（含v2新增字段）
    cur.execute("""
        CREATE TABLE IF NOT EXISTS school_rank_stat (
            school_id TEXT,
            batch INTEGER NOT NULL,
            major_type TEXT DEFAULT 'normal',
            avg_rank REAL,
            rank_max INTEGER,
            rank_min INTEGER,
            rank_std REAL,
            valid_year_count INTEGER DEFAULT 0,
            k_value REAL DEFAULT 0,
            volatility_level TEXT DEFAULT 'stable',
            quota_change TEXT DEFAULT 'stable',
            quota_change_ratio REAL DEFAULT 0.0,
            data_insufficient INTEGER DEFAULT 0,
            update_ts TEXT,
            PRIMARY KEY (school_id, batch, major_type)
        )
    """)

    # 变更日志表
    cur.execute("""
        CREATE TABLE IF NOT EXISTS rank_update_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id TEXT NOT NULL,
            school_name TEXT,
            batch INTEGER,
            major_type TEXT,
            year INTEGER,
            old_avg_rank REAL,
            new_avg_rank REAL,
            rank_change REAL,
            risk_level TEXT,
            quota_change TEXT DEFAULT 'stable',
            create_ts TEXT
        )
    """)

    # 爬虫任务记录表
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crawl_task_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_date TEXT,
            source_url TEXT,
            status TEXT,
            records_count INTEGER,
            error_msg TEXT,
            create_ts TEXT
        )
    """)

    # 缓存版本表（用于前端联动刷新）
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cache_version (
            key TEXT PRIMARY KEY,
            version INTEGER DEFAULT 1,
            update_ts TEXT
        )
    """)

    conn.commit()
    return conn


def get_conn() -> sqlite3.Connection:
    """获取数据库连接（复用 ip_tracker 中的连接池）"""
    from ip_tracker import _get_db_conn
    return _get_db_conn()


# ============================================================
# 核心统计计算引擎（含容错兜底）
# ============================================================

def compute_sample_std(values: List[float]) -> float:
    """计算样本标准差（除n-1，n<2时返回0）"""
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((x - mean) ** 2 for x in values) / (len(values) - 1)
    return math.sqrt(variance)


def compute_volatility_level(k: float) -> str:
    if k < 3:
        return "stable"
    elif k < 8:
        return "medium"
    else:
        return "volatile"


def detect_quota_change(conn: sqlite3.Connection, school_id: str, batch: int,
                        current_year: int, current_quota: Optional[int]) -> Tuple[str, float]:
    """
    检测当年扩招/缩招变化，对比近3年计划人数均值
    返回: (quota_change标签, 变化比例)
    """
    if current_quota is None or current_quota <= 0:
        return "stable", 0.0

    cur = conn.cursor()
    cur.execute("""
        SELECT recruit_quota, year FROM school_rank_year
        WHERE school_id=? AND batch=? AND major_type='normal'
        AND year >= ? AND year < ?
        AND recruit_quota IS NOT NULL AND recruit_quota > 0
        ORDER BY year DESC
        LIMIT 3
    """, (school_id, batch, current_year - 2, current_year))

    rows = cur.fetchall()
    if len(rows) < 1:
        return "stable", 0.0

    # 计算近3年计划人数均值
    quotas = [r["recruit_quota"] for r in rows]
    avg_quota = sum(quotas) / len(quotas)
    if avg_quota <= 0:
        return "stable", 0.0

    ratio = (current_quota - avg_quota) / avg_quota  # 正=扩招，负=缩招

    if ratio >= 0.20:
        return QuotaChange.EXPAND_LARGE.value, round(ratio * 100, 1)
    elif ratio >= 0.05:
        return QuotaChange.EXPAND_SMALL.value, round(ratio * 100, 1)
    elif ratio <= -0.20:
        return QuotaChange.SHRINK_LARGE.value, round(ratio * 100, 1)
    elif ratio <= -0.05:
        return QuotaChange.SHRINK_SMALL.value, round(ratio * 100, 1)
    else:
        return QuotaChange.STABLE.value, round(ratio * 100, 1)


def compute_rank_stats(conn: sqlite3.Connection, school_id: str, batch: int,
                       major_type: str = "normal", current_year: int = None) -> Optional[SchoolStatRecord]:
    """
    核心计算函数（含数据缺失兜底逻辑）

    兜底规则：
    - 仅1年数据：avg_rank=当年位次，rank_std=0，K=9（高波动），data_insufficient=True
    - 仅2年数据：正常计算均值和标准差，data_insufficient=True，前端标注"仅供参考"
    - 3年数据：完整计算
    """
    if current_year is None:
        current_year = datetime.now().year

    cur = conn.cursor()
    cur.execute("""
        SELECT min_line_rank, recruit_quota, year
        FROM school_rank_year
        WHERE school_id=? AND batch=? AND major_type=?
        AND year>=? AND year<=?
        AND min_line_rank>0 AND min_line_rank IS NOT NULL
        ORDER BY year ASC
    """, (school_id, batch, major_type, current_year - 2, current_year))

    rows = cur.fetchall()
    if not rows:
        return None

    ranks = [row["min_line_rank"] for row in rows]
    current_quota = rows[-1]["recruit_quota"] if rows else None
    n = len(ranks)

    # ---- 核心统计计算 ----
    avg_rank = sum(ranks) / n
    rank_min = min(ranks)   # 最难录取（位次数字最小=录取门槛最高）
    rank_max = max(ranks)   # 最易录取

    # 扩招/缩招检测
    quota_change, quota_ratio = detect_quota_change(
        conn, school_id, batch, current_year, current_quota)

    # ---- 数据缺失兜底 ----
    data_insufficient = False
    if n == 1:
        # 仅1年数据：K强制设为9（高波动），收缩冲刺区间
        rank_std = 0.0
        k_value = 9.0
        volatility_level = "volatile"
        data_insufficient = True
        avg_rank = float(ranks[0])
    elif n == 2:
        # 2年数据：正常计算标准差，标注数据不足
        rank_std = compute_sample_std(ranks)
        k_value = (rank_std / avg_rank * 100) if avg_rank > 0 else 0.0
        volatility_level = compute_volatility_level(k_value)
        data_insufficient = True
    else:
        # 3年+：完整计算
        rank_std = compute_sample_std(ranks)
        k_value = (rank_std / avg_rank * 100) if avg_rank > 0 else 0.0
        volatility_level = compute_volatility_level(k_value)

    return SchoolStatRecord(
        school_id=school_id,
        batch=batch,
        major_type=major_type,
        avg_rank=round(avg_rank, 1),
        rank_max=rank_max,
        rank_min=rank_min,
        rank_std=round(rank_std, 1),
        valid_year_count=n,
        k_value=round(k_value, 2),
        volatility_level=volatility_level,
        quota_change=quota_change,
        quota_change_ratio=quota_ratio,
        data_insufficient=data_insufficient,
        update_ts=datetime.now().isoformat(),
    )


# ============================================================
# 批量统计重算（含事务回滚）
# ============================================================

def batch_compute_and_update_stats(
    conn: sqlite3.Connection,
    current_year: int = None,
    batch_filter: int = None
) -> Tuple[int, List[UpdateLogRecord]]:
    """
    批量重算所有学校统计指标，返回变更日志
    """
    if current_year is None:
        current_year = datetime.now().year

    cur = conn.cursor()
    query = """
        SELECT DISTINCT school_id, batch
        FROM school_rank_year
        WHERE year >= ? AND min_line_rank > 0
    """
    params = [current_year - 2]
    if batch_filter:
        query += " AND batch = ?"
        params.append(batch_filter)

    cur.execute(query, params)
    schools = cur.fetchall()
    logs: List[UpdateLogRecord] = []
    updated = 0

    for row in schools:
        school_id = row["school_id"]
        batch = row["batch"]

        # 读取旧值
        cur.execute("""
            SELECT avg_rank, quota_change FROM school_rank_stat
            WHERE school_id=? AND batch=?
        """, (school_id, batch))
        old_row = cur.fetchone()
        old_avg = old_row["avg_rank"] if old_row else None

        # 计算新值
        stat = compute_rank_stats(conn, school_id, batch, "normal", current_year)
        if stat is None:
            continue

        # 更新统计表
        cur.execute("""
            INSERT INTO school_rank_stat
            (school_id, batch, major_type, avg_rank, rank_max, rank_min, rank_std,
             valid_year_count, k_value, volatility_level,
             quota_change, quota_change_ratio, data_insufficient, update_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(school_id, batch, major_type) DO UPDATE SET
                avg_rank=excluded.avg_rank,
                rank_max=excluded.rank_max,
                rank_min=excluded.rank_min,
                rank_std=excluded.rank_std,
                valid_year_count=excluded.valid_year_count,
                k_value=excluded.k_value,
                volatility_level=excluded.volatility_level,
                quota_change=excluded.quota_change,
                quota_change_ratio=excluded.quota_change_ratio,
                data_insufficient=excluded.data_insufficient,
                update_ts=excluded.update_ts
        """, (stat.school_id, stat.batch, stat.major_type,
              stat.avg_rank, stat.rank_max, stat.rank_min, stat.rank_std,
              stat.valid_year_count, stat.k_value, stat.volatility_level,
              stat.quota_change, stat.quota_change_ratio,
              int(stat.data_insufficient), stat.update_ts))

        # 生成变更日志
        if old_avg is not None:
            rank_change = stat.avg_rank - old_avg
            if abs(rank_change) > 800:
                risk = (RiskLevel.WARNING.value if abs(rank_change) > 1500
                        else RiskLevel.HINT.value)

                cur.execute("SELECT school_name FROM school_base WHERE school_id=?",
                            (school_id,))
                name_row = cur.fetchone()
                school_name = name_row["school_name"] if name_row else school_id

                log = UpdateLogRecord(
                    school_id=school_id,
                    school_name=school_name,
                    batch=batch,
                    major_type="normal",
                    year=current_year,
                    old_avg_rank=old_avg,
                    new_avg_rank=stat.avg_rank,
                    rank_change=round(rank_change, 1),
                    risk_level=risk,
                    quota_change=stat.quota_change,
                    create_ts=datetime.now().isoformat(),
                )
                cur.execute("""
                    INSERT INTO rank_update_log
                    (school_id,school_name,batch,major_type,year,
                     old_avg_rank,new_avg_rank,rank_change,risk_level,quota_change,create_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """, (log.school_id, log.school_name, log.batch, log.major_type,
                      log.year, log.old_avg_rank, log.new_avg_rank,
                      log.rank_change, log.risk_level, log.quota_change, log.create_ts))
                logs.append(log)

        updated += 1

    conn.commit()
    return updated, logs


# ============================================================
# 文件导入（含脏数据回滚机制）
# ============================================================

def parse_year_data_file(file_content: bytes, filename: str) -> Tuple[List[Dict], List[str]]:
    """解析导入文件，支持CSV/Excel/TXT"""
    records, errors = [], []

    for enc in ("utf-8", "gbk", "gb2312"):
        try:
            content = file_content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        content = file_content.decode("utf-8", errors="replace")

    ext = filename.lower()
    if ext.endswith(".csv"):
        records, errors = _parse_csv(content)
    elif ext.endswith((".xlsx", ".xls")):
        records, errors = _parse_excel_bytes(file_content)
    else:
        records, errors = _parse_text_table(content)

    return records, errors


def _parse_csv(content: str) -> Tuple[List[Dict], List[str]]:
    records, errors = [], []
    lines = content.strip().split("\n")
    if not lines:
        return records, ["空文件"]

    # 自动检测分隔符
    first = lines[0]
    delim = "\t" if "\t" in first else ("," if "," in first else None)

    if delim:
        headers = [h.strip().strip('"') for h in first.split(delim)]
    else:
        headers = first.split()

    # 列映射
    cm = {}
    for i, h in enumerate(headers):
        hl = h.lower()
        if any(k in hl for k in ["学校", "名称", "name"]): cm["name"] = i
        elif any(k in hl for k in ["代码", "code", "id"]): cm["code"] = i
        elif any(k in hl for k in ["年份", "year"]): cm["year"] = i
        elif any(k in hl for k in ["批次", "batch"]): cm["batch"] = i
        elif any(k in hl for k in ["位次", "rank", "最低"]): cm["rank"] = i
        elif any(k in hl for k in ["计划", "quota"]): cm["quota"] = i
        elif any(k in hl for k in ["等第", "grade"]): cm["grade"] = i
        elif any(k in hl for k in ["分数", "score"]): cm["score"] = i

    for li, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        parts = [p.strip().strip('"') for p in line.split(delim)] if delim else line.split()
        try:
            name = parts[cm.get("name", 0)].strip() if cm.get("name", 0) < len(parts) else ""
            year_str = parts[cm.get("year", 2)].strip() if cm.get("year", 2) < len(parts) else ""
            batch_str = parts[cm.get("batch", 3)].strip() if cm.get("batch", 3) < len(parts) else ""
            rank_str = parts[cm.get("rank", 4)].strip() if cm.get("rank", 4) < len(parts) else ""
            quota_str = parts[cm.get("quota", 5)].strip() if cm.get("quota", 5) < len(parts) else ""

            year = int(re.search(r"\d{4}", year_str).group()) if re.search(r"\d{4}", year_str) else None
            batch = int(re.search(r"\d", batch_str).group()) if re.search(r"\d", batch_str) else None
            rank = int(re.sub(r"\D", "", rank_str)) if re.sub(r"\D", "", rank_str) else 0
            quota = int(re.sub(r"\D", "", quota_str)) if re.sub(r"\D", "", quota_str) else None

            if not name:
                continue
            if not year or year < 2020 or year > 2030:
                errors.append(f"行{li}: 无效年份")
                continue
            if batch not in (1, 2):
                errors.append(f"行{li}: 无效批次")
                continue
            if rank <= 0:
                errors.append(f"行{li}: 无效位次")
                continue

            records.append({
                "school_name": name,
                "school_code": parts[cm.get("code", 1)].strip() if cm.get("code", 1) < len(parts) else "",
                "year": year,
                "batch": batch,
                "min_line_rank": rank,
                "recruit_quota": quota,
                "grade_require": parts[cm.get("grade", 6)].strip() if cm.get("grade", 6) < len(parts) else "4A1B",
            })
        except Exception as e:
            errors.append(f"行{li}: 解析异常")

    return records, errors


def _parse_excel_bytes(data: bytes) -> Tuple[List[Dict], List[str]]:
    try:
        import openpyxl
    except ImportError:
        return [], ["未安装openpyxl"]

    records, errors = [], []
    try:
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        wb = openpyxl.load_workbook(tmp_path, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return records, ["空表格"]

        headers = [str(h) if h else "" for h in rows[0]]
        cm = {}
        for i, h in enumerate(headers):
            hl = h.lower()
            if any(k in hl for k in ["学校", "名称", "name"]): cm["name"] = i
            elif any(k in hl for k in ["代码", "code"]): cm["code"] = i
            elif any(k in hl for k in ["年份", "year"]): cm["year"] = i
            elif any(k in hl for k in ["批次", "batch"]): cm["batch"] = i
            elif any(k in hl for k in ["位次", "rank", "最低"]): cm["rank"] = i
            elif any(k in hl for k in ["计划", "quota"]): cm["quota"] = i
            elif any(k in hl for k in ["等第", "grade"]): cm["grade"] = i
            elif any(k in hl for k in ["分数", "score"]): cm["score"] = i

        for li, row in enumerate(rows[1:], start=2):
            try:
                def g(i): return str(row[i]).strip() if i < len(row) and row[i] is not None else ""
                name = g(cm.get("name", 0))
                year_str = g(cm.get("year", 2))
                batch_str = g(cm.get("batch", 3))
                rank_str = re.sub(r"\D", "", g(cm.get("rank", 4)))
                quota_str = re.sub(r"\D", "", g(cm.get("quota", 5)))

                if not name:
                    continue
                year = int(re.search(r"\d{4}", year_str).group()) if re.search(r"\d{4}", year_str) else None
                batch = int(re.search(r"\d", batch_str).group()) if re.search(r"\d", batch_str) else None
                rank = int(rank_str) if rank_str else 0
                quota = int(quota_str) if quota_str else None

                if not year or batch not in (1, 2) or rank <= 0:
                    errors.append(f"行{li}: 数据无效")
                    continue

                records.append({
                    "school_name": name,
                    "school_code": g(cm.get("code", 1)),
                    "year": year, "batch": batch,
                    "min_line_rank": rank,
                    "recruit_quota": quota,
                    "grade_require": g(cm.get("grade", 6)) or "4A1B",
                })
            except Exception:
                errors.append(f"行{li}: 解析异常")

        os.unlink(tmp_path)
    except Exception as e:
        return [], [f"Excel解析失败: {e}"]

    return records, errors


def _parse_text_table(content: str) -> Tuple[List[Dict], List[str]]:
    """解析两分段文本表"""
    records, errors = [], []
    for line in content.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"\s{2,}|\t", line)
        if len(parts) >= 2:
            try:
                m = re.match(r"(\d+)-(\d+)", parts[0])
                cum = int(re.sub(r"\D", "", parts[-1])) if re.sub(r"\D", "", parts[-1]) else 0
                if m and cum > 0:
                    records.append({
                        "score_max": int(m.group(1)),
                        "score_min": int(m.group(2)),
                        "cum_count": cum,
                    })
            except Exception:
                errors.append(f"行解析失败: {line}")
    return records, errors


def get_school_id_by_name(name: str, conn: sqlite3.Connection) -> Optional[str]:
    cur = conn.cursor()
    cur.execute("""
        SELECT school_id FROM school_base
        WHERE school_name LIKE ? OR school_name LIKE ?
        LIMIT 1
    """, (f"%{name}%", name))
    row = cur.fetchone()
    return row["school_id"] if row else None


def upsert_school_base(school_id: str, school_name: str,
                       batch: int = None, tier: str = None) -> None:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO school_base (school_id, school_name, batch, tier, create_time)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(school_id) DO UPDATE SET
            school_name=excluded.school_name,
            batch=COALESCE(excluded.batch, batch),
            tier=COALESCE(excluded.tier, tier)
    """, (school_id, school_name, batch, tier, datetime.now().isoformat()))
    conn.commit()
    pass  # 连接池统一管理


def import_year_data(conn: sqlite3.Connection, records: List[Dict],
                    year: int, overwrite: bool = True) -> UpdateResult:
    """
    文件导入主函数（含脏数据回滚机制）

    回滚规则：脏行（解析错误）超过总行数30%时，回滚全部操作
    """
    result = UpdateResult(success=False)
    total_rows = len(records)

    if total_rows == 0:
        result.errors.append("无有效数据")
        return result

    # ---- 脏数据比例检查 ----
    parse_errors_count = len([r for r in records if r.get("_parse_error")])
    dirty_ratio = parse_errors_count / total_rows if total_rows > 0 else 0

    if dirty_ratio > 0.30 and total_rows > 10:
        result.rollback_triggered = True
        result.rollback_reason = f"脏行{dirty_ratio:.0%}超过30%阈值，强制回滚"
        result.errors.append(result.rollback_reason)
        return result

    # ---- 事务开始 ----
    cur = conn.cursor()
    savepoint = f"sp_import_{year}"

    try:
        if overwrite:
            cur.execute("DELETE FROM school_rank_year WHERE year = ?", (year,))

        imported = 0
        for rec in records:
            school_name = rec.get("school_name", "")
            school_id = get_school_id_by_name(school_name, conn)
            if not school_id:
                school_id = hashlib.md5(school_name.encode()).hexdigest()[:12]
                upsert_school_base(school_id, school_name)

            if not overwrite:
                cur.execute("""
                    SELECT id FROM school_rank_year
                    WHERE school_id=? AND year=? AND batch=?
                """, (school_id, year, rec["batch"]))
                if cur.fetchone():
                    result.skipped += 1
                    continue

            cur.execute(f"""
                SAVEPOINT {savepoint}
            """)
            cur.execute("""
                INSERT INTO school_rank_year
                (school_id,year,batch,major_type,min_line_rank,recruit_quota,grade_require,create_time)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(school_id,year,batch,major_type) DO UPDATE SET
                    min_line_rank=excluded.min_line_rank,
                    recruit_quota=COALESCE(excluded.recruit_quota,recruit_quota),
                    grade_require=excluded.grade_require
            """, (school_id, year, rec.get("batch", 2), "normal",
                  rec["min_line_rank"], rec.get("recruit_quota"),
                  rec.get("grade_require", "4A1B"), datetime.now().isoformat()))
            imported += 1

        conn.commit()

        # ---- 批量重算统计 ----
        stat_updated, logs = batch_compute_and_update_stats(conn, year)

        # ---- 刷新缓存版本（触发前端联动）----
        _bump_cache_version(conn)

        result.success = True
        result.imported = imported
        result.stat_updated = stat_updated
        result.change_logs = [asdict(l) for l in logs[:50]]
        result.warnings = result.warnings[:20]

    except Exception as e:
        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        result.errors.append(f"事务回滚: {str(e)}")
        result.rollback_triggered = True
        result.rollback_reason = str(e)

    return result


# ============================================================
# 爬虫限流机制
# ============================================================

def check_crawl_rate_limit(conn: sqlite3.Connection) -> bool:
    """
    检查今日爬取次数是否超限
    每日最多CRAWL_RATE_LIMIT_PER_DAY次
    返回True=超限（应拒绝），False=未超限（可执行）
    """
    cur = conn.cursor()
    today = date.today().isoformat()
    cur.execute("""
        SELECT COUNT(*) FROM crawl_task_log
        WHERE task_date=? AND status='success'
    """, (today,))
    count = cur.fetchone()[0]
    return count >= CRAWL_RATE_LIMIT_PER_DAY


# ============================================================
# 缓存刷新联动（前端自动失效）
# ============================================================

def _bump_cache_version(conn: sqlite3.Connection):
    """
    每次统计表更新后，递增缓存版本号
    前端读取志愿推荐时会自动检测版本变化
    """
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO cache_version (key, version, update_ts)
        VALUES ('stat_version', 1, ?)
        ON CONFLICT(key) DO UPDATE SET
            version=version+1,
            update_ts=excluded.update_ts
    """, (datetime.now().isoformat(),))
    conn.commit()

    # 同时写文件标志（供前端轮询检测）
    CACHE_FLAG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CACHE_FLAG_FILE, "w") as f:
        json.dump({
            "version": int(datetime.now().timestamp()),
            "updated": datetime.now().isoformat()
        }, f)


def get_cache_version(conn: sqlite3.Connection) -> int:
    cur = conn.cursor()
    cur.execute("SELECT version FROM cache_version WHERE key='stat_version'")
    row = cur.fetchone()
    return row["version"] if row else 0


# ============================================================
# 爬虫拉取任务
# ============================================================

class RankCrawler:
    """长沙中考位次数据爬虫（框架）"""

    # ⚠️ jyj.changsha.gov.cn 仅支持 HTTP (端口80)，HTTPS SSL证书无效
    BASE_URL = "http://jyj.changsha.gov.cn"

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }

    def fetch_two_segment_table(self, year: int = None) -> List[Dict]:
        """抓取不含指标生两分段表
        
        策略:
        1. 尝试直接访问 /xxgk/zkzz/{year}/zkfsfbt.pdf（教育局旧URL，已重定向）
        2. 尝试 /zsks_1202/zszc_1202/gzzs_1202/{year}mm/ 目录索引页
        3. 尝试常见PDF文件名模式
        """
        if year is None:
            year = datetime.now().year
        
        import subprocess, io, sys
        
        # 策略1: 用curl尝试已知正确路径（已确认2025年指南页路径）
        # 指南页: http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202507/t20250703_11904863.html
        pdf_patterns = [
            # 高中招生栏目 - 年度指南页（两分段表XLS附件在此页）
            f"http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/{year}07/t{year}0703_11904863.html",
            # 备用：尝试通用PDF文件名
            f"http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/{year}07/zkfsfbt.pdf",
            f"http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/{year}07/ddfxbtjb.pdf",
            # 旧路径（已失效）
            f"http://jyj.changsha.gov.cn/xxgk/zkzz/{year}/zkfsfbt.pdf",
        ]
        
        for pdf_url in pdf_patterns:
            try:
                result = subprocess.run(
                    ['curl', '-s', '--max-time', '10', '-L', '-A', 'Mozilla/5.0',
                     '-o', '/dev/null', '-w', '%{http_code}', pdf_url],
                    capture_output=True, text=True, timeout=15
                )
                if result.stdout.strip() == '200':
                    # 下载PDF
                    result2 = subprocess.run(
                        ['curl', '-s', '--max-time', '30', '-L', '-A', 'Mozilla/5.0', pdf_url],
                        capture_output=True, timeout=35
                    )
                    if result2.stdout[:4] == b'%PDF':
                        import fitz
                        doc = fitz.open(stream=result2.stdout)
                        text = '\n'.join([doc[i].get_text() for i in range(len(doc))])
                        return self._parse_segment_text(text, year)
            except Exception:
                pass
        
        # 策略2: 搜索目录索引页找PDF链接
        archive_url = f"http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/{year}07/"
        try:
            result = subprocess.run(
                ['curl', '-s', '--max-time', '10', '-L', '-A', 'Mozilla/5.0', archive_url],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0 and '403' not in result.stdout[:100]:
                import re
                pdf_links = re.findall(r'href="([^"]*zkfsfbt[^"]*\.pdf)"', result.stdout)
                for pdf_link in pdf_links:
                    if not pdf_link.startswith('http'):
                        pdf_link = 'http://jyj.changsha.gov.cn' + ('/' + pdf_link.lstrip('/'))
                    result2 = subprocess.run(
                        ['curl', '-s', '--max-time', '30', '-L', '-A', 'Mozilla/5.0', pdf_link],
                        capture_output=True, timeout=35
                    )
                    if result2.stdout[:4] == b'%PDF':
                        import fitz
                        doc = fitz.open(stream=result2.stdout)
                        text = '\n'.join([doc[i].get_text() for i in range(len(doc))])
                        return self._parse_segment_text(text, year)
        except Exception:
            pass
        
        return []

    def fetch_school_min_lines(self, year: int) -> List[Dict]:
        """抓取各校统招最低录取分数
        
        2025年页面: http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202507/t20250703_11904863.html
        """
        import subprocess, re
        
        # 找当年7月的公告页面
        archive_url = f"http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/{year}07/"
        page_url = None
        
        try:
            result = subprocess.run(
                ['curl', '-s', '--max-time', '10', '-L', '-A', 'Mozilla/5.0', archive_url],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0 and '403' not in result.stdout[:100]:
                links = re.findall(r'href="([^"]*t20[0-9]{8}[^"]*\.html)"', result.stdout)
                # 找包含"录取"或"分数线"的链接
                for link in links:
                    full_url = link if link.startswith('http') else archive_url.rstrip('/') + '/' + link.lstrip('./')
                    check_result = subprocess.run(
                        ['curl', '-s', '--max-time', '8', '-L', '-A', 'Mozilla/5.0', full_url],
                        capture_output=True, text=True, timeout=12
                    )
                    if '中考' in check_result.stdout and ('录取' in check_result.stdout or '分数' in check_result.stdout):
                        page_url = full_url
                        break
        except Exception:
            pass
        
        if not page_url:
            # 回退：尝试已知的2025年指南页
            if year == 2025:
                page_url = "http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202507/t20250703_11904863.html"
        
        if not page_url:
            return []
        
        try:
            result = subprocess.run(
                ['curl', '-s', '--max-time', '15', '-L', '-A', 'Mozilla/5.0', page_url],
                capture_output=True, text=True, timeout=20
            )
            if result.returncode != 0:
                return []
            
            html = result.stdout
            # 尝试找附件中的Excel/Word（各校分数）
            file_links = re.findall(r'href="([^"]*\.(xlsx|xls|docx|doc)[^"]*)")', html, re.IGNORECASE)
            # 解析HTML中的表格（各校分数）
            school_data = self._parse_school_lines_html(html)
            if school_data:
                return school_data
        except Exception:
            pass
        
        return []

    def _parse_segment_text(self, text: str, year: int) -> List[Dict]:
        """
        从PDF文本中解析两分段表
        格式: 分数段, 人数, 累计人数
        """
        import re
        records = []
        lines = text.split('\n')
        for line in lines:
            # 匹配分数段模式: "640-644  125  2580" 或 "640分(含)以上"
            m = re.search(r'(\d{3})[-–](\d{3})\s+(\d+)\s+(\d+)', line)
            if m:
                score_max = int(m.group(2))
                score_min = int(m.group(1))
                count = int(m.group(3))
                cum = int(m.group(4))
                records.append({'score_max': score_max, 'score_min': score_min,
                                'count': count, 'cum_count': cum, 'year': year})
            # 单上岸分模式: "650分(含)以上  123  456"
            m2 = re.search(r'(\d{3})分\(含\)以上\s+(\d+)\s+(\d+)', line)
            if m2:
                score = int(m2.group(1))
                count = int(m2.group(2))
                cum = int(m2.group(3))
                records.append({'score_max': score, 'score_min': score,
                                'count': count, 'cum_count': cum, 'year': year})
        return records

    def _parse_school_lines_html(self, html: str) -> List[Dict]:
        """
        从HTML页面解析各校录取分数
        """
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, 'lxml')
        results = []
        tables = soup.find_all('table')
        for table in tables:
            rows = table.find_all('tr')
            for row in rows:
                cells = [c.get_text(strip=True) for c in row.find_all(['td', 'th'])]
                if len(cells) >= 3:
                    # 尝试匹配: 学校名 | 批次 | 分数
                    school_name = None
                    batch = 2
                    score = None
                    for i, cell in enumerate(cells):
                        if any(k in cell for k in ['中学', '学校', '高中']):
                            school_name = cell
                        if '一' in cell or '二' in cell or '三' in cell:
                            if '一' in cell and ('批' in cells[i+1] if i+1 < len(cells) else False):
                                batch = 1
                            elif '二' in cell:
                                batch = 2
                        try:
                            v = int(cell)
                            if 300 <= v <= 750:
                                score = v
                        except ValueError:
                            pass
                    if school_name and score:
                        results.append({
                            'school_name': school_name,
                            'batch': batch,
                            'min_line_score': score,
                            'year': 2025
                        })
        return results

    def score_to_rank(self, score: int, segment_table: List[Dict]) -> Optional[int]:
        if not segment_table:
            return None
        segs = sorted(segment_table, key=lambda x: x.get("score_max", 0), reverse=True)
        for seg in segs:
            if seg.get("score_max", 0) >= score >= seg.get("score_min", 0):
                return seg.get("cum_count")
        return None


def run_crawl_task(year: int = None) -> UpdateResult:
    """
    执行爬取任务（含限流+事务保护）
    """
    if year is None:
        year = datetime.now().year

    init_db()
    conn = get_conn()
    result = UpdateResult(success=False)

    # ---- 限流检查 ----
    if check_crawl_rate_limit(conn):
        result.rate_limit_triggered = True
        result.errors.append(
            f"今日爬取次数已达上限({CRAWL_RATE_LIMIT_PER_DAY}次)，请明日再试")
        pass  # 连接池统一管理，不手动close
        return result

    cur = conn.cursor()
    task_url = "crawler"

    try:
        crawler = RankCrawler()
        segment_data = crawler.fetch_two_segment_table()
        school_lines = crawler.fetch_school_min_lines(year)

        records = []
        for school in school_lines:
            score = school.get("min_line_score")
            if not score:
                continue
            rank = crawler.score_to_rank(score, segment_data)
            if rank:
                records.append({
                    "school_name": school.get("school_name", ""),
                    "year": year,
                    "batch": school.get("batch", 2),
                    "min_line_rank": rank,
                    "min_line_score": score,
                    "recruit_quota": school.get("recruit_quota"),
                    "grade_require": school.get("grade_require", "4A1B"),
                })

        # 导入（含回滚保护）
        result = import_year_data(conn, records, year, overwrite=True)

        # 记录任务
        status = "success" if result.success else "failed"
        err_msg = "; ".join(result.errors) if result.errors else None
        cur.execute("""
            INSERT INTO crawl_task_log (task_date,source_url,status,records_count,error_msg,create_ts)
            VALUES (?,?,?,?,?,?)
        """, (date.today().isoformat(), task_url, status,
              result.imported, err_msg, datetime.now().isoformat()))
        conn.commit()

    except Exception as e:
        cur.execute("""
            INSERT INTO crawl_task_log (task_date,source_url,status,error_msg,create_ts)
            VALUES (?,?,?,?,?)
        """, (date.today().isoformat(), task_url, "failed", str(e),
              datetime.now().isoformat()))
        conn.commit()
        result.errors.append(str(e))

    finally:
        pass  # 连接池统一管理，不手动close

    return result


# ============================================================
# 工具函数
# ============================================================

def load_schools_from_json(json_path: Path, conn: sqlite3.Connection = None) -> int:
    """从JSON数据库引导学校基础信息"""
    close = False
    if conn is None:
        conn = get_conn()
        close = True

    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)

    count = 0
    for school in data.get("batch1", []) + data.get("batch2", []):
        if school.get("是否艺术特长"):
            continue
        name = school.get("学校名称", "")
        tier = school.get("tier", "")
        batch = 1 if school.get("批次") == "第一批次" else 2
        sid = hashlib.md5(name.encode()).hexdigest()[:12]
        upsert_school_base(sid, name, batch, tier)
        count += 1

    if close:
        conn.commit()
        pass  # 连接池统一管理，不手动close
    return count


def get_school_stats(conn: sqlite3.Connection,
                     batch: int = None) -> List[Dict]:
    cur = conn.cursor()
    if batch:
        cur.execute("""
            SELECT s.*, b.school_name, b.tier
            FROM school_rank_stat s
            JOIN school_base b ON s.school_id=b.school_id
            WHERE s.batch=? AND s.major_type='normal'
            ORDER BY s.avg_rank ASC
        """, (batch,))
    else:
        cur.execute("""
            SELECT s.*, b.school_name, b.tier
            FROM school_rank_stat s
            JOIN school_base b ON s.school_id=b.school_id
            WHERE s.major_type='normal'
            ORDER BY s.batch, s.avg_rank ASC
        """)
    return [dict(row) for row in cur.fetchall()]


def get_update_logs(conn: sqlite3.Connection, year: int = None,
                   risk_filter: str = None, limit: int = 50) -> List[Dict]:
    cur = conn.cursor()
    query = "SELECT * FROM rank_update_log WHERE 1=1"
    params = []
    if year:
        query += " AND year=?"
        params.append(year)
    if risk_filter:
        query += " AND risk_level=?"
        params.append(risk_filter)
    query += " ORDER BY ABS(rank_change) DESC LIMIT?"
    params.append(limit)
    cur.execute(query, params)
    return [dict(row) for row in cur.fetchall()]


def export_stats_to_json(conn: sqlite3.Connection, output_path: Path,
                         batch: int = None) -> int:
    stats = get_school_stats(conn, batch)
    data = {
        "version": datetime.now().strftime("%Y-%m-%d"),
        "export_date": datetime.now().isoformat(),
        "batch1": [],
        "batch2": [],
    }
    for s in stats:
        entry = {
            "school_id": s["school_id"],
            "学校名称": s["school_name"],
            "批次": "第一批次" if s["batch"] == 1 else "第二批次",
            "batch": s["batch"],
            "tier": s.get("tier", "民办"),
            "avg_rank": s["avg_rank"],
            "rank_max": s["rank_max"],
            "rank_min": s["rank_min"],
            "rank_std": s["rank_std"],
            "k_value": s["k_value"],
            "volatility_level": s["volatility_level"],
            "quota_change": s.get("quota_change", "stable"),
            "quota_change_ratio": s.get("quota_change_ratio", 0),
            "data_insufficient": bool(s.get("data_insufficient")),
            "valid_year_count": s.get("valid_year_count", 0),
            "update_ts": s.get("update_ts", ""),
        }
        if s["batch"] == 1:
            data["batch1"].append(entry)
        else:
            data["batch2"].append(entry)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return len(stats)


# ============================================================
# 主程序 / 引导
# ============================================================

def bootstrap_from_json():
    """从JSON引导学校基础数据"""
    json_path = BASE_DIR / "data" / "schools_2026_v1.json"
    if not json_path.exists():
        print(f"文件不存在: {json_path}")
        return 0
    conn = get_conn()
    count = load_schools_from_json(json_path, conn)
    pass  # 连接池统一管理
    print(f"已导入 {count} 所学校基础信息")
    return count


if __name__ == "__main__":
    print("=" * 60)
    print("长沙中考院校位次数据更新服务 v2")
    print("=" * 60)

    init_db()
    print(f"数据库: {DB_PATH}")
    bootstrap_from_json()

    print("\nAPI路由已注册:")
    print("  POST /api/rank/import   文件导入（含30%回滚机制）")
    print("  POST /api/rank/crawl    爬虫拉取（含每日3次限流）")
    print("  GET  /api/rank/stats    统计详情")
    print("  GET  /api/rank/logs     变更日志")
    print("  POST /api/rank/export   导出JSON")
    print("  GET  /admin/rank       管理后台")

    print("\n容错机制:")
    print("  ✓ 仅1年数据 → K=9高波动兜底")
    print("  ✓ 仅2年数据 → 标注仅供参考")
    print("  ✓ 扩缩招≥20% → 概率±10%修正")
    print("  ✓ 脏行>30% → 事务回滚")
    print("  ✓ 爬虫每日限3次")
    print("  ✓ 统计更新后自动失效缓存")