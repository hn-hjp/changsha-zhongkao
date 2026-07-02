#!/usr/bin/env python3
"""
SQLite数据仓库层 - 高考升学率数据持久化
支持2023/2024/2025/2026届，普通班和学校整体两类数据
"""

import sqlite3
import json
import threading
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple
from contextlib import contextmanager

from .models import CollegeRateData, VerificationRecord, normalize_school_name


DB_PATH = Path(__file__).parent.parent.parent / "data" / "college_data.db"


class CollegeDataDB:
    """高考升学率数据库"""
    
    _local = threading.local()
    
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
    
    @property
    def conn(self) -> sqlite3.Connection:
        """线程安全的数据库连接"""
        if not hasattr(self._local, 'conn') or self._local.conn is None:
            self._local.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._local.conn.row_factory = sqlite3.Row
        return self._local.conn
    
    @contextmanager
    def get_cursor(self):
        """自动提交/回滚的游标上下文"""
        cursor = self.conn.cursor()
        try:
            yield cursor
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            cursor.close()
    
    def _init_db(self):
        """初始化表结构"""
        with self.get_cursor() as cur:
            # 主数据表：升学率数据
            cur.execute("""
                CREATE TABLE IF NOT EXISTS college_rate_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_name TEXT NOT NULL,
                    school_name_alias TEXT DEFAULT '',
                    year INTEGER NOT NULL,
                    class_type TEXT NOT NULL DEFAULT '学校整体',
                    yiben_rate REAL,
                    tekong_rate REAL,
                    benke_rate REAL,
                    gaokao_count INTEGER,
                    yiken_count INTEGER,
                    tekong_count INTEGER,
                    top_school_count INTEGER,
                    remarks TEXT DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    sources TEXT DEFAULT '[]',
                    confidence REAL DEFAULT 0.0,
                    verified INTEGER DEFAULT 0,
                    verification_notes TEXT DEFAULT '',
                    raw_data TEXT DEFAULT '{}',
                    crawl_time TEXT NOT NULL,
                    update_time TEXT NOT NULL,
                    expire_time TEXT DEFAULT '',
                    UNIQUE(school_name, year, class_type, source)
                )
            """)
            
            # 交叉验证记录表
            cur.execute("""
                CREATE TABLE IF NOT EXISTS verification_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_name TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    class_type TEXT NOT NULL DEFAULT '学校整体',
                    sources_checked TEXT DEFAULT '[]',
                    source_data TEXT DEFAULT '{}',
                    consensus_yiben REAL,
                    consensus_tekong REAL,
                    std_yiben REAL DEFAULT 0.0,
                    std_tekong REAL DEFAULT 0.0,
                    confidence REAL DEFAULT 0.0,
                    verification_status TEXT DEFAULT 'pending',
                    anomalies TEXT DEFAULT '[]',
                    need_manual_review INTEGER DEFAULT 0,
                    verified_at TEXT,
                    verified_by TEXT DEFAULT 'system',
                    UNIQUE(school_name, year, class_type)
                )
            """)
            
            # 数据源采集记录表（追踪哪些学校已经采集过）
            cur.execute("""
                CREATE TABLE IF NOT EXISTS crawl_status (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_name TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    last_crawl_time TEXT,
                    next_crawl_time TEXT,
                    crawl_count INTEGER DEFAULT 0,
                    error_message TEXT DEFAULT '',
                    UNIQUE(school_name, year, source)
                )
            """)
            
            # 人工复核队列
            cur.execute("""
                CREATE TABLE IF NOT EXISTS manual_review_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_name TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    class_type TEXT DEFAULT '学校整体',
                    reason TEXT NOT NULL,
                    raw_data TEXT DEFAULT '{}',
                    priority INTEGER DEFAULT 5,
                    status TEXT DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    reviewed_by TEXT,
                    review_notes TEXT DEFAULT ''
                )
            """)
            
            # 创建索引加速查询
            cur.execute("CREATE INDEX IF NOT EXISTS idx_rate_school_year ON college_rate_data(school_name, year)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_rate_year ON college_rate_data(year)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_verification_school_year ON verification_records(school_name, year)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_crawl_status ON crawl_status(school_name, year)")
    
    # ============================================================
    # 升学率数据 CRUD
    # ============================================================
    
    def upsert_rate_data(self, data: CollegeRateData) -> int:
        """
        插入或更新升学率数据
        返回：新增数据条数
        """
        with self.get_cursor() as cur:
            cur.execute("""
                INSERT INTO college_rate_data (
                    school_name, school_name_alias, year, class_type,
                    yiben_rate, tekong_rate, benke_rate,
                    gaokao_count, yiken_count, tekong_count, top_school_count, remarks,
                    source, sources, confidence, verified, verification_notes,
                    raw_data, crawl_time, update_time, expire_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(school_name, year, class_type, source) DO UPDATE SET
                    yiben_rate = COALESCE(excluded.yiben_rate, yiben_rate),
                    tekong_rate = COALESCE(excluded.tekong_rate, tekong_rate),
                    benke_rate = COALESCE(excluded.benke_rate, benke_rate),
                    gaokao_count = COALESCE(excluded.gaokao_count, gaokao_count),
                    yiken_count = COALESCE(excluded.yiken_count, yiken_count),
                    tekong_count = COALESCE(excluded.tekong_count, tekong_count),
                    top_school_count = COALESCE(excluded.top_school_count, top_school_count),
                    remarks = COALESCE(excluded.remarks, remarks),
                    sources = excluded.sources,
                    confidence = MAX(confidence, excluded.confidence),
                    raw_data = excluded.raw_data,
                    update_time = excluded.update_time
            """, (
                data.school_name,
                normalize_school_name(data.school_name),
                data.year,
                data.class_type,
                data.yiben_rate,
                data.tekong_rate,
                data.benke_rate,
                data.gaokao_count,
                data.yiken_count,
                data.tekong_count,
                data.top_school_count,
                data.remarks,
                data.source,
                json.dumps(data.sources, ensure_ascii=False),
                data.confidence,
                1 if data.verified else 0,
                data.verification_notes,
                json.dumps(data.raw_data, ensure_ascii=False),
                data.crawl_time,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                data.expire_time
            ))
            return cur.lastrowid or 0
    
    def get_rate_data(self, school_name: str, year: int, 
                      class_type: str = "学校整体") -> Optional[CollegeRateData]:
        """获取最佳可用数据（优先高可信度+已验证的）"""
        school = normalize_school_name(school_name)
        with self.get_cursor() as cur:
            cur.execute("""
                SELECT * FROM college_rate_data 
                WHERE (school_name = ? OR school_name_alias = ?)
                  AND year = ? AND class_type = ?
                ORDER BY confidence DESC, verified DESC, update_time DESC
                LIMIT 1
            """, (school, school, year, class_type))
            row = cur.fetchone()
            if row:
                return self._row_to_rate_data(row)
            return None
    
    def get_all_rates_for_school(self, school_name: str, 
                                  years: List[int] = None) -> List[CollegeRateData]:
        """获取某学校所有年份数据"""
        school = normalize_school_name(school_name)
        sql = """
            SELECT * FROM college_rate_data 
            WHERE (school_name = ? OR school_name_alias = ?)
        """
        params = [school, school]
        if years:
            placeholders = ','.join(['?'] * len(years))
            sql += f" AND year IN ({placeholders})"
            params.extend(years)
        sql += " ORDER BY year DESC, confidence DESC"
        
        with self.get_cursor() as cur:
            cur.execute(sql, params)
            return [self._row_to_rate_data(row) for row in cur.fetchall()]
    
    def get_multi_source_data(self, school_name: str, year: int,
                               class_type: str = "学校整体") -> List[CollegeRateData]:
        """获取某学校某年的所有来源数据（用于交叉验证）"""
        school = normalize_school_name(school_name)
        with self.get_cursor() as cur:
            cur.execute("""
                SELECT * FROM college_rate_data 
                WHERE (school_name = ? OR school_name_alias = ?)
                  AND year = ? AND class_type = ?
                ORDER BY confidence DESC
            """, (school, school, year, class_type))
            return [self._row_to_rate_data(row) for row in cur.fetchall()]
    
    def _row_to_rate_data(self, row: sqlite3.Row) -> CollegeRateData:
        """Row -> CollegeRateData"""
        return CollegeRateData(
            id=row['id'],
            school_name=row['school_name'],
            school_name_alias=row['school_name_alias'],
            year=row['year'],
            class_type=row['class_type'],
            yiben_rate=row['yiben_rate'],
            tekong_rate=row['tekong_rate'],
            benke_rate=row['benke_rate'],
            gaokao_count=row['gaokao_count'],
            yiken_count=row['yiken_count'],
            tekong_count=row['tekong_count'],
            top_school_count=row['top_school_count'],
            remarks=row['remarks'] or '',
            source=row['source'],
            sources=json.loads(row['sources'] or '[]'),
            confidence=row['confidence'] or 0.0,
            verified=bool(row['verified']),
            verification_notes=row['verification_notes'] or '',
            raw_data=json.loads(row['raw_data'] or '{}'),
            crawl_time=row['crawl_time'],
            update_time=row['update_time'],
            expire_time=row['expire_time'] or ''
        )
    
    # ============================================================
    # 验证记录
    # ============================================================
    
    def upsert_verification(self, v: VerificationRecord):
        """保存交叉验证结果"""
        with self.get_cursor() as cur:
            cur.execute("""
                INSERT INTO verification_records (
                    school_name, year, class_type,
                    sources_checked, source_data,
                    consensus_yiben, consensus_tekong,
                    std_yiben, std_tekong,
                    confidence, verification_status,
                    anomalies, need_manual_review,
                    verified_at, verified_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(school_name, year, class_type) DO UPDATE SET
                    sources_checked = excluded.sources_checked,
                    source_data = excluded.source_data,
                    consensus_yiben = excluded.consensus_yiben,
                    consensus_tekong = excluded.consensus_tekong,
                    std_yiben = excluded.std_yiben,
                    std_tekong = excluded.std_tekong,
                    confidence = excluded.confidence,
                    verification_status = excluded.verification_status,
                    anomalies = excluded.anomalies,
                    need_manual_review = excluded.need_manual_review,
                    verified_at = excluded.verified_at,
                    verified_by = excluded.verified_by
            """, (
                v.school_name, v.year, v.class_type,
                json.dumps(v.sources_checked, ensure_ascii=False),
                json.dumps(v.source_data, ensure_ascii=False),
                v.consensus_yiben, v.consensus_tekong,
                v.std_yiben, v.std_tekong,
                v.confidence, v.verification_status,
                json.dumps(v.anomalies, ensure_ascii=False),
                1 if v.need_manual_review else 0,
                v.verified_at, v.verified_by
            ))
    
    def get_verification(self, school_name: str, year: int, 
                         class_type: str = "学校整体") -> Optional[VerificationRecord]:
        school = normalize_school_name(school_name)
        with self.get_cursor() as cur:
            cur.execute("""
                SELECT * FROM verification_records
                WHERE school_name = ? AND year = ? AND class_type = ?
            """, (school, year, class_type))
            row = cur.fetchone()
            if row:
                return self._row_to_verification(row)
            return None
    
    def _row_to_verification(self, row: sqlite3.Row) -> VerificationRecord:
        return VerificationRecord(
            school_name=row['school_name'],
            year=row['year'],
            class_type=row['class_type'],
            sources_checked=json.loads(row['sources_checked'] or '[]'),
            source_data=json.loads(row['source_data'] or '{}'),
            consensus_yiben=row['consensus_yiben'],
            consensus_tekong=row['consensus_tekong'],
            std_yiben=row['std_yiben'] or 0.0,
            std_tekong=row['std_tekong'] or 0.0,
            confidence=row['confidence'] or 0.0,
            verification_status=row['verification_status'] or 'pending',
            anomalies=json.loads(row['anomalies'] or '[]'),
            need_manual_review=bool(row['need_manual_review']),
            verified_at=row['verified_at'] or '',
            verified_by=row['verified_by'] or 'system'
        )
    
    # ============================================================
    # 采集状态追踪
    # ============================================================
    
    def update_crawl_status(self, school_name: str, year: int, source: str,
                            status: str, error_message: str = ""):
        """更新采集状态"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.get_cursor() as cur:
            cur.execute("""
                INSERT INTO crawl_status (school_name, year, source, status, 
                                         last_crawl_time, crawl_count, error_message)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(school_name, year, source) DO UPDATE SET
                    status = excluded.status,
                    last_crawl_time = excluded.last_crawl_time,
                    crawl_count = crawl_count + 1,
                    error_message = excluded.error_message
            """, (school_name, year, source, status, now, error_message))
    
    # ============================================================
    # 统计 & 查询
    # ============================================================
    
    def get_stats(self) -> Dict[str, Any]:
        """获取数据库统计信息"""
        with self.get_cursor() as cur:
            cur.execute("SELECT COUNT(*) as total FROM college_rate_data")
            total = cur.fetchone()['total']
            
            cur.execute("SELECT year, COUNT(*) as cnt FROM college_rate_data GROUP BY year ORDER BY year")
            by_year = {str(r['year']): r['cnt'] for r in cur.fetchall()}
            
            cur.execute("SELECT class_type, COUNT(*) as cnt FROM college_rate_data GROUP BY class_type")
            by_type = {r['class_type']: r['cnt'] for r in cur.fetchall()}
            
            cur.execute("SELECT source, COUNT(*) as cnt FROM college_rate_data GROUP BY source ORDER BY cnt DESC")
            by_source = {r['source']: r['cnt'] for r in cur.fetchall()}
            
            cur.execute("SELECT COUNT(*) as cnt FROM college_rate_data WHERE verified = 1")
            verified = cur.fetchone()['cnt']
            
            return {
                "total_records": total,
                "by_year": by_year,
                "by_class_type": by_type,
                "by_source": by_source,
                "verified_count": verified
            }


# 全局单例
_db_instance: Optional[CollegeDataDB] = None

def get_db() -> CollegeDataDB:
    global _db_instance
    if _db_instance is None:
        _db_instance = CollegeDataDB()
    return _db_instance
