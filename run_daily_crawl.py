#!/usr/bin/env python3
"""
每日采集定时任务脚本
执行增量采集（force_refresh=False），完成后输出统计报告
"""

import sys
import json
import asyncio
from pathlib import Path
from datetime import datetime

# 添加项目路径
sys.path.insert(0, str(Path(__file__).parent / "src"))

from college_data.crawler_manager import CrawlerManager
from college_data.database import get_db
from college_data.models import normalize_school_name


EXPORT_PATH = Path(__file__).parent / "data" / "college_data_export.json"


def get_new_high_quality_data(db, min_confidence=0.7):
    """
    获取新增的高质量数据（confidence >= min_confidence）
    对比上次导出的数据，找出新增的记录
    """
    # 读取上次导出
    prev_export = {}
    if EXPORT_PATH.exists():
        try:
            with open(EXPORT_PATH, "r", encoding="utf-8") as f:
                prev_data = json.load(f)
                for item in prev_data.get("data", []):
                    key = f"{item['school_name']}_{item['year']}_{item['class_type']}"
                    prev_export[key] = item
        except Exception:
            prev_export = {}

    # 获取当前高质量数据
    new_items = []
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM college_rate_data 
            WHERE confidence >= ? AND verified = 1
            ORDER BY year DESC, confidence DESC
        """, (min_confidence,))
        
        for row in cur.fetchall():
            key = f"{row['school_name']}_{row['year']}_{row['class_type']}"
            is_new = key not in prev_export
            item = {
                "school_name": row['school_name'],
                "year": row['year'],
                "class_type": row['class_type'],
                "yiben_rate": row['yiben_rate'],
                "tekong_rate": row['tekong_rate'],
                "benke_rate": row['benke_rate'],
                "gaokao_count": row['gaokao_count'],
                "yiken_count": row['yiken_count'],
                "tekong_count": row['tekong_count'],
                "top_school_count": row['top_school_count'],
                "source": row['source'],
                "sources": json.loads(row['sources'] or '[]'),
                "confidence": row['confidence'],
                "verified": row['verified'],
                "crawl_time": row['crawl_time'],
                "remarks": row['remarks'] or '',
            }
            if is_new:
                item["_is_new"] = True
            new_items.append(item)

    return new_items


def get_review_queue(db, limit=20):
    """获取待复核队列"""
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT school_name, year, class_type, reason, priority, created_at
            FROM manual_review_queue 
            WHERE status = 'pending'
            ORDER BY priority DESC, created_at ASC
            LIMIT ?
        """, (limit,))
        return [dict(row) for row in cur.fetchall()]


def get_school_needing_review(db):
    """获取需要人工复核的学校"""
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT DISTINCT school_name, year, class_type
            FROM verification_records
            WHERE need_manual_review = 1 
               OR verification_status IN ('contradictory', 'needs_review', 'insufficient_sources')
            ORDER BY year DESC
            LIMIT 30
        """)
        return [dict(row) for row in cur.fetchall()]


async def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ===== 长沙中考志愿系统升学率数据每日采集 =====")
    
    # 1. 构造 CrawlerManager 实例
    db = get_db()
    manager = CrawlerManager(db)
    
    # 2. 增量采集
    print("\n[1/5] 开始增量采集...")
    results = await manager.crawl_all(
        years=[2023, 2024, 2025, 2026],
        force_refresh=False  # 增量采集
    )
    
    # 3. 采集统计
    print("\n[2/5] 采集统计:")
    print(f"  成功: {results['success']} 条")
    print(f"  失败: {results['failed']} 条")
    print(f"  无数据: {results['no_data']} 条")
    
    val_results = results.get("validation", {})
    print(f"\n  交叉验证:")
    print(f"    已验证: {val_results.get('validated', 0)} 条")
    print(f"    确认可信: {val_results.get('confirmed', 0)} 条")
    print(f"    数据矛盾: {val_results.get('contradictory', 0)} 条")
    print(f"    待处理: {val_results.get('pending', 0)} 条")
    
    # 4. 数据库统计
    print("\n[3/5] 数据库统计:")
    stats = db.get_stats()
    print(f"  总记录数: {stats['total_records']}")
    print(f"  已验证: {stats['verified_count']}")
    print(f"  按年份: {stats['by_year']}")
    print(f"  按班级类型: {stats['by_class_type']}")
    
    # 5. 获取高质量新增数据
    print("\n[4/5] 高质量数据新增情况 (confidence >= 0.7):")
    all_hq = get_new_high_quality_data(db, min_confidence=0.7)
    new_hq = [x for x in all_hq if x.get("_is_new")]
    print(f"  现有高质量数据: {len(all_hq)} 条")
    print(f"  本次新增: {len(new_hq)} 条")
    
    # 6. 复核队列
    print("\n[5/5] 需要人工复核的学校:")
    review_schools = get_school_needing_review(db)
    if review_schools:
        for item in review_schools[:15]:
            print(f"  - {item['school_name']} ({item['year']}届 {item['class_type']})")
        if len(review_schools) > 15:
            print(f"  ... 还有 {len(review_schools) - 15} 所")
    else:
        print("  无需人工复核")
    
    # 7. 更新导出文件（仅高质量数据）
    if new_hq:
        print(f"\n[导出] 更新 college_data_export.json，新增 {len(new_hq)} 条高质量数据")
        export_data = {
            "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(all_hq),
            "note": "仅包含confidence>=0.7的高质量数据，覆盖2023-2026届",
            "data": all_hq
        }
        with open(EXPORT_PATH, "w", encoding="utf-8") as f:
            json.dump(export_data, f, ensure_ascii=False, indent=2)
        print(f"[导出] 已保存到 {EXPORT_PATH}")
    else:
        print("\n[导出] 无新增高质量数据，跳过导出文件更新")
    
    # 8. 生成汇总报告
    report = {
        "crawl_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "crawl_stats": {
            "success": results['success'],
            "failed": results['failed'],
            "no_data": results['no_data'],
        },
        "validation": val_results,
        "db_stats": stats,
        "high_quality": {
            "total": len(all_hq),
            "new_this_run": len(new_hq)
        },
        "review_needed": {
            "count": len(review_schools),
            "schools": review_schools[:20]
        },
        "new_items": new_hq[:10]  # 最多显示10条新增
    }
    
    print("\n" + "="*60)
    print("【采集汇总报告】")
    print(f"  成功采集: {results['success']} 条")
    print(f"  本次新增高质量数据: {len(new_hq)} 条")
    print(f"  需要人工复核: {len(review_schools)} 所学校")
    print(f"  数据库现有: {stats['total_records']} 条记录")
    print("="*60)
    
    return report


if __name__ == "__main__":
    report = asyncio.run(main())
    
    # 保存报告
    report_path = Path(__file__).parent / "data" / "crawl_report_latest.json"
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
