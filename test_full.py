#!/usr/bin/env python3
"""长沙中考志愿填报系统 - 全链路测试（正确字段版）"""
import requests, json, time

BASE = "http://127.0.0.1:5199"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"

OK = "✅"; FAIL = "❌"

def test(name, fn):
    print(f"\n{'─'*60}")
    print(f"  {name}")
    print('─'*60)
    try:
        fn()
        print(f"  {OK} PASS")
    except Exception as e:
        print(f"  {FAIL} FAIL: {e}")
    time.sleep(0.2)

def get(path, **kw):
    return requests.get(f"{BASE}{path}", headers={"User-Agent": UA}, timeout=8, **kw)
def post(path, json=None, **kw):
    return requests.post(f"{BASE}{path}", headers={"User-Agent": UA, "Content-Type": "application/json"}, json=json, timeout=15, **kw)

# ── 1. 首页 ──
def t_index():
    r = get("/")
    assert r.status_code == 200
    assert "长沙" in r.text
    print(f"  200 | {len(r.text)}字节")

# ── 2. 系统全局统计 ──
def t_stats():
    r = get("/api/stats")
    d = r.json()
    print(f"  2026总分: {d.get('total_score_2025')}分制 → {d.get('ratio')}换算")
    print(f"  一批志愿: {d.get('batch_vol',{}).get('第一批次')}个 | 二批: {d.get('batch_vol',{}).get('第二批次')}个")
    print(f"  一批控制线: 2025={d['control']['第一批次']['2025']} | 2026等效={d['control']['第一批次']['2026_equiv']}")
    print(f"  二批控制线: 2025={d['control']['第二批次']['2025']} | 2026等效={d['control']['第二批次']['2026_equiv']}")
    alloc = d.get('allocation',{})
    print(f"  分配策略: 一批冲{d['allocation']['第一批次']['冲']}所/稳{d['allocation']['第一批次']['稳']}所/保{d['allocation']['第一批次']['保']}所")

# ── 3. 学校列表（中文字段） ──
def t_schools():
    r = get("/api/schools", params={"page": 1, "page_size": 5})
    d = r.json()
    schools = d.get('schools', [])
    print(f"  返回: {len(schools)}所 | batch={d.get('batch')} count={d.get('count')}")
    for s in schools[:3]:
        print(f"    · {s['学校名称']} | 2025录取线:{s['最低录取成绩_2025']} | 2026等效:{s['最低录取成绩_2026_equiv']} | 位次:{s['rank_max']}")
    print(f"    ...共{d.get('count','?')}所")

# ── 4. 升学率查询（长郡中学） ──
def t_college_data():
    r = get("/api/college_data/长郡中学")
    d = r.json()
    assert r.status_code == 200, f"{r.status_code}"
    data = d.get("data", {}).get("data", {})
    print(f"  年份覆盖: {list(data.keys())}")
    for year, info in sorted(data.items(), reverse=True)[:2]:
        sources = info.get("all_sources", [])
        for s in sources:
            print(f"    · {year}年: 一本率{s.get('yiben_rate','?')}% | 特控率{s.get('tekong_rate','?')}% | 高考人数:{s.get('gaokao_count','?')} | 来源:{s.get('source')}")

# ── 5. 升学率库统计 ──
def t_college_stats():
    r = get("/api/college_data/stats")
    d = r.json().get("data", {})
    db = d.get("db_stats", {})
    print(f"  总记录: {db.get('total_records')}条 | 学校: {db.get('unique_schools','?')}所")
    by_year = db.get("by_year", {})
    print(f"  年份: {json.dumps(by_year, ensure_ascii=False)}")
    by_src = db.get("by_source", {})
    print(f"  来源: {json.dumps(by_src, ensure_ascii=False)}")

# ── 6. 录取位次统计 ──
def t_rank_stats():
    r = get("/api/rank/stats")
    d = r.json()
    stats = d.get("stats", [])
    print(f"  共有 {d.get('count')} 所学校的位次数据")
    for s in stats[:3]:
        print(f"    · {s.get('school_id','?')[:20]} | batch:{s.get('batch')} | quota:{s.get('avg_quota','?')}")

# ── 7. 核心：志愿推荐（高分620分） ──
def t_recommend_high():
    r = post("/api/recommend", json={
        "score": 620, "year": 2023, "major_type": "normal", "batch": 1,
        "count": 6,
        "preferences": {"prefer_school_types": [], "prefer_tiers": [], "avoid_school_types": []}
    })
    d = r.json()
    assert r.status_code == 200
    print(f"  2026分数: {d['user_score_2026']}分 → 换算2025: {d['score_2025_equiv']}分")
    print(f"  位次: {d['user_rank']} | 总人数估算: {d['total_pop_est']}")
    print(f"  建议文本: {d['advice'][:200]}")
    rec = d.get("recommendation", {})
    batch1 = rec.get("第一批次", {})
    allocated = batch1.get("allocated", [])
    print(f"  一批推荐: {len(allocated)}所")
    for a in allocated[:5]:
        print(f"    · {a.get('school_name','?')} | Δ={a.get('delta','?')} | P_student={a.get('P_student','?')}")

