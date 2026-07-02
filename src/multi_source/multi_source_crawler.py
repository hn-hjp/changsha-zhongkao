#!/usr/bin/env python3
"""
长沙中考数据多源采集系统
模块2: 多源爬虫引擎 - 从多个数据源抓取中考数据

功能：
1. 支持多种数据格式（HTML表格、PDF、JSON、CSV）
2. 智能识别数据内容（分数段、学校录取线、控制线）
3. 数据标准化（统一字段格式）
4. 限流+UA轮换+重试机制
5. 增量抓取（只抓未缓存/过期数据）
"""

import os
import re
import json
import time
import hashlib
import sqlite3
from datetime import datetime, date
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any, Callable
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict
from enum import IntEnum

# ============================================================
# 依赖检测
# ============================================================
try:
    import requests
    _HAS_REQUESTS = True
except ImportError:
    _HAS_REQUESTS = False

try:
    from lxml import html
    _HAS_LXML = True
except ImportError:
    _HAS_LXML = False

try:
    import fitz
    _HAS_PYMUPDF = True
except ImportError:
    try:
        import pymupdf as fitz
        _HAS_PYMUPDF = True
    except ImportError:
        _HAS_PYMUPDF = False


# ============================================================
# 数据结构
# ============================================================

class CrawlStatus(IntEnum):
    """抓取状态"""
    SUCCESS = 0
    PARSE_FAILED = 1
    NETWORK_ERROR = 2
    PARSE_NO_DATA = 3
    BLOCKED = 4     # 被反爬


@dataclass 
class RawRecord:
    """原始抓取记录（标准化之前）"""
    source_id: str
    source_name: str
    url: str
    data_type: int           # DataType枚举
    raw_content: Any         # 原始内容
    content_type: str        # html/pdf/json/csv/text
    timestamp: str = ""
    year: int = 0
    
    # 解析后字段
    parsed: bool = False
    schools: List[Dict] = field(default_factory=list)
    segment_table: List[Dict] = field(default_factory=list)
    control_line: Dict = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)


@dataclass
class NormalizedSchoolRecord:
    """标准化学校录取记录"""
    source_id: str
    source_name: str
    school_name: str
    year: int
    batch: int               # 1=第一批次, 2=第二批次
    min_line_score: Optional[int]   # 最低录取分数
    min_line_rank: Optional[int]    # 最低录取位次
    recruit_quota: Optional[int]    # 招生计划
    grade_require: str = "4A1B"     # 综合素质要求
    class_type: str = "普通班"        # 班型
    tier: str = "民办"               # 梯队
    is_arts: bool = False            # 是否艺术特长
    url: str = ""                    # 来源URL
    confidence: float = 0.0          # 可信度
    raw_score: Optional[int] = None   # 原始分数（如未转换）
    
    def __post_init__(self):
        # 标准化学校名称
        self.school_name = self._normalize_name(self.school_name)
    
    @staticmethod
    def _normalize_name(name: str) -> str:
        """标准化学校名称"""
        if not name:
            return ""
        # 去除多余空白
        name = " ".join(name.split())
        # 常见简称映射
        aliases = {
            "长郡": "长郡中学",
            "雅礼": "雅礼中学",
            "师大附中": "湖南师范大学附属中学",
            "市一中学": "长沙市第一中学",
            "周南": "周南中学",
            "明德": "明德中学",
            "麓山": "麓山国际实验学校",
            "南雅": "南雅中学",
            "地质": "湖南省地质中学",
        }
        for alias, full in aliases.items():
            if name == alias or name.startswith(alias) and len(name) <= 6:
                return full
        return name


@dataclass
class NormalizedSegmentRecord:
    """标准化分段记录"""
    source_id: str
    source_name: str
    year: int
    score_max: int           # 分段最高分
    score_min: int           # 分段最低分
    cum_count: int           # 累计人数
    cum_count_include: Optional[int] = None  # 含预录指标生版
    url: str = ""
    confidence: float = 0.0


# ============================================================
# HTML解析器
# ============================================================

