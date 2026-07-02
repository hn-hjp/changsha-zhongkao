#!/usr/bin/env python3
"""
长沙中考志愿系统 - 数据质量仪表盘
用于：导入2026分段表、查看数据缺口、补充缺失数据

使用：python3 admin_dashboard.py
      python3 admin_dashboard.py load_segment  # 导入分段表
      python3 admin_dashboard.py audit         # 数据审计
      python3 admin_dashboard.py estimate      # 估算缺失位次
"""
import sys, json, sqlite3, math
from pathlib import Path
from datetime import datetime

DATA_DIR = Path(__file__).parent.parent / "data"
RANK_DB = DATA_DIR / "changsha_zhongkao_rank.db"
SCHOOLS_JSON = DATA_DIR / "schools_2026_v1.json"


# ============================================================
# 1. 数据审计
# ============================================================

def audit_data():
    print("=" * 60)
    print("数据质量审计报告")
    print("=" * 60)

    conn = sqlite3.connect(RANK_DB)
    cur = conn.cursor()

    # 总体数据量
    cur.execute('SELECT COUNT(*) FROM school_base WHERE is_active=1')
    total_schools = cur.fetchone()[0]
    print(f"\n[1] 学校总数: {total_schools} 所")

    # 各年份数据完整性
    print("\n[2] 各年份数据完整性:")
    for year in [2024, 2025, 2026]:
        cur.execute(f'''
            SELECT COUNT(*) FROM school_rank_year
            WHERE year={year} AND min_line_rank IS NOT NULL AND min_line_score IS NOT NULL
        ''')
        complete = cur.fetchone()[0]
        cur.execute(f'SELECT COUNT(*) FROM school_rank_year WHERE year={year}')
        total = cur.fetchone()[0]
        status = "✅" if complete == total else "⚠️"
        print(f"  {year}年: {complete}/{total} 所完整 {status}")

    # 分段表
    cur.execute('SELECT MAX(year), COUNT(*) FROM score_segment')
    max_year, seg_count = cur.fetchone()
    print(f"\n[3] 两分段表: {max_year}年, {seg_count} 条")
    if max_year < 2026:
        print(f"  ⚠️ 2026年分段表未导入！")

    # 缺失数据的学校（按批次）
    print("\n[4] 2026年缺失录取位次的学校:")
    cur.execute('''
        SELECT s.school_name, s.batch, r.min_line_score, r.recruit_quota
        FROM school_rank_year r
        JOIN school_base s ON s.school_id = r.school_id
        WHERE r.year=2026 AND r.min_line_rank IS NULL
        ORDER BY s.batch, s.school_name
    ''')
    missing = cur.fetchall()
    batch1_missing = [(r[0], r[2], r[3]) for r in missing if r[1] == 1]
    batch2_missing = [(r[0], r[2], r[3]) for r in missing if r[1] == 2]

    print(f"  第一批次: {len(batch1_missing)} 所")
    for name, score, quota in batch1_missing:
        print(f"    - {name} (分数:{score}, 计划:{quota})")
    print(f"  第二批次: {len(batch2_missing)} 所")
    for name, score, quota in batch2_missing[:10]:
        print(f"    - {name} (分数:{score}, 计划:{quota})")
    if len(batch2_missing) > 10:
        print(f"    ... 还有 {len(batch2_missing)-10} 所")

    # 历年趋势缺失
    print("\n[5] 历年数据趋势（缺失2年以上数据的学校）:")
    cur.execute('''
        SELECT school_id, COUNT(DISTINCT year) as years_count
        FROM school_rank_year
        WHERE min_line_rank IS NOT NULL
        GROUP BY school_id
        HAVING years_count < 3
    ''')
    thin_history = cur.fetchall()
    print(f"  仅有 {len(thin_history)} 所学校历史数据不足3年")

    conn.close()
    print()


# ============================================================
# 2. 从JSON补充缺失位次（基于avg_rank估算）
# ============================================================