# ── 8. 核心：志愿推荐（中分530分） ──
def t_recommend_mid():
    r = post("/api/recommend", json={
        "score": 530, "year": 2023, "major_type": "normal", "batch": 1,
        "count": 6,
        "preferences": {"prefer_school_types": [], "prefer_tiers": [], "avoid_school_types": []}
    })
    d = r.json()
    rec = d.get("recommendation", {})
    batch1 = rec.get("第一批次", {})
    allocated = batch1.get("allocated", [])
    not_match = batch1.get("不符合", [])
    print(f"  {d['user_score_2026']}分({d['score_2025_equiv']}换算)→ 一批: {len(allocated)}所匹配, {len(not_match)}所不符")
    for a in allocated[:3]:
        print(f"    · {a.get('school_name','?')} | Δ={a.get('delta','?')}分 | P_student={a.get('P_student','?')}")

# ── 9. 核心：志愿推荐（二批460分） ──
def t_recommend_batch2():
    r = post("/api/recommend", json={
        "score": 460, "year": 2023, "major_type": "normal", "batch": 2,
        "count": 8,
        "preferences": {"prefer_school_types": [], "prefer_tiers": [], "avoid_school_types": []}
    })
    d = r.json()
    rec = d.get("recommendation", {})
    b2 = rec.get("第二批次", {})
    allocated = b2.get("allocated", [])
    print(f"  460分二批推荐: {len(allocated)}所")
    for a in allocated[:4]:
        print(f"    · {a.get('school_name','?')} | Δ={a.get('delta','?')} | {a.get('batch','?')}批次")

# ── 10. 数据质量报告 ──
def t_quality():
    r = get("/api/data_quality_report")
    d = r.json()
    print(f"  警报: {len(d.get('alerts', []))}条")
    for a in d.get("alerts", [])[:4]:
        print(f"    [{a.get('level')}] {a.get('message')}")
    stats = d.get("stats", {})
    print(f"  2026分段表: {'✅' if stats.get('segment_2026_imported') else '❌未导入'}")
    print(f"  有位次学校: {stats.get('schools_with_rank','?')}所/总共{stats.get('total_schools','?')}所")

# ── 11. 管理-缺口清单 ──
def t_admin_quality():
    r = get("/api/admin/quality")
    d = r.json()
    missing = d.get("missing_rank_schools", [])
    print(f"  缺位次数据: {len(missing)}所")
    for s in missing[:4]:
        print(f"    · {s.get('school_name')} | 批次{s.get('batch')} | 原因:{s.get('reason','?')}")

# ── 12. 导出 ──
def t_export():
    r = post("/api/rank/export", json={"year": 2023, "format": "json"})
    print(f"  导出: {r.status_code} | {len(r.json().get('data', [])) if r.status_code==200 else r.text[:50]}条")

# ── 13. 手动导入（dry-run） ──
def t_rank_import():
    # 先试一个不存在的学校看报错
    r = post("/api/rank/import", json={
        "schools": [{"school_name": "__TEST_SCHOOL__", "year": 2023, "batch": 1, "min_line_rank": 5000}]
    })
    print(f"  导入测试: {r.status_code} | {r.text[:100]}")

# ── 14. 边界：超低分 ──
def t_edge_low():
    r = post("/api/recommend", json={
        "score": 200, "year": 2023, "major_type": "normal", "batch": 1, "count": 3,
        "preferences": {"prefer_school_types": [], "prefer_tiers": [], "avoid_school_types": []}
    })
    d = r.json()
    print(f"  200分推荐: status={r.status_code} | advice={d.get('advice','?')[:80]}")

# ── 15. 升学率验证申请 ──
def t_validate():
    r = requests.post(f"{BASE}/api/college_data/validate/长郡中学",
                     json={"year": 2024, "yiben_rate": 92.0, "tekong_rate": 95.0, "source": "manual"},
                     headers={"User-Agent": UA, "Content-Type": "application/json"}, timeout=8)
    print(f"  验证申请: {r.status_code} | {r.text[:100]}")

# ── RUN ──
if __name__ == "__main__":
    print("\n" + "="*60)
    print("  长沙中考志愿填报系统 - 全链路测试")
    print("="*60)

    test("1. 首页", t_index)
    test("2. 系统全局统计", t_stats)
    test("3. 学校列表(中文字段)", t_schools)
    test("4. 升学率查询-长郡中学", t_college_data)
    test("5. 升学率库统计", t_college_stats)
    test("6. 录取位次统计", t_rank_stats)
    test("7. 志愿推荐-高分620分", t_recommend_high)
    test("8. 志愿推荐-中分530分", t_recommend_mid)
    test("9. 志愿推荐-二批460分", t_recommend_batch2)
    test("10. 数据质量报告", t_quality)
    test("11. 管理-缺口清单", t_admin_quality)
    test("12. 导出", t_export)
    test("13. 手动导入", t_rank_import)
    test("14. 边界-超低分", t_edge_low)
    test("15. 升学率验证", t_validate)

    print("\n" + "="*60)
    print("  测试完成")
    print("="*60)
