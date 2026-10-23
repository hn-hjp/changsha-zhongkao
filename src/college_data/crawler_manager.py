#!/usr/bin/env python3
"""
采集调度器
协调多个数据源并行采集，定时任务驱动
支持：百度搜索（通过MCP）、学校官网、抖音、小红书、微信搜一搜
覆盖2023/2024/2025/2026届
"""

import asyncio
import json
import os
import re
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Any, Set
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import threading

from .database import CollegeDataDB, get_db
from .models import CollegeRateData, normalize_school_name, DataSource
from .cross_validator import CrossValidator
from .sources.baidu_search import EnhancedSearchCrawler, crawl_school_sync


# 目标学校列表（全部102所，从schools_2026_v1.json提取）
TARGET_SCHOOLS = [
    "长郡中学", "雅礼中学", "雅礼中学(东塘校区)", "雅礼中学(光达校区)",
    "湖南师范大学附属中学", "湖南师范大学附属中学(桃子湖校区)", "湖南师范大学附属中学(大泽湖校区)",
    "长沙市第一中学", "长沙市第一中学(清水塘校区)", "长沙市第一中学(科学城校区)",
    "明德中学", "明德华兴中学", "明德雨花实验中学",
    "周南中学", "周南实验中学", "周南梅溪湖中学",
    "南雅中学", "南雅梅溪湖中学", "南雅东校",
    "麓山国际实验学校", "麓山梅溪湖实验中学", "麓山外国语实验中学",
    "长沙市实验中学",
    "湖南师大附中梅溪湖中学", "湖南师大附中博才实验中学(湘江校区)", "湖南师大附中雨花中学",
    "长郡双语实验中学", "长郡梅溪湖中学", "长郡滨江中学",
    "长郡湘府中学", "长郡斑马湖中学", "长郡智谷中学", "长郡奥体城",
    "雅礼书院中学", "雅礼实验中学", "雅礼洋湖实验中学", "雅礼中南附属中学(岳麓山校区)",
    "长沙市田家炳实验中学", "长沙市第十五中学",
    "长沙市第十一中学(城南路校区)", "长沙市第十一中学(融城校区)",
    "长沙市第二十一中学", "长沙市第六中学",
    "长沙市麓山滨江实验学校",
    "长沙外国语学校", "望城区第一中学", "望城区第二中学", "望城区第六中学",
    "望城区职业中等专业学校",
    "长沙铁路第一中学", "湖南省地质中学",
    "长沙市雷锋学校", "长沙市稻田中学",
    "长沙市第一中学城南中学", "长沙市第一中学广雅中学",
    "长沙市东雅中学",
    "湖南大学附属中学",
    "国防科技大学附属中学",
    "长沙大学附属中学",
    # 民办高中（第二批次）
    "宁乡市玉潭高级中学", "宁乡市碧桂园学校",
    "浏阳市唯美高级中学", "浏阳市嗣同高级中学", "浏阳市新弘高级中学",
    "浏阳市新翰高级中学", "浏阳市景雅高级中学", "浏阳市江湾高级中学",
    "长沙市创新高级中学", "长沙市卓华高级中学", "长沙市中南博才高级中学",
    "长沙市中嘉高级中学", "长沙市同升湖高级中学", "长沙市岳麓实验中学",
    "长沙市平高松雅湖高级中学", "长沙市平高高级中学", "长沙市开物中学",
    "长沙市弘文高级中学", "长沙市弘益高级中学", "长沙市德成学校",
    "长沙市思沁高级中学", "长沙市怡海中学", "长沙市恒定高级中学",
    "长沙市恒雅高级中学", "长沙市新世纪高级中学", "长沙市明达高级中学",
    "长沙市湘军高级中学", "长沙市玉潭雅德高级中学", "长沙市珺琟高级中学",
    "长沙市知源中学", "长沙市耀华高级中学", "长沙市芙蓉高级中学",
    "长沙市金律艺术高级中学", "长沙市金海谷郡高级中学", "长沙市金海高级中学",
    "长沙市金秋方舟高级中学", "长沙市金阳高级中学", "长沙市博纳第二附属高级中学",
    "长沙市麓谷高级中学", "长沙市立信中学",
    "长沙康礼克雷格高级中学",
    # 中职（部分批次有升学需求的）
    "长沙市电子工业学校", "长沙汽车工业学校", "长沙航天学校", "长沙财经学校",
    "长沙高新技术工程学校",
]

# 目标年份
TARGET_YEARS = [2023, 2024, 2025, 2026]

# 班级类型
CLASS_TYPES = ["学校整体", "普通班"]


