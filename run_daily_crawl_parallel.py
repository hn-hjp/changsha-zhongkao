#!/usr/bin/env python3
"""
并行化每日采集
- 把 TARGET_SCHOOLS 分片给多个 worker 进程（每个进程独立搜索会话/限流器）
- SQLite 开 WAL + busy_timeout，支持并发写
- 每个 worker 只跑 crawl_all(years, schools=分片)
- 汇总后统一做导出更新与报告
"""

import sys
import os
import json
import time
import signal
import sqlite3
import asyncio
import argparse
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).parent / "src"))

DB_PATH = Path(__file__).parent / "data" / "college_data.db"
EXPORT_PATH = Path(__file__).parent / "data" / "college_data_export.json"
REPORT_PATH = Path(__file__).parent / "data" / "crawl_report_latest.json"


def tune_db():
    """开启 WAL + busy_timeout，允许多进程并发写"""
    conn = sqlite3.connect(str(DB_PATH), timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.close()


def worker(shard_id, shard_count, years, force_refresh):
    from college_data.crawler_manager import CrawlerManager
    from college_data.database import get_db
    from college_data.crawler_manager import TARGET_SCHOOLS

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

    return asyncio.run(run())


def get_high_quality(db, min_confidence=0.7):
    prev = {}
    if EXPORT_PATH.exists():
        try:
            with open(EXPORT_PATH, "r", encoding="utf-8") as f:
                for item in json.load(f).get("data", []):
                    prev[f"{item['school_name']}_{item['year']}_{item['class_type']}"] = item
        except Exception:
            prev = {}

    items = []
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM college_rate_data
            WHERE confidence >= ? AND verified = 1
            ORDER BY year DESC, confidence DESC
        """, (min_confidence,))
        for row in cur.fetchall():
            key = f"{row['school_name']}_{row['year']}_{row['class_type']}"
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
            if key not in prev:
                item["_is_new"] = True
            items.append(item)
    return items


def get_review_list(db, limit=40):
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT DISTINCT school_name, year, class_type, verification_status, confidence
            FROM verification_records
            WHERE need_manual_review = 1
               OR verification_status IN ('contradictory','needs_review','insufficient_sources')
            ORDER BY year DESC
            LIMIT ?
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--years", type=int, nargs="+", default=[2023, 2024, 2025, 2026])
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--shard-id", type=int, default=0)
    ap.add_argument("--shard-count", type=int, default=1)
    ap.add_argument("--budget", type=int, default=5400,
                    help="采集时间预算（秒）。到点后优雅收尾子进程，"
                         "仍产出交叉验证/导出/报告，避免被 unit 超时硬杀")
    args = ap.parse_args()

    if args.child:
        print(json.dumps(worker(args.shard_id, args.shard_count, args.years, args.force), ensure_ascii=False))
        return

    tune_db()
    from college_data.database import get_db
    db = get_db()
    before = db.get_stats()

    t0 = time.time()
    procs = []
    LOG_DIR = Path(__file__).resolve().parent / "logs"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for i in range(args.workers):
        # 分片 stdout/stderr 独立落盘：父进程若被杀，日志仍在，可事后判断跑到哪
        logf = open(LOG_DIR / f"crawl_shard_{i}.log", "w", encoding="utf-8")
        p = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()),
             "--child", "--shard-id", str(i), "--shard-count", str(args.workers),
             "--years", *[str(y) for y in args.years]] + (["--force"] if args.force else []),
            stdout=logf, stderr=subprocess.STDOUT, text=True,
            # 独立 session：父进程被 SIGTERM 时，子进程不随之被杀，
            # 已抓到的数据能落库，且子进程 stdout 不再卡在 pipe buffer 里
            start_new_session=True,
        )
        procs.append((p, logf))

    # 预算内等待；超时则优雅收尾（子进程独立 session，SIGTERM 能送达）
    deadline = time.time() + args.budget
    while time.time() < deadline:
        if all(p.poll() is not None for p, _ in procs):
            break
        time.sleep(5)
    for p, _ in procs:
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGTERM)
            except Exception:
                pass

    shard_results = []
    for i, (p, logf) in enumerate(procs):
        p.wait()
        logf.close()
        # 子进程 stdout 已重定向到分片日志文件，communicate() 拿不到内容，
        # 必须从日志文件读回分片 JSON 结果
        try:
            out = (LOG_DIR / f"crawl_shard_{i}.log").read_text(encoding="utf-8")
        except Exception:
            out = ""
        err = ""
        try:
            shard_results.append(json.loads(out.strip().splitlines()[-1]))
        except Exception:
            # stdout 已落盘，从日志文件尾部取错误上下文
            try:
                tail = (LOG_DIR / f"crawl_shard_{i}.log").read_text(encoding="utf-8")[-500:]
            except Exception:
                tail = (err or out or "")[-500:]
            shard_results.append({"shard": i, "error": tail})
    elapsed = round(time.time() - t0, 1)

    # 全量交叉验证
    from college_data.cross_validator import CrossValidator
    val_results = CrossValidator(db).validate_all_batch()

    stats = db.get_stats()
    all_hq = get_high_quality(db, 0.7)
    new_hq = [x for x in all_hq if x.get("_is_new")]
    review = get_review_list(db)

    # 导出统一走 update_export_file，保证格式与 run_daily_crawl.py 一致
    # （confidence>=0.7 全量，字段含 verification_notes）
    from college_data.run_daily_crawl import update_export_file
    export_count = update_export_file(db, all_hq, EXPORT_PATH)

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
        "high_quality": {"total": len(all_hq), "new_this_run": len(new_hq),
                         "export_total": export_count},
        "review_needed": {"count": len(review), "schools": review[:30]},
        "new_items": new_hq[:20],
    }
    # 原子写：避免父进程被杀时留下半截 JSON
    tmp = REPORT_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    tmp.replace(REPORT_PATH)

    print(json.dumps({k: v for k, v in report.items() if k not in ("new_items", "review_needed", "db_stats_before")}, ensure_ascii=False, indent=2))
    print("REVIEW:", json.dumps(review[:30], ensure_ascii=False))


if __name__ == "__main__":
    import subprocess
    main()
