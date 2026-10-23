#!/usr/bin/env python3
"""
每日增量采集 runner (2026-10-22)
- 分片并行调用 CrawlerManager.crawl_all(years, force_refresh=False)
- 结束后统一交叉验证
- 导出 college_data_export.json（confidence>=0.7，不要求 verified，与现有导出口径一致）
- 生成 crawl_report_latest.json
"""
import sys, os, json, time, sqlite3, subprocess, argparse
from pathlib import Path
from datetime import datetime

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

DB_PATH = ROOT / "data" / "college_data.db"
EXPORT_PATH = ROOT / "data" / "college_data_export.json"
REPORT_PATH = ROOT / "data" / "crawl_report_latest.json"


def tune_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=120)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=120000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.close()


def worker(shard_id, shard_count, years, force_refresh):
    from college_data.crawler_manager import CrawlerManager, TARGET_SCHOOLS
    from college_data.database import get_db
    schools = TARGET_SCHOOLS[shard_id::shard_count]

    async def run():
        db = get_db()
        m = CrawlerManager(db)
        t0 = time.time()
        res = await m.crawl_all(years=years, schools=schools, force_refresh=force_refresh)
        return {
            "shard": shard_id,
            "schools": len(schools),
            "elapsed": round(time.time() - t0, 1),
            "success": res.get("success", 0),
            "failed": res.get("failed", 0),
            "no_data": res.get("no_data", 0),
        }
    import asyncio
    return asyncio.run(run())


def get_export_rows(db, min_confidence=0.7):
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM college_rate_data
            WHERE confidence >= ?
            ORDER BY school_name, year, class_type
        """, (min_confidence,))
        rows = cur.fetchall()
    out = []
    for row in rows:
        d = dict(row)
        for k in ("id", "school_name_alias", "raw_data", "expire_time", "update_time"):
            d.pop(k, None)
        src = d.get("sources")
        d["sources"] = json.loads(src) if isinstance(src, str) else (src or [])
        out.append(d)
    return out


def get_review_list(db, limit=50):
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT DISTINCT school_name, year, class_type, verification_status, confidence
            FROM verification_records
            WHERE need_manual_review = 1
               OR verification_status IN ('contradictory','needs_review','insufficient_sources')
            ORDER BY year DESC, school_name
            LIMIT ?
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--years", type=int, nargs="+", default=[2023, 2024, 2025, 2026])
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--shard-id", type=int, default=0)
    ap.add_argument("--shard-count", type=int, default=1)
    args = ap.parse_args()

    if args.child:
        print(json.dumps(worker(args.shard_id, args.shard_count, args.years, args.force), ensure_ascii=False))
        return

    tune_db()
    from college_data.database import get_db
    from college_data.cross_validator import CrossValidator
    db = get_db()
    before = db.get_stats()

    t0 = time.time()
    procs = []
    for i in range(args.workers):
        p = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()),
             "--child", "--shard-id", str(i), "--shard-count", str(args.workers),
             "--years", *[str(y) for y in args.years]] + (["--force"] if args.force else []),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        procs.append(p)

    shard_results = []
    for i, p in enumerate(procs):
        out, err = p.communicate()
        try:
            shard_results.append(json.loads(out.strip().splitlines()[-1]))
        except Exception:
            shard_results.append({"shard": i, "error": (err or out)[-800:]})
    elapsed = round(time.time() - t0, 1)

    val_results = CrossValidator(db).validate_all_batch()

    # 导出对比
    prev = {}
    if EXPORT_PATH.exists():
        try:
            prev_obj = json.load(open(EXPORT_PATH, "r", encoding="utf-8"))
            for it in prev_obj.get("data", []):
                prev[f"{it['school_name']}_{it['year']}_{it['class_type']}"] = it
        except Exception:
            prev = {}

    rows = get_export_rows(db, 0.7)
    for r in rows:
        r["_is_new"] = f"{r['school_name']}_{r['year']}_{r['class_type']}" not in prev
    new_rows = [r for r in rows if r["_is_new"]]

    if new_rows:
        backup = EXPORT_PATH.with_suffix(f".json.bak.{datetime.now().strftime('%Y%m%d-%H%M')}")
        try:
            backup.write_text(EXPORT_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
        export_data = []
        for r in rows:
            d = {k: v for k, v in r.items() if k != "_is_new"}
            export_data.append(d)
        export_obj = {
            "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(export_data),
            "note": "仅包含confidence>=0.7的高质量数据，覆盖2023-2026届",
            "high_confidence_count": len(export_data),
            "data": export_data,
        }
        EXPORT_PATH.write_text(json.dumps(export_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    stats = db.get_stats()
    review = get_review_list(db)
    report = {
        "crawl_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "workers": args.workers,
        "shards": shard_results,
        "crawl_stats": {
            "success": sum(s.get("success", 0) for s in shard_results),
            "failed": sum(s.get("failed", 0) for s in shard_results),
            "no_data": sum(s.get("no_data", 0) for s in shard_results),
        },
        "validation": val_results,
        "db_stats": stats,
        "db_stats_before": before,
        "high_quality": {"total": len(rows), "new_this_run": len(new_rows)},
        "review_needed": {"count": len(review), "schools": review[:30]},
        "new_items": [
            {k: r[k] for k in ("school_name", "year", "class_type", "yiben_rate", "tekong_rate", "source", "confidence")}
            for r in new_rows[:40]
        ],
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("new_items", "review_needed", "db_stats_before")}, ensure_ascii=False, indent=2))
    print("NEW:", json.dumps(report["new_items"], ensure_ascii=False))
    print("REVIEW:", json.dumps(review[:30], ensure_ascii=False))


if __name__ == "__main__":
    main()