def estimate_missing_ranks():
    """用avg_rank（3年均值）估算2026年缺失的录取位次"""
    print("=" * 60)
    print("自动估算缺失录取位次")
    print("=" * 60)

    with open(SCHOOLS_JSON) as f:
        data = json.load(f)

    conn = sqlite3.connect(RANK_DB)
    cur = conn.cursor()

    updated = 0
    for school in data['batch1'] + data['batch2']:
        name = school.get('学校名称')
        avg_rank = school.get('avg_rank')  # 3年均值

        # 查DB中该校的2026年记录
        cur.execute('''
            SELECT id, min_line_rank, min_line_score, recruit_quota
            FROM school_rank_year
            WHERE year=2026 AND school_id=(
                SELECT school_id FROM school_base WHERE school_name=? LIMIT 1
            )
        ''', (name,))
        row = cur.fetchone()

        if row and row[1] is None and avg_rank:
            # 用avg_rank作为估算值
            estimated_rank = int(avg_rank)
            estimated_score = school.get('最低录取成绩') or school.get('2024_score')

            # 动态计算：avg_rank在2026年对应的score
            # 利用已知学校的 rank→score 线性关系推算
            # 但这里直接用avg_rank（已在JSON中基于历史数据计算）
            cur.execute('''
                UPDATE school_rank_year
                SET min_line_rank=?, min_line_score=?
                WHERE year=2026 AND school_id=(
                    SELECT school_id FROM school_base WHERE school_name=? LIMIT 1
                )
            ''', (estimated_rank, estimated_score, name))
            print(f"  ✅ {name}: rank≈{estimated_rank}, score≈{estimated_score} (基于3年均值)")
            updated += 1

    conn.commit()
    conn.close()
    print(f"\n已估算补充 {updated} 所学校")


# ============================================================
# 3. 导入2026年两分段表（手动或从官方PDF解析）
# ============================================================

def load_segment_2026():
    """
    导入2026年两分段表数据。
    数据来源：长沙市教育局官网发布的"2026年长沙市城区中考成绩总分2分段统计表"

    调用方式：
      python3 admin_dashboard.py load_segment  # 交互式输入
      # 或直接编辑 score_segment_2026.json 后运行
    """
    seg_file = DATA_DIR / "score_segment_2026.json"

    if not seg_file.exists():
        print("错误：找不到 score_segment_2026.json")
        print("请从长沙市教育局官网下载2026年两分段表，保存为 data/score_segment_2026.json")
        print("格式：")
        print('  [{"score_max": 656, "score_min": 654, "student_count": 211, "cum_count": 1195, "pct": 0.022}, ...]')
        return

    with open(seg_file, encoding='utf-8') as f:
        segments = json.load(f)

    conn = sqlite3.connect(RANK_DB)
    cur = conn.cursor()

    # 插入2026年分段表（先删除旧数据）
    cur.execute('DELETE FROM score_segment WHERE year=2026')

    for seg in segments:
        cur.execute('''
            INSERT INTO score_segment (year, score_max, score_min, student_count, cum_count, pct)
            VALUES (2026, ?, ?, ?, ?, ?)
        ''', (
            seg['score_max'],
            seg['score_min'],
            seg.get('student_count', 0),
            seg['cum_count'],
            seg.get('pct', 0.0)
        ))

    conn.commit()
    count = cur.execute('SELECT COUNT(*) FROM score_segment WHERE year=2026').fetchone()[0]
    conn.close()

    # 同时更新 cache_version
    _update_cache_version()
    print(f"✅ 2026年分段表导入成功：{count} 条")

    # 同时更新 BATCH_CONTROL 预估线（从最高分段推断）
    if segments:
        top = segments[0]
        top_score = top['score_max']
        top_cum = top['cum_count']
        # 637+ 的人数为 top_cum，第一批次控制线参考
        print(f"\n参考信息：2026年 {top_score}+ 分人数: {top_cum}人")
        print(f"第一批次控制线（预估）: {top_score - 65} 分左右（需官方确认）")


def _update_cache_version():
    conn = sqlite3.connect(RANK_DB)
    cur = conn.cursor()
    now = datetime.now().isoformat()
    cur.execute('''
        INSERT OR REPLACE INTO cache_version (key, value, update_time)
        VALUES ('last_update', ?, ?)
    ''', ('2026分段表已更新', now))
    conn.commit()
    conn.close()


# ============================================================
# 4. 更新录取位次（官方发布后）
# ============================================================

def update_official_ranks():
    """
    官方公布2026年各校录取位次后，运行此函数更新数据库。
    数据来源：长沙市教育局官网"2026年长沙市普通高中招生录取分数线"

    调用方式：
      python3 admin_dashboard.py update_ranks  # 需先生成 official_ranks_2026.json
    """
    ranks_file = DATA_DIR / "official_ranks_2026.json"

    if not ranks_file.exists():
        print("错误：找不到 official_ranks_2026.json")
        print("请保存官方录取数据为 data/official_ranks_2026.json")
        print("格式：")
        print('  [{"school_name": "长郡中学", "batch": 1, "min_rank": 981, "min_score": 658, "plan": 1050}, ...]')
        return

    with open(ranks_file, encoding='utf-8') as f:
        schools = json.load(f)

    conn = sqlite3.connect(RANK_DB)
    cur = conn.cursor()

    updated = 0
    for sch in schools:
        name = sch['school_name']
        rank = sch['min_rank']
        score = sch['min_score']
        plan = sch.get('plan')
        batch = sch.get('batch', 2)

        # 查找或创建 school_base
        cur.execute('SELECT school_id FROM school_base WHERE school_name=?', (name,))
        row = cur.fetchone()
        if row:
            sid = row[0]
        else:
            # 新增学校
            import hashlib
            sid = hashlib.md5(name.encode()).hexdigest()[:12]
            cur.execute('''
                INSERT INTO school_base (school_id, school_name, batch, tier, is_active, create_time)
                VALUES (?, ?, ?, '中坚公办', 1, datetime('now'))
            ''', (sid, name, batch))
            print(f"  🆕 新增学校: {name}")

        # 更新 school_rank_year
        cur.execute('''
            INSERT OR REPLACE INTO school_rank_year
            (school_id, year, batch, min_line_rank, min_line_score, recruit_quota, create_time)
            VALUES (
                (SELECT school_id FROM school_base WHERE school_name=? LIMIT 1),
                2026, ?, ?, ?, ?, datetime('now')
            )
        ''', (name, batch, rank, score, plan))
        updated += 1

    conn.commit()
    conn.close()
    _update_cache_version()
    print(f"✅ 更新 {updated} 所学校的2026年录取数据")