class HTMLTableParser:
    """
    HTML表格解析器
    识别并解析各类中考数据表
    """
    
    def __init__(self):
        self.page_text: str = ""
        self.tree = None
    
    def load(self, html_content: str) -> bool:
        if not _HAS_LXML:
            return False
        try:
            self.tree = html.fromstring(html_content)
            self.page_text = html_content
            return True
        except Exception as e:
            return False
    
    def parse_school_min_lines(self, year: int) -> Tuple[List[Dict], List[str]]:
        """
        解析各校最低录取分数/位次表
        
        典型HTML表格结构：
        | 学校名称 | 批次 | 最低分数 | 最低位次 | 招生计划 |
        
        返回: ([{school_name, batch, min_line_score, min_line_rank, quota}, ...], errors)
        """
        schools = []
        errors = []
        
        if not self.tree:
            return schools, ["HTML未加载"]
        
        try:
            # 策略1: 找包含"学校"关键词的表格
            tables = self.tree.xpath("//table")
            
            for table in tables:
                rows = table.xpath(".//tr")
                if len(rows) < 2:
                    continue
                
                # 分析表头
                header_row = rows[0]
                header_cells = [c.text_content().strip().lower() for c in header_row.xpath(".//th|.//td")]
                
                # 找关键列索引
                col_idx = self._find_columns(header_cells)
                if col_idx is None:
                    continue
                
                school_i = col_idx.get("school", 0)
                batch_i = col_idx.get("batch", 1)
                score_i = col_idx.get("score", 2)
                rank_i = col_idx.get("rank", col_idx.get("位次", -1))
                quota_i = col_idx.get("quota", -1)
                
                for row in rows[1:]:
                    cells = [c.text_content().strip() for c in row.xpath(".//td")]
                    if len(cells) <= max(school_i, score_i):
                        continue
                    
                    try:
                        school_name = cells[school_i] if school_i < len(cells) else ""
                        if not school_name or len(school_name) < 2:
                            continue
                        
                        # 解析批次
                        batch_text = cells[batch_i] if batch_i < len(cells) else ""
                        batch = self._parse_batch(batch_text)
                        
                        # 解析分数
                        score_str = cells[score_i] if score_i < len(cells) else ""
                        score = self._extract_number(score_str)
                        
                        # 解析位次
                        rank = None
                        if rank_i >= 0 and rank_i < len(cells):
                            rank = self._extract_number(cells[rank_i])
                        
                        # 解析计划
                        quota = None
                        if quota_i >= 0 and quota_i < len(cells):
                            quota = self._extract_number(cells[quota_i])
                        
                        if score and score > 0:
                            schools.append({
                                "school_name": school_name,
                                "batch": batch,
                                "min_line_score": score,
                                "min_line_rank": rank,
                                "recruit_quota": quota,
                                "year": year,
                            })
                    except Exception as e:
                        errors.append(f"行解析异常: {e}")
                        continue
            
            # 去重（同名同批次保留最高分）
            seen = {}
            for s in schools:
                key = (s["school_name"], s["batch"])
                if key not in seen or s["min_line_score"] > seen[key].get("min_line_score", 0):
                    seen[key] = s
            schools = list(seen.values())
            
        except Exception as e:
            errors.append(f"表格解析失败: {e}")
        
        return schools, errors
    
    def parse_segment_table(self) -> Tuple[List[Dict], List[str]]:
        """
        解析两分段表
        
        典型格式：
        | 分数段 | 人数 | 累计 |
        | 670-660 | 150 | 200 |
        
        返回: ([{score_max, score_min, cum_count}, ...], errors)
        """
        records = []
        errors = []
        
        if not self.tree:
            return records, ["HTML未加载"]
        
        try:
            tables = self.tree.xpath("//table")
            for table in tables:
                rows = table.xpath(".//tr")
                
                for row in rows:
                    cells = [c.text_content().strip() for c in row.xpath(".//td")]
                    if len(cells) < 2:
                        continue
                    
                    # 匹配分数段模式
                    first_cell = cells[0]
                    last_cell = cells[-1]
                    
                    # 匹配 670-660 格式
                    m = re.search(r"(\d{3})[—–\-~到\s]+(\d{3})", first_cell)
                    if not m:
                        # 尝试 670 660 格式（两个相邻数字）
                        nums = re.findall(r"\b(\d{3})\b", first_cell)
                        if len(nums) >= 2:
                            s1, s2 = int(nums[0]), int(nums[1])
                            if abs(s1 - s2) <= 20:
                                m = (min(s1,s2), max(s1,s2))
                    
                    if m:
                        if isinstance(m, tuple):
                            score_max, score_min = m
                        elif hasattr(m, 'group'):
                            score_max = int(m.group(1))
                            score_min = int(m.group(2))
                        else:
                            score_max, score_min = 0, 0
                        if isinstance(m, tuple):
                            score_max, score_min = m
                        else:
                            score_max = int(m.group(1))
                            score_min = int(m.group(2))
                        
                        # 提取人数
                        count_text = last_cell
                        count = self._extract_number(count_text)
                        
                        if count and 0 < count < 100000:
                            records.append({
                                "score_max": max(score_max, score_min),
                                "score_min": min(score_max, score_min),
                                "cum_count": count,
                            })
            
            # 去重+排序
            seen = set()
            unique = []
            for r in records:
                key = (r["score_max"], r["score_min"])
                if key not in seen:
                    seen.add(key)
                    unique.append(r)
            unique.sort(key=lambda x: x["score_max"], reverse=True)
            records = unique
            
        except Exception as e:
            errors.append(f"分段表解析失败: {e}")
        
        return records, errors
    
    def _find_columns(self, headers: List[str]) -> Optional[Dict[str, int]]:
        """从表头找出关键列的索引"""
        col_map = {}
        header_str = " ".join(headers)
        
        # 学校名列
        for i, h in enumerate(headers):
            h_lower = h.lower()
            if any(kw in h_lower for kw in ["学校", "名称", "name"]):
                col_map["school"] = i
                break
        
        # 批次
        for i, h in enumerate(headers):
            if any(kw in h for kw in ["批次", "批", "batch"]):
                col_map["batch"] = i
                break
        
        # 分数
        for i, h in enumerate(headers):
            h_lower = h.lower()
            if any(kw in h_lower for kw in ["分数", "分", "score", "最低"]):
                col_map["score"] = i
                break
        
        # 位次
        for i, h in enumerate(headers):
            h_lower = h.lower()
            if any(kw in h_lower for kw in ["位次", "排名", "rank", "次序"]):
                col_map["rank"] = i
                break
        
        # 计划
        for i, h in enumerate(headers):
            h_lower = h.lower()
            if any(kw in h_lower for kw in ["计划", "招生", "quota"]):
                col_map["quota"] = i
                break
        
        # 必须有学校和分数
        if "school" not in col_map or "score" not in col_map:
            return None
        
        # 默认批次=2（第二批次）
        if "batch" not in col_map:
            col_map["batch"] = 1  # 默认第一批次
        
        return col_map
    
    def _parse_batch(self, text: str) -> int:
        """解析批次文本"""
        text = str(text)
        if any(c in text for c in ["一", "1", "第1", "一批"]):
            return 1
        return 2
    
    @staticmethod
    def _extract_number(text: str) -> Optional[int]:
        """从文本中提取数字"""
        if not text:
            return None
        text = str(text).strip()
        # 去掉逗号
        text = text.replace(",", "").replace("，", "")
        nums = re.findall(r"\d+", text)
        if nums:
            return int(nums[0])
        return None


