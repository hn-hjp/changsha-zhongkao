#!/usr/bin/env python3
"""
长沙中考数据多源采集系统
模块1: 数据源发现器 - 全网搜索发现可用的中考数据来源

功能：
1. 搜索全网发现长沙中考数据源（不止教育局官网）
2. 自动探测数据源可用性
3. 维护数据源注册表（带优先级和成功率）
4. 支持来源类型：官方、媒体、论坛、公众号、考生家长分享

来源优先级（可信度）：
  P0=官方政府 > P1=权威媒体 > P2=教育平台 > P3=家长论坛 > P4=社交媒体
"""

import os
import re
import json
import time
import hashlib
import sqlite3
from datetime import datetime, date
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass, field
from enum import IntEnum
from collections import defaultdict

# ============================================================
# 依赖
# ============================================================
try:
    import requests
    _HAS_REQUESTS = True
except ImportError:
    _HAS_REQUESTS = False


# ============================================================
# 常量配置
# ============================================================

class SourcePriority(IntEnum):
    """数据源优先级（数字越小越可信）"""
    OFFICIAL_GOV = 0      # 政府官网
    OFFICIAL_MOE = 1     # 教育厅/教育局
    AUTHORITY_MEDIA = 2   # 权威媒体（官网）
    EDU_PLATFORM = 3      # 教育平台（家长100等）
    LOCAL_MEDIA = 4      # 本地媒体（晚报、都市报）
    FORUM = 5            # 家长/考生论坛
    SOCIAL = 6           # 社交媒体（微博/微信/小红书）
    UNKNOWN = 7          # 未知来源


class DataType(IntEnum):
    """数据类型"""
    SEGMENT_TABLE = 0     # 两分段表
    SCHOOL_MIN_LINE = 1   # 各校最低录取分/位次
    CONTROL_LINE = 2      # 控制线
    RANK_ANNOUNCE = 3     # 录取排名公告
    RAW_SCORE = 4        # 原始成绩


@dataclass
class DataSource:
    """数据源描述"""
    source_id: str
    name: str            # 显示名称
    url_pattern: str     # URL模式（支持通配符*）
    priority: int        # SourcePriority枚举值
    data_type: int       # DataType枚举值
    enabled: bool = True
    success_count: int = 0    # 成功次数
    fail_count: int = 0       # 失败次数
    last_check: str = ""      # 上次检测时间
    last_success: str = ""    # 上次成功时间
    avg_response_time: float = 0.0  # 平均响应时间
    reliability_score: float = 0.0  # 可靠度评分(0-100)
    note: str = ""       # 备注
    
    def success_rate(self) -> float:
        total = self.success_count + self.fail_count
        return self.success_count / total if total > 0 else 0.0


# ============================================================
# 预配置数据源注册表
# ============================================================

