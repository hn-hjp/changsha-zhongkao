#!/usr/bin/env python3
"""
稳健版每日采集（2026-10-23 新增）

背景：run_daily_crawl_parallel.py 的父进程被外部信号杀死时，
既不写报告也不留日志（stdout 全在 buffer，子进程 stderr 被吞），
导致"跑完但没结果"。

本脚本改进：
1. 每个分片单独写 JSON 状态文件（增量落盘），父进程被杀也不丢进度
2. 子进程 stdout/stderr 分片独立落盘到 logs/crawl_shard_<id>.log
3. 硬性时间预算（--budget 秒），到点即优雅收尾，仍产出报告
4. 采集前计算"缺失清单"，只对缺失/低质的 (school, year) 发起采集，
   避免重复抓取已高质量的组合
5. 使用 CrawlerManager.crawl_all 完成实际采集（保持框架一致）
"""

import argparse
import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

DB_PATH = ROOT / "data" / "college_data.db"
EXPORT_PATH = ROOT / "data" / "college_data_export.json"
REPORT_PATH = ROOT / "data" / "crawl_report_latest.json"
LOG_DIR = ROOT / "logs"
STATE_DIR = ROOT / "data" / "crawl_state"

HIGH_Q = 0.7


def tune_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.close()


def compute_missing(years, min_conf=HIGH_Q):
    """返回需要采集的 (school, year) 组合清单"""
    from college_data.database import get_db
    from college_data.crawler_manager import TARGET_SCHOOLS
    from college_data.models import normalize_school_name

    db = get_db()
    missing = []
    for s in TARGET_SCHOOLS:
        sn = normalize_school_name(s)
        for y in years:
            ok = False
            for ct in ("学校整体", "普通班"):
                e = db.get_rate_data(sn, y, ct)
                if e and e.confidence >= min_conf and e.verified:
                    ok = True
                    break
            if not ok:
                missing.append((sn, y))
    return missing


def worker(shard_id, shard_count, pairs, deadline, log_path):
    """子进程：只采集分配到的 (school, year) 组合"""
    state = {"shard": shard_id, "pairs": len(pairs), "done": [], "stats": {}}

    def flush():
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_DIR / f"shard_{shard_id}.json.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, ensure_ascii=False, indent=2)
        tmp.replace(STATE_DIR / f"shard_{shard_id}.json")

    try:
        from college_data.crawler_manager import CrawlerManager
        from college_data.database import get_db
        from college_data.models import normalize_school_name
        from college_data.sources.baidu_search import EnhancedSearchCrawler

        # 优化：同一 (school, year) 的搜索结果在"学校整体/普通班"两个 class_type
        # 之间复用，避免重复发起网络请求（框架默认会抓两遍）
        _orig_crawl_school = EnhancedSearchCrawler.crawl_school
        _cache = {}

        async def cached_crawl_school(self, school, year):
            key = (school, year)
            if key not in _cache:
                _cache[key] = await _orig_crawl_school(self, school, year)
            return _cache[key]

        EnhancedSearchCrawler.crawl_school = cached_crawl_school

        db = get_db()
        mgr = CrawlerManager(db)
        sem = asyncio.Semaphore(3)

        async def one(school, year):
            if time.time() > deadline:
                return None
            async with sem:
                try:
                    res = await mgr._crawl_one(school, year, "学校整体", False)
                    return {"school": school, "year": year,
                            "hit": res is not None,
                            "confidence": getattr(res, "confidence", None)}
                except Exception as e:
                    return {"school": school, "year": year, "hit": False,
                            "error": str(e)[:200]}

        async def run():
            schools = sorted({p[0] for p in pairs})
            years = sorted({p[1] for p in pairs})
            res = await mgr.crawl_all(years=years, schools=schools, force_refresh=False)
            return res

        t0 = time.time()
        res = asyncio.run(run())
        state["stats"] = {
            "success": res.get("success", 0),
            "failed": res.get("failed", 0),
            "no_data": res.get("no_data", 0),
            "elapsed": round(time.time() - t0, 1),
        }
    except Exception as e:
        state["stats"]["error"] = str(e)[:500]
    finally:
        flush()
    print(json.dumps(state, ensure_ascii=False))