# ============================================================
# PDF解析器
# ============================================================

class PDFParser:
    """
    PDF文件解析器
    支持：文字PDF表格、图片型PDF（OCR需额外依赖）
    """
    
    def parse_bytes(self, data: bytes) -> Tuple[List[Dict], List[str]]:
        """解析PDF字节数据"""
        if not _HAS_PYMUPDF:
            return [], ["未安装pymupdf，请运行: pip install pymupdf"]
        
        records = []
        errors = []
        
        try:
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp.write(data)
                tmp_path = tmp.name
            
            records, errors = self.parse_file(Path(tmp_path))
            os.unlink(tmp_path)
            
        except Exception as e:
            errors.append(f"PDF解析失败: {e}")
        
        return records, errors
    
    def parse_file(self, pdf_path: Path) -> Tuple[List[Dict], List[str]]:
        """解析PDF文件，返回分段表"""
        if not _HAS_PYMUPDF:
            return [], ["pymupdf未安装"]
        
        records = []
        errors = []
        
        try:
            doc = fitz.open(str(pdf_path))
            
            for page_num, page in enumerate(doc):
                text = page.get_text("text", flags=fitz.TEXT_PRESERVE_WHITESPACE)
                
                # 解析每页文本
                page_records, page_errors = self._parse_text(text)
                records.extend(page_records)
                errors.extend(page_errors)
                
                # 如果页面是图片，尝试OCR（需要pytesseract，这里仅提示）
                image_list = page.get_images()
                if image_list and not records:
                    errors.append(f"第{page_num+1}页可能为图片型PDF，需要OCR支持")
            
            doc.close()
            
            # 去重+排序
            seen = set()
            unique = []
            for r in records:
                key = (r["score_max"], r["score_min"])
                if key not in seen:
                    seen.add(key)
                    unique.append(r)
            unique.sort(key=lambda x: x["score_max"], reverse=True)
            records = unique
            
        except Exception as e:
            errors.append(f"PDF文件解析失败: {e}")
        
        return records, errors
    
    def _parse_text(self, text: str) -> Tuple[List[Dict], List[str]]:
        """从PDF文本中解析分段表"""
        records = []
        errors = []
        lines = text.split("\n")
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # 匹配分数段
            # 格式: 670-660    150  或者  670-660  150人
            patterns = [
                r"(\d{3})\s*[-—–~到]\s*(\d{3})\s+(\d{4,6})",  # 670-660  1500
                r"(\d{3})\s*[-—–~到]\s*(\d{3})\s+(\d{3})",    # 670-660  150
            ]
            
            matched = False
            for pattern in patterns:
                m = re.search(pattern, line)
                if m:
                    score_max = int(m.group(1))
                    score_min = int(m.group(2))
                    count = int(re.sub(r"[^\d]", "", m.group(3)))
                    
                    if 200 <= score_min <= score_max <= 750 and 0 < count < 100000:
                        records.append({
                            "score_max": max(score_max, score_min),
                            "score_min": min(score_max, score_min),
                            "cum_count": count,
                        })
                        matched = True
                        break
            
            # 如果没有匹配，尝试找独立的数字组
            if not matched:
                nums = re.findall(r"\b(\d{3})\b", line)
                counts = re.findall(r"\b(\d{4,6})\b", line)
                if len(nums) >= 2 and counts:
                    try:
                        s1, s2 = int(nums[0]), int(nums[1])
                        c = int(counts[0])
                        if 200 <= min(s1,s2) and abs(s1-s2) <= 20 and 0 < c < 100000:
                            records.append({
                                "score_max": max(s1, s2),
                                "score_min": min(s1, s2),
                                "cum_count": c,
                            })
                    except:
                        pass
        
        return records, errors