def get_builtin_sources() -> List[DataSource]:
    """
    内置数据源注册表
    包含已知的长沙中考数据来源
    """
    sources = [
        # ===== 政府官方 =====
        DataSource(
            source_id="jyj_changsha",
            name="长沙市教育局官网",
            url_pattern="http://jyj.changsha.gov.cn/**/zk*/**/*.htm",
            priority=SourcePriority.OFFICIAL_GOV,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="官方权威来源，优先采用"
        ),
        DataSource(
            source_id="jyj_changsha_seg",
            name="长沙市教育局两分段表",
            url_pattern="http://jyj.changsha.gov.cn/**/zk*/**/*分段*.htm",
            priority=SourcePriority.OFFICIAL_GOV,
            data_type=DataType.SEGMENT_TABLE,
            note="官方发布的两分段表"
        ),
        DataSource(
            source_id="hunan_edu",
            name="湖南省教育厅",
            url_pattern="https://jyt.hunan.gov.cn/**/zk*/**/*.htm",
            priority=SourcePriority.OFFICIAL_MOE,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="可能转载长沙数据"
        ),
        
        # ===== 权威媒体 =====
        DataSource(
            source_id="changsha_qili",
            name="长沙晚报电子版",
            url_pattern="https://www.icswb.com/**/zk*/**/*.htm",
            priority=SourcePriority.AUTHORITY_MEDIA,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="本地权威媒体，通常会刊登完整数据"
        ),
        DataSource(
            source_id="xxsb",
            name="潇湘晨报",
            url_pattern="https://www.xxcb.cn/**/zk*/**/*.htm",
            priority=SourcePriority.AUTHORITY_MEDIA,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="本地都市媒体"
        ),
        
        # ===== 教育平台 =====
        DataSource(
            source_id="jiazhang100",
            name="家长100-长沙中考",
            url_pattern="https://www.jiazhang100.cn/**/changsha/zhongkao/**",
            priority=SourcePriority.EDU_PLATFORM,
            data_type=DataType.RANK_ANNOUNCE,
            note="知名家长论坛，数据来源于家长分享"
        ),
        DataSource(
            source_id="zhongkao_com",
            name="中考网-长沙站",
            url_pattern="https://www.zhongkao.com/**/cs/**/*.htm",
            priority=SourcePriority.EDU_PLATFORM,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="全国中考平台，有长沙栏目"
        ),
        
        # ===== 本地媒体 =====
        DataSource(
            source_id="rednet_changsha",
            name="红网长沙站",
            url_pattern="https://cs.rednet.cn/**/zk*/**/*.htm",
            priority=SourcePriority.LOCAL_MEDIA,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="湖南红网，长沙分站"
        ),
        DataSource(
            source_id="sina_hunan",
            name="新浪湖南",
            url_pattern="https://hunan.sina.com.cn/**/zk*/**/*.htm",
            priority=SourcePriority.LOCAL_MEDIA,
            data_type=DataType.SCHOOL_MIN_LINE,
            note="门户站地方站"
        ),
        
        # ===== 论坛社区 =====
        DataSource(
            source_id="hunanbbs",
            name="湖南人在服务端",
            url_pattern="https://www.hunan.org/**/zk*/**/*.htm",
            priority=SourcePriority.FORUM,
            data_type=DataType.RANK_ANNOUNCE,
            note="本地化论坛"
        ),
        DataSource(
            source_id="baidutieba_zhongkao",
            name="百度贴吧-长沙中考吧",
            url_pattern="https://tieba.baidu.com/**/长沙中考",
            priority=SourcePriority.FORUM,
            data_type=DataType.RAW_SCORE,
            note="考生家长讨论，信息混杂但量大"
        ),
        
        # ===== 补充官方源 =====
        DataSource(
            source_id="changsha_gov_news",
            name="长沙市政府网",
            url_pattern="https://www.changsha.gov.cn/**/zk*/**/*.htm",
            priority=SourcePriority.OFFICIAL_GOV,
            data_type=DataType.CONTROL_LINE,
            note="市政府网站可能转载"
        ),
    ]
    return sources


# ============================================================
# 数据源管理器
# ============================================================