# ============================================================
# 5. 生成数据质量报告（JSON格式，供前端API使用）
# ============================================================

def generate_quality_report():
    """生成数据质量报告，供前端仪表盘使用"""
    conn = sqlite3.connect(RANK_DB)
    cur = conn.cursor()

    report = {
        "generated_at": datetime.now().isoformat(),
        "total_schools": 0,
        "schools_by_batch": {},
        "data_completeness": {},
        "missing_schools": [],
        "score_segment_year": None,
        "control_lines": {},
        "alerts": []
    }

    # 学校数
    cur.execute('SELECT COUNT(*) FROM school_base WHERE is_active=1')
    report["total_schools"] = cur.fetchone()[0]

    # 各批次
    for batch, name in [(1, "第一批次"), (2, "第二批次")]:
        cur.execute(f'SELECT COUNT(*) FROM school_base WHERE is_active=1 AND batch={batch}')
        count = cur.fetchone()[0]
        report["schools_by_batch"][name] = count

        # 完整数据（rank + score + quota）
        cur.execute(f'''
            SELECT COUNT(*) FROM school_rank_year r
            JOIN school_base s ON s.school_id = r.school_id
            WHERE r.year=2026 AND s.batch={batch}
            AND r.min_line_rank IS NOT NULL AND r.min_line_score IS NOT NULL AND r.recruit_quota IS NOT NULL
        ''')
        complete = cur.fetchone()[0]
        report["data_completeness"][name] = {
            "complete": complete,
            "total": count,
            "pct": round(complete / count * 100, 1) if count > 0 else 0
        }

    # 缺失数据的学校
    cur.execute('''
        SELECT s.school_name, s.batch, r.min_line_score, r.recruit_quota, s.tier
        FROM school_rank_year r
        JOIN school_base s ON s.school_id = r.school_id
        WHERE r.year=2026 AND r.min_line_rank IS NULL
        ORDER BY s.batch, s.school_name
    ''')
    for row in cur.fetchall():
        report["missing_schools"].append({
            "name": row[0],
            "batch": row[1],
            "estimated_score": row[2],
            "plan": row[3],
            "tier": row[4]
        })

    # 分段表年份
    cur.execute('SELECT MAX(year) FROM score_segment')
    report["score_segment_year"] = cur.fetchone()[0]

    # 告警
    if report["score_segment_year"] < 2026:
        report["alerts"].append({
            "level": "critical",
            "message": "2026年两分段表未导入，无法将位次转换为分数"
        })
    missing_pct = 1 - (sum(d["complete"] for d in report["data_completeness"].values()) /
                        max(sum(d["total"] for d in report["data_completeness"].values()), 1))
    if missing_pct > 0.3:
        report["alerts"].append({
            "level": "warning",
            "message": f"{missing_pct*100:.0f}%的学校缺少2026年录取位次数据"
        })

    conn.close()
    return report


# ============================================================
# CLI 入口
# ============================================================

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "audit"

    if cmd == "audit":
        audit_data()
    elif cmd == "estimate":
        estimate_missing_ranks()
    elif cmd == "load_segment":
        load_segment_2026()
    elif cmd == "update_ranks":
        update_official_ranks()
    elif cmd == "report":
        report = generate_quality_report()
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"未知命令: {cmd}")
        print("用法：")
        print("  python3 admin_dashboard.py audit         # 数据审计")
        print("  python3 admin_dashboard.py estimate      # 估算缺失位次")
        print("  python3 admin_dashboard.py load_segment # 导入2026分段表")
        print("  python3 admin_dashboard.py update_ranks # 更新官方录取位次")
        print("  python3 admin_dashboard.py report       # 生成数据质量JSON报告")
