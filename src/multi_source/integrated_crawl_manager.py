#!/usr/bin/env python3
"""
长沙中考数据多源采集系统
模块5: 增强爬虫调度器 - 整合所有模块，驱动完整流程

完整流程：
1. [源发现] SourceDiscoverer - 搜索全网发现新数据源
2. [源探测] SourceRegistry.probe_all() - 检测源可用性
3. [多源爬取] MultiSourceCrawler - 并行从多源抓取数据
4. [交叉验证] CrossValidator - 多源数据对比验证
5. [质量评分] QualityScorer - 数据质量评分
6. [入库决策] IngestionDecision - 决定是否入库
7. [数据库] rank_update_service - 最终入库

使用方式：
    manager = IntegratedCrawlManager()
    result = manager.run_full_pipeline(year=2025)
    print(result.summary())
"""

import os
import sys
import json
import time
import sqlite3
import threading
from datetime import datetime, date
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, as_completed

# 多源码目录
_MULTI_SOURCE_DIR = Path(__file__).parent
sys.path.insert(0, str(_MULTI_SOURCE_DIR))

# ============================================================
# 导入子模块
# ============================================================

from source_discovery import SourceRegistry, SourceDiscoverer, get_source_stats, DataType, DataSource
from multi_source_crawler import MultiSourceCrawler, RawRecord, NormalizedSchoolRecord
from cross_validator import CrossValidator, ValidationReport, DataPointKey, DataPointValue, ValidationResult
from quality_scorer import QualityScorer, IngestionDecision, DataPointQuality


# ============================================================
# 配置
# ============================================================

@dataclass
class CrawlConfig:
    """爬虫配置"""
    year: int = None                # 目标年份
    max_workers: int = 4            # 并行线程数
    rate_limit: float = 2.0         # 请求间隔(秒)
    auto_discover: bool = True      # 是否自动发现新源
    auto_import: bool = True        # 高质量数据是否自动入库
    require_review: bool = True      # 是否需要人工审核
    data_dir: str = None             # 数据目录
    
    def __post_init__(self):
        if self.year is None:
            self.year = datetime.now().year
        if self.data_dir is None:
            self.data_dir = str(Path(__file__).parent.parent.parent / "data")


@dataclass
class CrawlPipelineResult:
    """完整流程执行结果"""
    success: bool = False
    year: int = 0
    
    # 各阶段统计
    sources_discovered: int = 0
    sources_available: int = 0
    sources_crawled: int = 0
    raw_records_count: int = 0
    
    # 验证统计
    validation: ValidationReport = None
    
    # 评分统计
    quality_summary: Dict = field(default_factory=dict)
    
    # 入库统计
    auto_imported: int = 0
    review_pending: int = 0
    rejected: int = 0
    
    # 错误
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    
    # 时间
    start_time: str = ""
    end_time: str = ""
    duration_seconds: float = 0.0
    
    def summary(self) -> str:
        lines = [
            "=" * 60,
            "多源采集流程执行报告",
            "=" * 60,
            f"年份: {self.year}",
            f"耗时: {self.duration_seconds:.1f}秒",
            "",
            "【源发现】",
            f"  发现新源: {self.sources_discovered}",
            f"  可用源: {self.sources_available}",
            f"  实际爬取: {self.sources_crawled}",
            "",
            "【抓取结果】",
            f"  原始记录: {self.raw_records_count}条",
            "",
            "【验证结果】",
        ]
        
        if self.validation:
            lines.append(f"  总数据点: {self.validation.total_datapoints}")
            lines.append(f"  ✅ 通过: {self.validation.passed}")
            lines.append(f"  ⚠️ 冲突: {self.validation.conflicts}")
            lines.append(f"  ⚠️ 低置信: {self.validation.low_confidence}")
        
        lines.extend(["", "【入库结果】"])
        lines.append(f"  ✅ 自动入库: {self.auto_imported}")
        lines.append(f"  ⏳ 待审核: {self.review_pending}")
        lines.append(f"  ❌ 拒绝: {self.rejected}")
        
        if self.errors:
            lines.extend(["", "【错误】"])
            for e in self.errors[:5]:
                lines.append(f"  ❌ {e}")
        
        lines.append("=" * 60)
        return "\n".join(lines)


# ============================================================
# 增强爬虫调度器
# ============================================================