class SourceRegistry:
    """
    数据源注册表管理器
    职责：
    1. 维护数据源列表（内置+用户添加）
    2. 探测数据源可用性
    3. 更新成功率统计
    4. 根据优先级排序返回可用源
    """
    
    DB_TABLE = """
        CREATE TABLE IF NOT EXISTS source_registry (
            source_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            url_pattern TEXT,
            priority INTEGER DEFAULT 7,
            data_type INTEGER DEFAULT 0,
            enabled INTEGER DEFAULT 1,
            success_count INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            last_check TEXT,
            last_success TEXT,
            avg_response_time REAL DEFAULT 0.0,
            reliability_score REAL DEFAULT 0.0,
            note TEXT,
            is_builtin INTEGER DEFAULT 0
        )
    """
    
    def __init__(self, db_path: str = None):
        if db_path is None:
            base_dir = Path(__file__).parent.parent.parent / "data"
            os.makedirs(base_dir, exist_ok=True)
            db_path = str(base_dir / "source_registry.db")
        self.db_path = db_path
        self._init_db()
    
    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(self.DB_TABLE)
        # 插入内置源（如果不存在）
        builtin_sources = get_builtin_sources()
        for s in builtin_sources:
            conn.execute("""
                INSERT OR IGNORE INTO source_registry 
                (source_id,name,url_pattern,priority,data_type,enabled,note,is_builtin)
                VALUES (?,?,?,?,?,?,?,1)
            """, (s.source_id,s.name,s.url_pattern,s.priority,s.data_type,1,s.note))
        conn.commit()
        conn.close()
    
    def _row_to_source(self, row: sqlite3.Row) -> DataSource:
        return DataSource(
            source_id=row["source_id"],
            name=row["name"],
            url_pattern=row["url_pattern"] or "",
            priority=row["priority"],
            data_type=row["data_type"],
            enabled=bool(row["enabled"]),
            success_count=row["success_count"],
            fail_count=row["fail_count"],
            last_check=row["last_check"] or "",
            last_success=row["last_success"] or "",
            avg_response_time=row["avg_response_time"] or 0.0,
            reliability_score=row["reliability_score"] or 0.0,
            note=row["note"] or "",
        )
    
    def get_all(self, enabled_only: bool = True) -> List[DataSource]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if enabled_only:
            cur.execute("SELECT * FROM source_registry WHERE enabled=1 ORDER BY priority ASC")
        else:
            cur.execute("SELECT * FROM source_registry ORDER BY priority ASC")
        rows = cur.fetchall()
        conn.close()
        return [self._row_to_source(r) for r in rows]
    
    def get_by_type(self, data_type: DataType, min_priority: int = None) -> List[DataSource]:
        """获取特定类型的数据源"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if min_priority is not None:
            cur.execute("""
                SELECT * FROM source_registry 
                WHERE enabled=1 AND data_type=? AND priority<=?
                ORDER BY priority ASC
            """, (data_type, min_priority))
        else:
            cur.execute("""
                SELECT * FROM source_registry 
                WHERE enabled=1 AND data_type=?
                ORDER BY priority ASC
            """, (data_type,))
        rows = cur.fetchall()
        conn.close()
        return [self._row_to_source(r) for r in rows]
    
    def record_attempt(self, source_id: str, success: bool, response_time: float = 0.0):
        """记录一次访问结果"""
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        now = datetime.now().isoformat()
        
        cur.execute("""
            SELECT success_count, fail_count, avg_response_time, reliability_score
            FROM source_registry WHERE source_id=?
        """, (source_id,))
        row = cur.fetchone()
        if not row:
            conn.close()
            return
        
        old_success = row["success_count"]
        old_fail = row["fail_count"]
        old_avg = row["avg_response_time"] or 0.0
        old_score = row["reliability_score"] or 0.0
        
        if success:
            new_success = old_success + 1
            new_fail = old_fail
            new_avg = (old_avg * old_success + response_time) / max(1, new_success)
            # 可靠度评分 = 成功率×50 + 近期表现×50（简化为滑动窗口）
            new_score = min(100.0, (new_success / (new_success + new_fail)) * 100)
        else:
            new_success = old_success
            new_fail = old_fail + 1
            new_avg = old_avg
            new_score = max(0.0, (new_success / (new_success + new_fail)) * 100)
        
        cur.execute("""
            UPDATE source_registry SET
                success_count=?, fail_count=?,
                last_check=?,
                last_success=CASE WHEN ?=1 THEN ? ELSE last_success END,
                avg_response_time=?,
                reliability_score=?
            WHERE source_id=?
        """, (new_success, new_fail, now, 1 if success else 0, now if success else "",
              new_avg, new_score, source_id))
        conn.commit()
        conn.close()
    
    def add_source(self, source: DataSource) -> bool:
        """添加自定义数据源"""
        try:
            conn = sqlite3.connect(self.db_path)
            conn.execute("""
                INSERT OR REPLACE INTO source_registry
                (source_id,name,url_pattern,priority,data_type,enabled,note,is_builtin)
                VALUES (?,?,?,?,?,?,?,0)
            """, (source.source_id, source.name, source.url_pattern,
                  source.priority, source.data_type, source.enabled, source.note))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            print(f"[SourceRegistry] 添加源失败: {e}")
            return False
    
    def enable_source(self, source_id: str, enabled: bool = True):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE source_registry SET enabled=? WHERE source_id=?",
                    (1 if enabled else 0, source_id))
        conn.commit()
        conn.close()
    
    def probe_source(self, source: DataSource, test_url: str = None) -> Tuple[bool, str]:
        """
        探测数据源是否可用
        返回: (是否可用, 状态消息)
        """
        if not _HAS_REQUESTS:
            return False, "requests库未安装"
        
        import requests
        try:
            # 如果没提供测试URL，从URL_PATTERN构造测试URL
            if test_url is None:
                # 取pattern的第一部分作为基础URL测试
                test_url = source.url_pattern.split("**")[0].rstrip("/")
                if not test_url:
                    return False, f"无法从pattern提取测试URL: {source.url_pattern}"
            
            start = time.time()
            resp = requests.head(test_url, timeout=10, allow_redirects=True)
            elapsed = (time.time() - start) * 1000
            
            if resp.status_code == 200:
                self.record_attempt(source.source_id, True, elapsed)
                return True, f"✅ 可访问 (HTTP {resp.status_code}, {elapsed:.0f}ms)"
            elif resp.status_code == 403:
                self.record_attempt(source.source_id, False)
                return False, f"⚠️ 禁止访问 (HTTP 403)"
            elif resp.status_code == 404:
                self.record_attempt(source.source_id, False)
                return False, f"⚠️ 页面不存在 (HTTP 404)"
            else:
                self.record_attempt(source.source_id, False)
                return False, f"⚠️ HTTP {resp.status_code}"
        except requests.exceptions.Timeout:
            self.record_attempt(source.source_id, False)
            return False, f"⏰ 连接超时"
        except requests.exceptions.ConnectionError:
            self.record_attempt(source.source_id, False)
            return False, f"❌ 连接失败"
        except Exception as e:
            self.record_attempt(source.source_id, False)
            return False, f"❌ 异常: {str(e)[:50]}"
    
    def probe_all(self) -> Dict[str, Tuple[bool, str]]:
        """探测所有启用的数据源"""
        results = {}
        for s in self.get_all(enabled_only=True):
            ok, msg = self.probe_source(s)
            results[s.source_id] = (ok, msg)
            time.sleep(1)  # 避免请求过快
        return results


# ============================================================
# Web搜索数据源发现
# ============================================================

class SourceDiscoverer:
    """
    通过搜索引擎发现新的长沙中考数据源
    
    搜索策略：
    1. 搜索引擎搜索"长沙中考 分数段 2025 site:gov.cn"
    2. 搜索"长沙中考 各校录取分数线 2025"
    3. 搜索"长沙中考 两分段表 2025"
    4. 对返回结果去重+分类+评分
    """
    
    # 搜索关键词配置
    SEARCH_QUERIES = {
        DataType.SEGMENT_TABLE: [
            "长沙中考 分数段 2025 OR 2024 OR 2023 site:gov.cn",
            "长沙中考 两分段 2025",
            "长沙市中考 成绩分段表 2025",
        ],
        DataType.SCHOOL_MIN_LINE: [
            "长沙中考 录取分数线 2025 OR 2024",
            "长沙中考 各校最低录取分 2025",
            "长沙市高中 录取分数 2025",
        ],
        DataType.CONTROL_LINE: [
            "长沙中考 控制线 2025 OR 2024",
            "长沙中考 最低控制分数线 2025",
        ],
    }
    
    # URL正则提取模式
    URL_EXTRACTORS = [
        re.compile(r"https?://[^\s<>\"]+?(?:\.htm[l]?|\.html?)(?:\?[^\s<>\"]+)?"),
        re.compile(r"https?://[^\s<>\"]+?/(?:zk|zhongkao|zkzz|cfxt|score)[^\s<>\"]*"),
    ]
    
    # 优先级推断：从URL/域名判断
    DOMAIN_PRIORITY_MAP = {
        "jyj.changsha.gov.cn": SourcePriority.OFFICIAL_GOV,
        "changsha.gov.cn": SourcePriority.OFFICIAL_GOV,
        "hunan.gov.cn": SourcePriority.OFFICIAL_MOE,
        "hunanedu": SourcePriority.OFFICIAL_MOE,
        "icswb.com": SourcePriority.AUTHORITY_MEDIA,
        "xxcb.cn": SourcePriority.AUTHORITY_MEDIA,
        "rednet.cn": SourcePriority.LOCAL_MEDIA,
        "sina.com.cn": SourcePriority.LOCAL_MEDIA,
        "jiazhang100.cn": SourcePriority.EDU_PLATFORM,
        "zhongkao.com": SourcePriority.EDU_PLATFORM,
        "baidu.com": SourcePriority.FORUM,
        "weibo.com": SourcePriority.SOCIAL,
        "xiaohongshu.com": SourcePriority.SOCIAL,
    }
    
    def __init__(self, registry: SourceRegistry = None):
        self.registry = registry or SourceRegistry()
        self.session = None
        self.ua_index = 0
        self.user_agents = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/604.1",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
        ]
    
    def _get_headers(self) -> Dict:
        ua = self.user_agents[self.ua_index % len(self.user_agents)]
        self.ua_index += 1
        return {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
    
    def _extract_urls(self, text: str) -> List[str]:
        """从文本中提取URL"""
        urls = set()
        for extractor in self.URL_EXTRACTORS:
            found = extractor.findall(text)
            for url in found:
                # 过滤掉明显不是目标页面的URL
                if any(skip in url.lower() for skip in ["login", "register", "search", "404"]):
                    continue
                # 只保留包含关键词的URL
                if any(kw in url.lower() for kw in ["zk", "zhongkao", "cfxt", "score", "changsha", "fsdx", "fsb"]):
                    urls.add(url)
        return list(urls)
    
    def _infer_priority(self, url: str) -> int:
        """从URL推断数据源优先级"""
        url_lower = url.lower()
        for domain, priority in self.DOMAIN_PRIORITY_MAP.items():
            if domain in url_lower:
                return priority
        return SourcePriority.UNKNOWN
    
    def _infer_data_type(self, url: str, snippet: str = "") -> int:
        """从URL和摘要推断数据类型"""
        text = url.lower() + " " + (snippet or "").lower()
        if any(kw in text for kw in ["分段", "分数段", "cfxt", "fsdx", "fsb", "segment"]):
            return DataType.SEGMENT_TABLE
        elif any(kw in text for kw in ["录取", "分数线", "最低分", "lqfs", "zslq", "min.line"]):
            return DataType.SCHOOL_MIN_LINE
        elif any(kw in text for kw in ["控制线", "kzxx", "control"]):
            return DataType.CONTROL_LINE
        return DataType.SCHOOL_MIN_LINE  # 默认
    
    def search_web(self, query: str, engine: str = "bing") -> List[Dict]:
        """
        使用搜索引擎搜索（不依赖特定API，使用网页版搜索）
        
        注意：大规模搜索建议使用正式Search API，这里只是探测
        """
        if not _HAS_REQUESTS:
            return []
        
        results = []
        try:
            if engine == "bing":
                url = f"https://www.bing.com/search?q={requests.utils.quote(query)}&first=0"
            elif engine == "baidu":
                url = f"https://www.baidu.com/s?wd={requests.utils.quote(query)}&rn=10"
            else:
                return []
            
            resp = requests.get(url, headers=self._get_headers(), timeout=15)
            if resp.status_code != 200:
                return []
            
            text = resp.text
            
            # Bing结果解析
            if engine == "bing":
                # 简单提取（实际应该用lxml解析）
                url_pattern = re.compile(r'href="(https?://[^"]+)"[^>]*class="[^"]*b_al[^"]*"')
                for m in url_pattern.finditer(text):
                    url = m.group(1)
                    # 提取周围文本作为snippet
                    start = max(0, m.start() - 200)
                    end = min(len(text), m.end() + 200)
                    snippet = text[start:end]
                    # 去掉HTML标签
                    snippet = re.sub(r"<[^>]+>", "", snippet)
                    results.append({
                        "url": url,
                        "snippet": snippet[:200],
                        "engine": engine,
                    })
            
            # 去重
            seen = set()
            unique = []
            for r in results:
                if r["url"] not in seen:
                    seen.add(r["url"])
                    unique.append(r)
            return unique
            
        except Exception as e:
            print(f"[SourceDiscoverer] 搜索失败: {e}")
            return []
    
    def discover_sources(self, year: int = None, max_per_type: int = 5) -> List[DataSource]:
        """
        执行全网数据源发现
        返回新发现的数据源列表
        """
        if year is None:
            year = datetime.now().year
        
        discovered: List[DataSource] = []
        seen_urls: set = set()
        
        # 已有源URL去重
        for s in self.registry.get_all(enabled_only=False):
            seen_urls.add(s.url_pattern)
        
        for data_type, queries in self.SEARCH_QUERIES.items():
            for query_template in queries[:2]:  # 每个类型最多试2个查询
                query = query_template.replace("2025", str(year)).replace("2024", str(year-1))
                
                search_results = self.search_web(query)
                print(f"[Discover] 搜索「{query[:40]}」→ {len(search_results)}条结果")
                
                for res in search_results[:max_per_type]:
                    url = res["url"]
                    if url in seen_urls:
                        continue
                    
                    priority = self._infer_priority(url)
                    inferred_type = self._infer_data_type(url, res.get("snippet", ""))
                    
                    # 生成source_id
                    source_id = hashlib.md5(url.encode()).hexdigest()[:12]
                    
                    ds = DataSource(
                        source_id=source_id,
                        name=self._name_from_url(url),
                        url_pattern=url,
                        priority=priority,
                        data_type=inferred_type if inferred_type else data_type,
                        note=f"自动发现 | 来源:{res.get('engine','?')}",
                    )
                    discovered.append(ds)
                    seen_urls.add(url)
                
                time.sleep(2)  # 避免搜索请求过快
        
        return discovered
    
    def _name_from_url(self, url: str) -> str:
        """从URL提取显示名称"""
        try:
            from urllib.parse import urlparse
            netloc = urlparse(url).netloc
            # 去掉www.前缀
            name = netloc.lstrip("www.")
            # 去掉常见后缀
            for suffix in [".com", ".cn", ".org", ".net"]:
                if name.endswith(suffix):
                    name = name[:-len(suffix)]
            return name.title()
        except:
            return url[:40]
    
    def auto_discover_and_register(self, year: int = None) -> Dict:
        """
        自动发现并注册新数据源
        返回: {discovered: int, registered: int, skipped: int}
        """
        discovered = self.discover_sources(year)
        
        stats = {"discovered": len(discovered), "registered": 0, "skipped": 0}
        
        for ds in discovered:
            # 跳过已知URL
            existing = self.registry.get_all(enabled_only=False)
            if any(e.url_pattern and (e.url_pattern in ds.url_pattern or ds.url_pattern in e.url_pattern) for e in existing):
                stats["skipped"] += 1
                continue
            
            # 探测可用性
            ok, msg = self.registry.probe_source(ds)
            if ok:
                self.registry.add_source(ds)
                stats["registered"] += 1
                print(f"  ✅ 注册新源: {ds.name} ({ds.source_id})")
            else:
                stats["skipped"] += 1
                print(f"  ⏭️ 跳过不可用: {ds.name} - {msg}")
        
        return stats


# ============================================================
# 工具函数
# ============================================================

def get_source_stats(registry: SourceRegistry = None) -> Dict:
    """获取数据源统计"""
    reg = registry or SourceRegistry()
    sources = reg.get_all(enabled_only=False)
    
    by_priority = defaultdict(list)
    by_type = defaultdict(list)
    for s in sources:
        by_priority[s.priority].append(s)
        by_type[s.data_type].append(s)
    
    return {
        "total": len(sources),
        "enabled": len([s for s in sources if s.enabled]),
        "by_priority": {k: len(v) for k, v in by_priority.items()},
        "by_type": {k: len(v) for k, v in by_type.items()},
        "top_reliable": sorted(sources, key=lambda x: x.reliability_score, reverse=True)[:5],
    }


# ============================================================
# 入口
# ============================================================

if __name__ == "__main__":
    print("=" * 60)
    print("长沙中考数据源发现器")
    print("=" * 60)
    
    registry = SourceRegistry()
    
    print(f"\n当前注册源统计:")
    stats = get_source_stats(registry)
    print(f"  总计: {stats['total']}个")
    print(f"  启用: {stats['enabled']}个")
    print(f"  按优先级: {dict(stats['by_priority'])}")
    
    print(f"\n可用数据源列表（按优先级）:")
    for s in registry.get_all(enabled_only=True):
        print(f"  P{s.priority} [{s.name}] {s.url_pattern[:60]}")
    
    if _HAS_REQUESTS:
        print(f"\n是否探测所有源可用性？(可能需要几分钟)")
        print(f"  输入 y 运行探测，其他跳过: ", end="")
        try:
            ans = input()
            if ans.lower() == "y":
                results = registry.probe_all()
                print(f"\n探测结果:")
                for sid, (ok, msg) in results.items():
                    print(f"  {sid}: {msg}")
        except:
            pass