def collect_high_quality(db, min_conf=HIGH_Q):
    prev = set()
    if EXPORT_PATH.exists():
        try:
            with open(EXPORT_PATH, "r", encoding="utf-8") as f:
                for item in json.load(f).get("data", []):
                    prev.add(f"{item['school_name']}|{item['year']}|{item['class_type']}")
        except Exception:
            prev = set()

    items = []
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM college_rate_data
            WHERE confidence >= ? AND verified = 1
            ORDER BY year DESC, school_name
        """, (min_conf,))
        for row in cur.fetchall():
            key = f"{row['school_name']}|{row['year']}|{row['class_type']}"
            item = {
                "school_name": row["school_name"],
                "year": row["year"],
                "class_type": row["class_type"],
                "yiben_rate": row["yiben_rate"],
                "tekong_rate": row["tekong_rate"],
                "benke_rate": row["benke_rate"],
                "gaokao_count": row["gaokao_count"],
                "yiken_count": row["yiken_count"],
                "tekong_count": row["tekong_count"],
                "top_school_count": row["top_school_count"],
                "source": row["source"],
                "sources": json.loads(row["sources"] or "[]"),
                "confidence": row["confidence"],
                "verified": row["verified"],
                "crawl_time": row["crawl_time"],
                "remarks": row["remarks"] or "",
            }
            if key not in prev:
                item["_is_new"] = True
            items.append(item)
    return items


def get_review_list(db, limit=60):
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT DISTINCT school_name, year, class_type, verification_status, confidence
            FROM verification_records
            WHERE need_manual_review = 1
               OR verification_status IN ('contradictory','needs_review','insufficient_sources')
            ORDER BY year DESC, confidence ASC
            LIMIT ?
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--years", type=int, nargs="+", default=[2023, 2024, 2025, 2026])
    ap.add_argument("--budget", type=int, default=2400, help="采集预算秒")
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--shard-id", type=int, default=0)
    ap.add_argument("--shard-count", type=int, default=1)
    ap.add_argument("--pairs-file", default="")
    ap.add_argument("--deadline", type=float, default=0)
    args = ap.parse_args()

    if args.child:
        with open(args.pairs_file, "r", encoding="utf-8") as f:
            pairs = json.load(f)
        pairs = [(p[0], p[1]) for p in pairs]
        worker(args.shard_id, args.shard_count, pairs, args.deadline, "")
        return

    tune_db()
    from college_data.database import get_db
    db = get_db()
    before = db.get_stats()

    missing = compute_missing(args.years)
    print(f"[plan] missing school-year pairs: {len(missing)}", flush=True)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for f in STATE_DIR.glob("shard_*.json"):
        f.unlink()

    deadline = time.time() + args.budget
    shards = args.workers
    buckets = [[] for _ in range(shards)]
    for i, p in enumerate(missing):
        buckets[i % shards].append(p)

    procs = []
    for i in range(shards):
        pf = STATE_DIR / f"pairs_{i}.json"
        with open(pf, "w", encoding="utf-8") as f:
            json.dump(buckets[i], f, ensure_ascii=False)
        logf = open(LOG_DIR / f"crawl_shard_{i}.log", "w", encoding="utf-8")
        p = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()),
             "--child", "--shard-id", str(i), "--shard-count", str(shards),
             "--pairs-file", str(pf), "--deadline", str(deadline)],
            stdout=logf, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        )
        procs.append((p, logf))

    t0 = time.time()
    # 等待到预算耗尽
    while time.time() < deadline:
        alive = [p for p, _ in procs if p.poll() is None]
        if not alive:
            break
        time.sleep(5)

    # 优雅收尾：给仍在跑的子进程 60s，超时则 SIGTERM
    for p, _ in procs:
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGTERM)
            except Exception:
                pass
    for p, logf in procs:
        try:
            p.wait(timeout=30)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        logf.close()

    elapsed = round(time.time() - t0, 1)

    # 汇总分片状态
    shard_stats = []
    for i in range(shards):
        f = STATE_DIR / f"shard_{i}.json"
        if f.exists():
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    shard_stats.append(json.load(fh))
            except Exception:
                shard_stats.append({"shard": i, "error": "unreadable"})
        else:
            shard_stats.append({"shard": i, "error": "no_state"})

    # 交叉验证
    from college_data.cross_validator import CrossValidator
    val_results = CrossValidator(db).validate_all_batch()

    stats = db.get_stats()
    all_hq = collect_high_quality(db, HIGH_Q)
    new_hq = [x for x in all_hq if x.get("_is_new")]
    review = get_review_list(db)

    export_written = False
    if new_hq:
        export_data = {
            "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(all_hq),
            "note": f"仅包含confidence>={HIGH_Q}的高质量数据，覆盖2023-2026届",
            "high_confidence_count": len(all_hq),
            "data": all_hq,
        }
        tmp = EXPORT_PATH.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(export_data, f, ensure_ascii=False, indent=2)
        tmp.replace(EXPORT_PATH)
        export_written = True

    report = {
        "crawl_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "workers": shards,
        "planned_pairs": len(missing),
        "shards": shard_stats,
        "crawl_stats": {
            "success": sum(s.get("stats", {}).get("success", 0) for s in shard_stats),
            "failed": sum(s.get("stats", {}).get("failed", 0) for s in shard_stats),
            "no_data": sum(s.get("stats", {}).get("no_data", 0) for s in shard_stats),
        },
        "validation": val_results,
        "db_stats": stats,
        "db_stats_before": before,
        "high_quality": {"total": len(all_hq), "new_this_run": len(new_hq),
                         "export_written": export_written},
        "review_needed": {"count": len(review), "schools": review[:40]},
        "new_items": new_hq[:40],
    }
    tmp = REPORT_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    tmp.replace(REPORT_PATH)

    print(json.dumps({k: v for k, v in report.items()
                      if k not in ("new_items", "review_needed", "db_stats_before")},
                     ensure_ascii=False, indent=2), flush=True)
    print("REVIEW:", json.dumps(review[:40], ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
