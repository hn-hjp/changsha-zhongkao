#!/usr/bin/env python3
"""采集脚本 - 长沙中考升学率数据每日采集"""
import sys
import os
import asyncio
import json
from datetime import datetime

# 确保输出立即刷新
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))
from college_data.crawler_manager import CrawlerManager
from college_data.database import get_db

async def run():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 开始增量采集...")
    
    manager = CrawlerManager()
    results = await manager.crawl_all(years=[2023,2024,2025,2026], force_refresh=False)
    
    print('===== 采集统计 =====')
    print(f'成功: {results.get("success", 0)}')
    print(f'失败: {results.get("failed", 0)}')
    print(f'无数据: {results.get("no_data", 0)}')
    
    if 'validation' in results:
        v = results['validation']
        print(f'验证通过: {v.get("verified_count", 0)}')
        print(f'待复核: {v.get("pending_review", 0)}')
        print(f'高可信度(>=0.7): {v.get("high_confidence_count", 0)}')
    
    # 导出高可信度数据
    db = get_db()
    
    high_conf = []
    with db.get_cursor() as cur:
        cur.execute('SELECT * FROM college_rate_data WHERE confidence >= 0.7 AND verified = 1')
        cols = [desc[0] for desc in cur.description]
        for row in cur.fetchall():
            high_conf.append(dict(zip(cols, row)))
    
    print(f'\n高质量数据(高可信度+已验证)条数: {len(high_conf)}')
    
    # 更新导出文件
    export_path = os.path.join(os.path.dirname(__file__), 'data', 'college_data_export.json')
    export_data = {
        'updated_at': datetime.now().isoformat(),
        'total_records': len(high_conf),
        'data': high_conf
    }
    with open(export_path, 'w', encoding='utf-8') as f:
        json.dump(export_data, f, ensure_ascii=False, indent=2)
    print(f'已更新导出文件: {export_path}')
    
    # 待复核学校列表
    pending = []
    with db.get_cursor() as cur:
        cur.execute('''
            SELECT school_name, year, COUNT(*) as cnt 
            FROM college_rate_data 
            WHERE confidence < 0.7 OR verified = 0
            GROUP BY school_name, year
            ORDER BY year, school_name
        ''')
        for row in cur.fetchall():
            pending.append({'school_name': row[0], 'year': row[1], 'count': row[2]})
    
    print(f'\n需要人工复核的学校数据 ({len(pending)} 个学校-年份组合):')
    for p in pending[:30]:
        print(f'  - {p["school_name"]} {p["year"]}年: {p["count"]}条')
    
    # 按年份汇总新增数据
    print('\n===== 数据覆盖汇总 =====')
    with db.get_cursor() as cur:
        cur.execute('''
            SELECT year, class_type, COUNT(*) as cnt 
            FROM college_rate_data 
            GROUP BY year, class_type
            ORDER BY year, class_type
        ''')
        for row in cur.fetchall():
            print(f'  {row[0]}年 {row[1]}: {row[2]}条')
    
    return results

if __name__ == '__main__':
    try:
        asyncio.run(run())
        print(f'\n[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] 采集任务完成')
    except Exception as e:
        print(f'采集失败: {e}')
        import traceback
        traceback.print_exc()