# ============================================================
# 多源爬虫
# ============================================================

class MultiSourceCrawler:
    """
    多源爬虫引擎
    从多个数据源并行抓取数据
    
    设计原则：
    1. 每个源独立抓取+解析
    2. 结果统一标准化
    3. 不重复抓取相同内容（URL哈希去重）
    """
    
    # 请求配置
    REQUEST_CONFIG = {
        "rate_limit_min": 2.0,    # 最小请求间隔（秒）
        "rate_limit_max": 5.0,    # 最大请求间隔
        "max_retries": 3,
        "timeout": 30,
        "max_workers": 4,        # 并行线程数
    }
    
    USER_AGENTS = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/604.1",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    ]
    
    def __init__(self, source_registry=None):
        self.source_registry = source_registry
        self.session = None
        self.ua_index = 0
        self.last_request_time = 0.0
        self.request_count = 0
        
        # URL去重缓存
        self._url_cache: set = set()
    
    def _new_session(self):
        """创建新会话"""
        import requests
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        })
    
    def _get_headers(self) -> Dict:
        ua = self.USER_AGENTS[self.ua_index % len(self.USER_AGENTS)]
        self.ua_index += 1
        return {"User-Agent": ua}
    
    def _rate_limit(self):
        """请求间隔控制"""
        import random
        interval = random.uniform(
            self.REQUEST_CONFIG["rate_limit_min"],
            self.REQUEST_CONFIG["rate_limit_max"]
        )
        elapsed = time.time() - self.last_request_time
        if elapsed < interval:
            time.sleep(interval - elapsed)
        self.last_request_time = time.time()
        self.request_count += 1
    
    def crawl_url(self, url: str, source_id: str = "", source_name: str = "") -> RawRecord:
        """
        抓取单个URL
        自动识别内容类型并解析
        """
        if not _HAS_REQUESTS:
            return RawRecord(
                source_id=source_id, source_name=source_name, url=url,
                data_type=0, raw_content=None, content_type="none",
                errors=["requests库未安装"]
            )
        
        # URL去重
        url_hash = hashlib.md5(url.encode()).hexdigest()[:16]
        if url_hash in self._url_cache:
            return RawRecord(
                source_id=source_id, source_name=source_name, url=url,
                data_type=0, raw_content=None, content_type="none",
                errors=["URL已抓取过，跳过"]
            )
        self._url_cache.add(url_hash)
        
        self._rate_limit()
        
        if self.session is None:
            self._new_session()
        
        record = RawRecord(
            source_id=source_id,
            source_name=source_name,
            url=url,
            data_type=0,
            raw_content=None,
            content_type="unknown",
            timestamp=datetime.now().isoformat(),
        )
        
        try:
            resp = self.session.get(url, headers=self._get_headers(),
                                   timeout=self.REQUEST_CONFIG["timeout"],
                                   allow_redirects=True)
            
            if resp.status_code == 403:
                record.errors.append(f"HTTP 403 被禁止访问")
                return record
            
            if resp.status_code == 404:
                record.errors.append(f"HTTP 404 页面不存在")
                return record
            
            if resp.status_code != 200:
                record.errors.append(f"HTTP {resp.status_code}")
                return record
            
            # 识别内容类型
            content_type = resp.headers.get("Content-Type", "").lower()
            
            if "pdf" in content_type or resp.content[:4] == b"%PDF":
                record.content_type = "pdf"
                record.raw_content = resp.content
                record.data_type = 0  # 分段表
                # 解析PDF
                parser = PDFParser()
                seg_records, parse_errors = parser.parse_bytes(resp.content)
                record.segment_table = seg_records
                record.errors.extend(parse_errors)
                record.parsed = len(seg_records) > 0
                
            elif "html" in content_type or "<html" in resp.text.lower():
                record.content_type = "html"
                record.raw_content = resp.text
                # 解析HTML
                html_parser = HTMLTableParser()
                if html_parser.load(resp.text):
                    # 先尝试分段表
                    segs, seg_errors = html_parser.parse_segment_table()
                    if segs:
                        record.segment_table = segs
                        record.data_type = 0
                        record.parsed = True
                    else:
                        # 尝试学校录取线
                        schools, sch_errors = html_parser.parse_school_min_lines(datetime.now().year)
                        record.schools = schools
                        record.data_type = 1
                        record.errors.extend(sch_errors)
                        record.parsed = len(schools) > 0
                else:
                    record.errors.append("HTML解析失败")
            
            else:
                record.content_type = "unknown"
                record.errors.append(f"未知内容类型: {content_type}")
            
        except Exception as e:
            record.errors.append(f"抓取异常: {str(e)[:80]}")
        
        return record
    
    def crawl_source(self, source, year: int = None) -> List[RawRecord]:
        """
        从指定数据源抓取
        source: DataSource对象
        返回: RawRecord列表
        """
        if year is None:
            year = datetime.now().year
        
        records = []
        url = source.url_pattern
        
        # 构造年份URL（如果pattern支持）
        url_year = url.replace("2025", str(year)).replace("2024", str(year-1))
        
        record = self.crawl_url(url_year, source.source_id, source.name)
        record.year = year
        records.append(record)
        
        # 如果有历史回填需求，抓取近年数据
        for y in [year - 1, year - 2]:
            url_hist = url.replace(str(year), str(y)).replace("2025", str(y))
            if url_hist != url_year:
                rec = self.crawl_url(url_hist, source.source_id, source.name)
                rec.year = y
                records.append(rec)
        
        return records
    
    def crawl_all_sources(self, sources: List, year: int = None,
                         progress_callback: Callable = None) -> Dict[str, List[RawRecord]]:
        """
        并行抓取所有数据源
        
        返回: {source_id: [RawRecord, ...]}
        """
        if year is None:
            year = datetime.now().year
        
        results: Dict[str, List[RawRecord]] = {}
        total = len(sources)
        
        with ThreadPoolExecutor(max_workers=self.REQUEST_CONFIG["max_workers"]) as executor:
            futures = {}
            for source in sources:
                fut = executor.submit(self.crawl_source, source, year)
                futures[fut] = source
            
            for i, fut in enumerate(as_completed(futures)):
                source = futures[fut]
                try:
                    records = fut.result()
                    results[source.source_id] = records
                    
                    # 统计
                    success = sum(1 for r in records if r.parsed)
                    print(f"[Crawler] {source.name}: {success}/{len(records)} 成功")
                    
                    if progress_callback:
                        progress_callback(i + 1, total, source.name)
                        
                except Exception as e:
                    print(f"[Crawler] {source.name} 异常: {e}")
                    results[source.source_id] = []
        
        return results
    
    def normalize_school_records(self, raw_records: List[RawRecord], 
                                  default_year: int = None) -> List[NormalizedSchoolRecord]:
        """
        将RawRecord标准化为NormalizedSchoolRecord
        """
        normalized = []
        
        for raw in raw_records:
            if not raw.schools:
                continue
            
            for school_data in raw.schools:
                try:
                    ns = NormalizedSchoolRecord(
                        source_id=raw.source_id,
                        source_name=raw.source_name,
                        school_name=school_data.get("school_name", ""),
                        year=school_data.get("year", raw.year or default_year or datetime.now().year),
                        batch=school_data.get("batch", 2),
                        min_line_score=school_data.get("min_line_score"),
                        min_line_rank=school_data.get("min_line_rank"),
                        recruit_quota=school_data.get("recruit_quota"),
                        url=raw.url,
                        confidence=0.5,  # 待交叉验证后更新
                    )
                    normalized.append(ns)
                except Exception as e:
                    continue
        
        return normalized
    
    def normalize_segment_records(self, raw_records: List[RawRecord],
                                   default_year: int = None) -> List[NormalizedSegmentRecord]:
        """将RawRecord中的分段表标准化"""
        normalized = []
        
        for raw in raw_records:
            if not raw.segment_table:
                continue
            
            for seg in raw.segment_table:
                try:
                    ns = NormalizedSegmentRecord(
                        source_id=raw.source_id,
                        source_name=raw.source_name,
                        year=raw.year or default_year or datetime.now().year,
                        score_max=seg.get("score_max", 0),
                        score_min=seg.get("score_min", 0),
                        cum_count=seg.get("cum_count", 0),
                        url=raw.url,
                        confidence=0.5,
                    )
                    normalized.append(ns)
                except:
                    continue
        
        return normalized


# ============================================================
# 入口测试
# ============================================================

if __name__ == "__main__":
    print("=" * 60)
    print("多源爬虫引擎")
    print("=" * 60)
    
    print(f"\n依赖检测:")
    print(f"  requests: {'✅' if _HAS_REQUESTS else '❌'}")
    print(f"  lxml: {'✅' if _HAS_LXML else '❌'}")
    print(f"  pymupdf: {'✅' if _HAS_PYMUPDF else '❌'}")
    print(f"  线程池: ✅")
    
    if not _HAS_REQUESTS:
        print("\n❌ 缺少requests库，无法运行爬虫")
        print("  安装: pip install requests lxml pymupdf")
    else:
        # 简单测试URL抓取
        crawler = MultiSourceCrawler()
        print("\n请提供测试URL进行抓取测试")
        print("用法: crawler.crawl_url('https://...')")