class IntegratedCrawlManager:
    """
    增强爬虫调度器
    
    整合多源码所有模块，驱动完整的从发现到入库的流程
    """
    
    def __init__(self, config: CrawlConfig = None):
        self.config = config or CrawlConfig()
        
        # 初始化子模块
        self.registry = SourceRegistry()
        self.discoverer = SourceDiscoverer(self.registry)
        self.crawler = MultiSourceCrawler(self.registry)
        self.validator = CrossValidator(self.registry)
        self.scorer = QualityScorer(self.registry)
        self.decision_mgr = IngestionDecision(self.scorer)
        
        # 状态
        self._running = False
        self._lock = threading.Lock()
        
        # 依赖检测
        self._check_dependencies()
    
    def _check_dependencies(self):
        """检测依赖是否满足"""
        self.missing_deps = []
        
        try:
            import requests
        except ImportError:
            self.missing_deps.append("requests")
        
        try:
            from lxml import html
        except ImportError:
            self.missing_deps.append("lxml")
        
        try:
            import fitz
        except ImportError:
            try:
                import pymupdf
            except ImportError:
                self.missing_deps.append("pymupdf")
    
    def run_full_pipeline(self, year: int = None, 
                         source_ids: List[str] = None) -> CrawlPipelineResult:
        """
        执行完整流程
        
        year: 目标年份
        source_ids: 指定要爬的源ID（None=全部启用源）
        """
        if year is None:
            year = self.config.year
        
        result = CrawlPipelineResult(year=year)
        result.start_time = datetime.now().isoformat()
        
        if self.missing_deps:
            result.errors.append(f"缺少依赖库: {', '.join(self.missing_deps)}")
            result.errors.append(f"安装命令: pip install {' '.join(self.missing_deps)}")
            return result
        
        try:
            # ====== 阶段1: 源发现 ======
            print("\n" + "=" * 50)
            print("阶段1: 数据源发现")
            print("=" * 50)
            
            if self.config.auto_discover:
                stats = self.discoverer.auto_discover_and_register(year)
                result.sources_discovered = stats.get("discovered", 0)
                result.sources_available = stats.get("registered", 0)
                print(f"发现: {stats}")
            else:
                result.sources_available = len(self.registry.get_all(enabled_only=True))
                print(f"跳过自动发现，当前有{result.sources_available}个可用源")
            
            # ====== 阶段2: 选择要爬的源 ======
            print("\n" + "=" * 50)
            print("阶段2: 选择数据源")
            print("=" * 50)
            
            all_sources = self.registry.get_all(enabled_only=True)
            
            # 按数据类型筛选
            school_sources = [s for s in all_sources 
                            if s.data_type in (DataType.SCHOOL_MIN_LINE, DataType.RANK_ANNOUNCE)]
            segment_sources = [s for s in all_sources 
                            if s.data_type == DataType.SEGMENT_TABLE]
            
            if source_ids:
                target_sources = [s for s in all_sources if s.source_id in source_ids]
            else:
                # 默认：优先选学校录取线数据源
                target_sources = school_sources if school_sources else all_sources[:5]
            
            print(f"选中{len(target_sources)}个数据源:")
            for s in target_sources[:5]:
                print(f"  - {s.name} (P{s.priority}, {DataType(s.data_type).name})")
            if len(target_sources) > 5:
                print(f"  ... 还有{len(target_sources)-5}个")
            
            # ====== 阶段3: 多源爬取 ======
            print("\n" + "=" * 50)
            print("阶段3: 多源并行爬取")
            print("=" * 50)
            
            all_raw_records: Dict[str, List[RawRecord]] = {}
            
            for source in target_sources:
                print(f"正在爬取: {source.name}...")
                try:
                    raw_records = self.crawler.crawl_source(source, year)
                    all_raw_records[source.source_id] = raw_records
                    result.sources_crawled += 1
                    
                    # 统计原始记录数
                    for rec in raw_records:
                        if rec.parsed:
                            result.raw_records_count += len(rec.schools) + len(rec.segment_table)
                    
                    print(f"  → {len([r for r in raw_records if r.parsed])}/{len(raw_records)} 成功")
                    
                except Exception as e:
                    result.warnings.append(f"爬取{source.name}失败: {e}")
                    print(f"  ❌ 失败: {e}")
            
            if not all_raw_records:
                result.errors.append("没有成功抓取到任何数据")
                return result
            
            # ====== 阶段4: 数据标准化 ======
            print("\n" + "=" * 50)
            print("阶段4: 数据标准化")
            print("=" * 50)
            
            all_school_records = []
            for source_id, raw_records in all_raw_records.items():
                normalized = self.crawler.normalize_school_records(raw_records, year)
                all_school_records.extend(normalized)
                print(f"  {source_id}: 标准化{len(normalized)}条")
            
            print(f"总共标准化: {len(all_school_records)}条学校记录")
            
            # ====== 阶段5: 交叉验证 ======
            print("\n" + "=" * 50)
            print("阶段5: 交叉验证")
            print("=" * 50)
            
            validation_report = self.validator.validate_school_records(all_school_records, year)
            result.validation = validation_report
            
            print(f"总数据点: {validation_report.total_datapoints}")
            print(f"  ✅ 通过: {validation_report.passed}")
            print(f"  ⚠️ 冲突: {validation_report.conflicts}")
            print(f"  ⚠️ 低置信: {validation_report.low_confidence}")
            
            # ====== 阶段6: 质量评分 ======
            print("\n" + "=" * 50)
            print("阶段6: 质量评分")
            print("=" * 50)
            
            datapoint_qualities: List[DataPointQuality] = []
            
            for dpv in validation_report.validated_datapoints + validation_report.conflict_datapoints:
                # 构造values_by_source
                values_by_source = {}
                for score, src in dpv.scores:
                    if src not in values_by_source:
                        values_by_source[src] = {}
                    values_by_source[src]["score"] = score
                for rank, src in dpv.ranks:
                    if src not in values_by_source:
                        values_by_source[src] = {}
                    values_by_source[src]["rank"] = rank
                
                dq = self.scorer.score_datapoint(dpv.key, values_by_source, year)
                datapoint_qualities.append(dq)
            
            quality_report = self.scorer.score_batch(datapoint_qualities)
            result.quality_summary = quality_report
            
            print(f"平均质量分: {quality_report['avg_quality']}")
            print(f"  ✅ 优质: {quality_report['high_quality_count']}")
            print(f"  ⏳ 需审核: {quality_report['review_needed']}")
            print(f"  ❌ 拒绝: {quality_report['rejected']}")
            
            # ====== 阶段7: 入库决策 ======
            print("\n" + "=" * 50)
            print("阶段7: 入库决策")
            print("=" * 50)
            
            decision_result = self.decision_mgr.decide_batch(datapoint_qualities)
            
            result.auto_imported = len(decision_result["auto_import"])
            result.review_pending = len(decision_result["review_import"])
            result.rejected = len(decision_result["rejected"])
            
            print(f"  ✅ 自动入库: {result.auto_imported}")
            print(f"  ⏳ 待人工审核: {result.review_pending}")
            print(f"  ❌ 拒绝: {result.rejected}")
            
            # 实际入库
            if self.config.auto_import and decision_result["auto_import"]:
                self._do_import(decision_result["auto_import"], year)
                print(f"  已自动入库: {len(decision_result['auto_import'])}条")
            
            # 保存待审核数据
            if decision_result["review_import"]:
                self._save_review_queue(decision_result["review_import"], year)
                print(f"  已加入待审核队列: {len(decision_result['review_import'])}条")
            
            # 保存冲突报告
            if validation_report.conflict_datapoints:
                conflict_report = self.validator.generate_conflict_report(validation_report.conflict_datapoints)
                self._save_conflict_report(conflict_report, year)
                print(f"  冲突报告已保存")
            
            result.success = True
            
        except Exception as e:
            import traceback
            result.errors.append(f"流程异常: {e}")
            result.errors.append(traceback.format_exc())
        
        finally:
            result.end_time = datetime.now().isoformat()
            start = datetime.fromisoformat(result.start_time)
            end = datetime.fromisoformat(result.end_time)
            result.duration_seconds = (end - start).total_seconds()
        
        return result
    
    def _do_import(self, datapoints: List[DataPointQuality], year: int):
        """执行实际入库"""
        # 这里复用rank_update_service的导入逻辑
        try:
            from rank_update_service import init_db, get_conn, upsert_school_base, get_school_id_by_name
            
            init_db()
            conn = get_conn()
            
            for dq in datapoints:
                school_name = dq.school_name
                school_id = get_school_id_by_name(school_name, conn)
                if not school_id:
                    school_id = hashlib.md5(school_name.encode()).hexdigest()[:12]
                
                # 插入/更新
                conn.execute("""
                    INSERT INTO school_rank_year
                    (school_id, year, batch, major_type, min_line_rank, min_line_score, recruit_quota, create_time)
                    VALUES (?, ?, ?, 'normal', ?, ?, ?, ?)
                    ON CONFLICT(school_id, year, batch, major_type) DO UPDATE SET
                        min_line_rank=excluded.min_line_rank,
                        min_line_score=excluded.min_line_score,
                        recruit_quota=excluded.recruit_quota
                """, (school_id, year, dq.batch, dq.final_rank, dq.final_score, dq.final_quota, datetime.now().isoformat()))
            
            conn.commit()
            conn.close()
            
        except Exception as e:
            print(f"[Import] 入库失败: {e}")
    
    def _save_review_queue(self, datapoints: List[DataPointQuality], year: int):
        """保存待人工审核队列"""
        base_dir = Path(self.config.data_dir)
        queue_file = base_dir / f"review_queue_{year}.json"
        
        queue_data = []
        for dq in datapoints:
            queue_data.append({
                "school_name": dq.school_name,
                "year": dq.year,
                "batch": dq.batch,
                "quality_score": dq.quality.overall if dq.quality else 0,
                "decision": dq.decision if hasattr(dq, 'decision') else "REVIEW",
                "values": dq.values,
                "final_score": dq.final_score,
                "final_rank": dq.final_rank,
                "final_quota": dq.final_quota,
                "final_source": dq.final_source,
                "timestamp": datetime.now().isoformat(),
            })
        
        with open(queue_file, "w", encoding="utf-8") as f:
            json.dump(queue_data, f, ensure_ascii=False, indent=2)
    
    def _save_conflict_report(self, report: str, year: int):
        """保存冲突报告"""
        base_dir = Path(self.config.data_dir)
        report_file = base_dir / f"conflict_report_{year}.txt"
        
        with open(report_file, "w", encoding="utf-8") as f:
            f.write(report)
    
    def get_status(self) -> Dict:
        """获取爬虫状态"""
        sources = self.registry.get_all(enabled_only=False)
        enabled = [s for s in sources if s.enabled]
        
        return {
            "total_sources": len(sources),
            "enabled_sources": len(enabled),
            "missing_dependencies": self.missing_deps,
            "running": self._running,
            "year": self.config.year,
        }
    
    def list_sources(self) -> List[Dict]:
        """列出所有数据源"""
        sources = self.registry.get_all(enabled_only=False)
        return [
            {
                "id": s.source_id,
                "name": s.name,
                "priority": s.priority,
                "data_type": DataType(s.data_type).name,
                "enabled": s.enabled,
                "success_rate": round(s.success_rate() * 100, 1),
                "reliability": s.reliability_score,
                "last_check": s.last_check,
                "note": s.note,
            }
            for s in sources
        ]
    
    def run_discovery_only(self, year: int = None) -> Dict:
        """仅运行源发现"""
        if year is None:
            year = self.config.year
        
        return self.discoverer.auto_discover_and_register(year)
    
    def run_crawl_only(self, year: int = None, source_ids: List[str] = None) -> Dict:
        """仅运行爬取（不入库）"""
        if year is None:
            year = self.config.year
        
        if source_ids:
            sources = [s for s in self.registry.get_all() if s.source_id in source_ids]
        else:
            sources = self.registry.get_all()[:5]  # 默认前5个
        
        all_raw = self.crawler.crawl_all_sources(sources, year)
        
        # 标准化
        all_normalized = []
        for _, raw_records in all_raw.items():
            all_normalized.extend(self.crawler.normalize_school_records(raw_records, year))
        
        return {
            "sources_crawled": len(all_raw),
            "total_records": len(all_normalized),
            "records_by_source": {sid: len(recs) for sid, recs in all_raw.items()},
        }