class CrawlerManager:
    """
    采集调度器
    负责任务分发、采集协调、结果存储全流程
    """
    
    def __init__(self, db: Optional[CollegeDataDB] = None):
        self.db = db or get_db()
        self.validator = CrossValidator(self.db)
        self.search_crawler = EnhancedSearchCrawler()  # 增强型多源搜索采集器
        self._lock = threading.Lock()
        self._stats = {
            "total_tasks": 0,
            "completed": 0,
            "failed": 0,
            "started_at": ""
        }
    
    async def crawl_all(self, years: List[int] = None, 
                       schools: List[str] = None,
                       force_refresh: bool = False) -> Dict[str, Any]:
        """
        全量采集
        """
        years = years or TARGET_YEARS
        schools = schools or TARGET_SCHOOLS
        
        self._stats = {
            "total_tasks": len(years) * len(schools) * len(CLASS_TYPES),
            "completed": 0,
            "failed": 0,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        
        results = {"success": 0, "failed": 0, "no_data": 0, "details": []}
        
        # 生成所有采集任务
        tasks = []
        for school in schools:
            for year in years:
                for class_type in CLASS_TYPES:
                    tasks.append(self._crawl_one(school, year, class_type, force_refresh))
        
        # 并发执行（限制并发数）
        concurrency = int(os.environ.get("CRAWL_CONCURRENCY", "5"))
        semaphore = asyncio.Semaphore(concurrency)  # 并发数可通过环境变量调整
        
        async def bounded_crawl(task):
            async with semaphore:
                return await task
        
        gathered = await asyncio.gather(
            *[bounded_crawl(t) for t in tasks],
            return_exceptions=True
        )
        
        for g in gathered:
            if isinstance(g, Exception):
                results["failed"] += 1
            elif g is None:
                results["no_data"] += 1
            elif g:
                results["success"] += 1
        
        # 全量交叉验证
        print("[CrawlerManager] Running cross-validation on all data...")
        val_results = self.validator.validate_all_batch()
        results["validation"] = val_results
        
        return results
    
    async def _crawl_one(self, school: str, year: int, 
                        class_type: str, force: bool = False) -> Optional[CollegeRateData]:
        """
        采集单条数据
        """
        try:
            school = normalize_school_name(school)
            
            # 如果不强制刷新，检查是否已有高质量数据
            if not force:
                existing = self.db.get_rate_data(school, year, class_type)
                if existing and existing.confidence >= 0.7 and existing.verified:
                    self._stats["completed"] += 1
                    return existing
            
            # 采集（增强型多源搜索）
            results = await self.search_crawler.crawl_school(school, year)
            
            if not results:
                self.db.update_crawl_status(school, year, "baidu", "no_data")
                return None
            
            # 存储每条结果
            best = None
            for r in results:
                r.class_type = class_type
                self.db.upsert_rate_data(r)
                if best is None or r.confidence > best.confidence:
                    best = r
            
            self.db.update_crawl_status(school, year, "baidu", "success")
            self._stats["completed"] += 1
            
            # 更新验证记录
            self.validator.validate(school, year, class_type)
            
            return best
            
        except Exception as e:
            self.db.update_crawl_status(school, year, "baidu", "failed", str(e))
            self._stats["failed"] += 1
            print(f"[CrawlerManager] Error crawling {school} {year}: {e}")
            return None
    
    def crawl_school_all_years(self, school: str) -> Dict[str, Any]:
        """
        采集某学校所有年份数据（同步版本，供定时任务调用）
        """
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        
        return loop.run_until_complete(
            self.crawl_all(years=TARGET_YEARS, schools=[school])
        )
    
    def get_crawl_stats(self) -> Dict[str, Any]:
        """获取采集统计"""
        return self._stats.copy()
    
    def get_school_data(self, school_name: str, 
                        year: Optional[int] = None) -> Dict[str, Any]:
        """
        获取某学校的升学率数据（供API调用）
        返回格式化的数据供前端展示
        """
        school = normalize_school_name(school_name)
        years = [year] if year else TARGET_YEARS
        
        result = {
            "school_name": school,
            "data": {},
            "trend": {},
            "sources_summary": {}
        }
        
        for y in years:
            # 获取验证后的共识数据
            verification = self.db.get_verification(school, y, "学校整体")
            
            # 获取所有原始数据
            all_rates = self.db.get_all_rates_for_school(school, [y])
            
            # 获取普通班数据
            normal_class = self.db.get_rate_data(school, y, "普通班")
            school_wide = self.db.get_rate_data(school, y, "学校整体")
            
            result["data"][str(y)] = {
                "verification": {
                    "status": verification.verification_status if verification else "no_data",
                    "confidence": verification.confidence if verification else 0.0,
                    "sources_checked": verification.sources_checked if verification else [],
                    "consensus_yiben": verification.consensus_yiben if verification else None,
                    "consensus_tekong": verification.consensus_tekong if verification else None,
                    "std_yiben": verification.std_yiben if verification else None,
                    "std_tekong": verification.std_tekong if verification else None,
                } if verification else None,
                "normal_class": self._format_rate_data(normal_class),
                "school_wide": self._format_rate_data(school_wide),
                "all_sources": [self._format_rate_data(r) for r in all_rates],
            }
        
        # 计算趋势
        trend_yiben = []
        trend_tekong = []
        for y in sorted(years):
            v = self.db.get_verification(school, y, "学校整体")
            if v and v.consensus_yiben:
                trend_yiben.append({"year": y, "rate": v.consensus_yiben})
            if v and v.consensus_tekong:
                trend_tekong.append({"year": y, "rate": v.consensus_tekong})
        
        result["trend"] = {
            "yiben": trend_yiben,
            "tekong": trend_tekong
        }
        
        return result
    
    def _format_rate_data(self, data: Optional[CollegeRateData]) -> Optional[Dict]:
        """格式化升学率数据为API响应格式"""
        if not data:
            return None
        return {
            "year": data.year,
            "class_type": data.class_type,
            "yiben_rate": data.yiben_rate,
            "tekong_rate": data.tekong_rate,
            "benke_rate": data.benke_rate,
            "gaokao_count": data.gaokao_count,
            "yiken_count": data.yiken_count,
            "tekong_count": data.tekong_count,
            "top_school_count": data.top_school_count,
            "source": data.source,
            "sources": data.sources,
            "confidence": data.confidence,
            "verified": data.verified,
            "remarks": data.remarks,
            "crawl_time": data.crawl_time,
        }


# ============================================================
# Flask API 路由（嵌入到主app时使用）
# ============================================================

def register_api_routes(app):
    """注册Flask路由"""
    from flask import jsonify, request
    
    db = get_db()
    manager = CrawlerManager(db)
    validator = CrossValidator(db)
    
    @app.route("/api/college_data/<school_name>", methods=["GET"])
    def get_college_data(school_name):
        """获取学校升学率数据"""
        year = request.args.get("year", type=int)
        data = manager.get_school_data(school_name, year)
        return jsonify({"code": 0, "data": data})
    
    @app.route("/api/college_data/<school_name>/<int:year>", methods=["GET"])
    def get_college_data_year(school_name, year):
        """获取学校某年升学率数据"""
        data = manager.get_school_data(school_name, year)
        return jsonify({"code": 0, "data": data})
    
    @app.route("/api/college_data/validate/<school_name>", methods=["POST"])
    def validate_school(school_name):
        """手动触发交叉验证"""
        data = request.get_json() or {}
        year = data.get("year")
        class_type = data.get("class_type", "学校整体")
        
        if year:
            v = validator.validate(school_name, year, class_type)
        else:
            results = []
            for y in TARGET_YEARS:
                v = validator.validate(school_name, y, class_type)
                results.append(v)
            v = results
        
        return jsonify({"code": 0, "data": v})
    
    @app.route("/api/college_data/crawl", methods=["POST"])
    def trigger_crawl():
        """手动触发采集"""
        data = request.get_json() or {}
        schools = data.get("schools")
        years = data.get("years")
        force = data.get("force_refresh", False)
        
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        results = loop.run_until_complete(
            manager.crawl_all(years=years, schools=schools, force_refresh=force)
        )
        loop.close()
        
        return jsonify({"code": 0, "data": results})
    
    @app.route("/api/college_data/stats", methods=["GET"])
    def get_stats():
        """获取数据库统计"""
        stats = db.get_stats()
        crawl_stats = manager.get_crawl_stats()
        return jsonify({
            "code": 0,
            "data": {
                "db_stats": stats,
                "crawl_stats": crawl_stats
            }
        })
    
    @app.route("/api/college_data/review_queue", methods=["GET"])
    def get_review_queue():
        """获取待复核队列"""
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT * FROM manual_review_queue 
                WHERE status = 'pending'
                ORDER BY priority DESC, created_at ASC
                LIMIT 50
            """)
            rows = [dict(row) for row in cur.fetchall()]
        return jsonify({"code": 0, "data": rows})
    
    @app.route("/api/college_data/review", methods=["POST"])
    def submit_review():
        """提交复核结果"""
        data = request.get_json()
        if not data:
            return jsonify({"code": 1, "msg": "缺少参数"}), 400
        
        # 更新复核队列
        with db.get_cursor() as cur:
            cur.execute("""
                UPDATE manual_review_queue 
                SET status = ?, reviewed_at = ?, reviewed_by = ?, review_notes = ?
                WHERE id = ?
            """, (
                data.get("status", "reviewed"),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                data.get("reviewed_by", "admin"),
                data.get("notes", ""),
                data.get("id")
            ))
        
        # 更新原数据可信度
        if data.get("status") == "approved" and data.get("school_name"):
            school = normalize_school_name(data["school_name"])
            existing = db.get_rate_data(school, data["year"], data.get("class_type", "学校整体"))
            if existing:
                existing.confidence = 1.0
                existing.verified = True
                existing.verification_notes = data.get("notes", "")
                db.upsert_rate_data(existing)
        
        return jsonify({"code": 0, "msg": "复核结果已提交"})
    
    return app


if __name__ == "__main__":
    # 测试采集
    async def test():
        manager = CrawlerManager()
        results = await manager.crawl_all(years=[2024], schools=["长郡中学"])
        print(json.dumps(results, ensure_ascii=False, indent=2))
    
    asyncio.run(test())