# ============================================================
# CLI入口
# ============================================================

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(description="长沙中考多源采集增强系统")
    parser.add_argument("action", choices=["full", "discover", "crawl", "status", "sources"],
                       help="操作: full=完整流程, discover=源发现, crawl=仅爬取, status=状态, sources=列出源")
    parser.add_argument("--year", type=int, default=datetime.now().year, help="目标年份")
    parser.add_argument("--no-auto-import", action="store_true", help="不自动入库")
    parser.add_argument("--source-ids", nargs="+", help="指定源ID")
    
    args = parser.parse_args()
    
    manager = IntegratedCrawlManager()
    
    if args.action == "status":
        status = manager.get_status()
        print("爬虫状态:")
        print(f"  总源数: {status['total_sources']}")
        print(f"  启用源: {status['enabled_sources']}")
        print(f"  运行中: {status['running']}")
        print(f"  目标年份: {status['year']}")
        if status['missing_dependencies']:
            print(f"  ⚠️ 缺少依赖: {status['missing_dependencies']}")
            print(f"    安装: pip install {' '.join(status['missing_dependencies'])}")
    
    elif args.action == "sources":
        sources = manager.list_sources()
        print(f"数据源列表 ({len(sources)}个):")
        for s in sources:
            status_icon = "✅" if s["enabled"] else "❌"
            print(f"  {status_icon} [{s['id']}] {s['name']} P{s['priority']} {s['data_type']} 成功率:{s['success_rate']}%")
    
    elif args.action == "discover":
        print(f"运行源发现 (年份={args.year})...")
        result = manager.run_discovery_only(args.year)
        print(f"完成: 发现{result['discovered']}个，注册{result['registered']}个，跳过{result['skipped']}个")
    
    elif args.action == "crawl":
        print(f"运行爬取 (年份={args.year})...")
        result = manager.run_crawl_only(args.year, args.source_ids)
        print(f"完成: 爬取{result['sources_crawled']}个源，共{result['total_records']}条记录")
    
    elif args.action == "full":
        print(f"运行完整流程 (年份={args.year})...")
        config = CrawlConfig(
            year=args.year,
            auto_import=not args.no_auto_import,
        )
        manager = IntegratedCrawlManager(config)
        
        result = manager.run_full_pipeline(args.year, args.source_ids)
        print("\n" + result.summary())
