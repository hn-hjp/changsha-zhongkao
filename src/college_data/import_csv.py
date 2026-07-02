#!/usr/bin/env python3
"""
CSV批量导入脚本
读取 college_data_import_template.csv，批量写入数据库
支持字段：全校特控率 + 普通班特控率（2023/2024/2025/2026届）
"""

import csv, json, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from college_data.models import CollegeRateData, normalize_school_name
from college_data.database import get_db
from college_data.cross_validator import CrossValidator


def load_csv(csv_path: Path) -> list:
    rows = []
    with open(csv_path, newline='', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)
    return rows


def guess_source可信度(source: str) -> float:
    """根据来源评估可信度"""
    high = ["教育局", "学校官微", "学校官网", "官媒"]
    medium = ["升学机构", "家长论坛", "专业博主"]
    low = ["民间汇总", "估算", ""]
    
    for h in high:
        if h in source:
            return 0.85
    for m in medium:
        if m in source:
            return 0.65
    for l in low:
        if l in source:
            return 0.45
    return 0.5


def import_csv(csv_path: Path, db=None, dry_run=False) -> dict:
    """
    批量导入CSV数据
    """
    db = db or get_db()
    validator = CrossValidator(db)
    
    rows = load_csv(csv_path)
    stats = {"imported": 0, "skipped": 0, "errors": 0}
    errors = []
    
    YEARS = [2023, 2024, 2025, 2026]
    
    for row in rows:
        school_name = row.get("学校名称", "").strip()
        if not school_name:
            continue
        
        school_name = normalize_school_name(school_name)
        source = row.get("数据来源", "").strip()
        remarks = row.get("备注", "").strip()
        confidence = guess_source可信度(source)
        
        for y in YEARS:
            # ===== 学校整体 =====
            全校_ref = f"{y}_全校参考人数"
            全校_tekong = f"{y}_全校特控人数"
            全校_rate = f"{y}_全校特控率"
            
            # 全校整体数据
            gaokao_count = _parse_int(row.get(全校_ref))
            tekong_count = _parse_int(row.get(全校_tekong))
            tekong_rate = _parse_float(row.get(全校_rate))
            
            if tekong_rate is not None or tekong_count is not None or gaokao_count is not None:
                # 计算一本率（若只知特控率，用特控率近似）
                yiben_rate = tekong_rate  # 两者在湖南常混用，此处用特控率代替
                
                data = CollegeRateData(
                    school_name=school_name,
                    year=y,
                    class_type="学校整体",
                    tekong_rate=tekong_rate,
                    yiben_rate=yiben_rate,
                    gaokao_count=gaokao_count,
                    tekong_count=tekong_count,
                    remarks=remarks,
                    source=source or "csv_import",
                    sources=[source] if source else ["csv_import"],
                    confidence=confidence,
                    verified=False,
                    crawl_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    update_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    raw_data={"导入方式": "csv", "来源文件": str(csv_path)}
                )
                
                if dry_run:
                    print(f"  [DRY] {school_name} {y} 学校整体: 特控率={tekong_rate}%, 高考人数={gaokao_count}")
                else:
                    try:
                        db.upsert_rate_data(data)
                        stats["imported"] += 1
                    except Exception as e:
                        stats["errors"] += 1
                        errors.append(f"{school_name} {y}: {e}")
            
            # ===== 普通班 =====
            pb_ref = f"{y}_普通班参考人数"
            pb_tekong = f"{y}_普通班特控人数"
            pb_rate = f"{y}_普通班特控率"
            pb_remarks = row.get(f"{y}_普通班备注", "").strip()
            
            pb_gaokao = _parse_int(row.get(pb_ref))
            pb_tekong_cnt = _parse_int(row.get(pb_tekong))
            pb_tekong_rate = _parse_float(row.get(pb_rate))
            
            if pb_tekong_rate is not None or pb_tekong_cnt is not None or pb_gaokao is not None:
                pb_yiben = pb_tekong_rate
                
                data = CollegeRateData(
                    school_name=school_name,
                    year=y,
                    class_type="普通班",
                    tekong_rate=pb_tekong_rate,
                    yiben_rate=pb_yiben,
                    gaokao_count=pb_gaokao,
                    tekong_count=pb_tekong_cnt,
                    remarks=pb_remarks or remarks,
                    source=source or "csv_import",
                    sources=[source] if source else ["csv_import"],
                    confidence=max(confidence - 0.05, 0.3),  # 普通班数据可信度略低
                    verified=False,
                    crawl_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    update_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    raw_data={"导入方式": "csv", "来源文件": str(csv_path)}
                )
                
                if dry_run:
                    print(f"  [DRY] {school_name} {y} 普通班: 特控率={pb_tekong_rate}%, 高考人数={pb_gaokao}")
                else:
                    try:
                        db.upsert_rate_data(data)
                        stats["imported"] += 1
                    except Exception as e:
                        stats["errors"] += 1
                        errors.append(f"{school_name} {y}普通班: {e}")
    
    # 批量验证
    if not dry_run:
        print("Running cross-validation...")
        val = validator.validate_all_batch()
        stats["validation"] = val
        stats["verified"] = val.get("confirmed", 0)
    
    if errors:
        print(f"\n⚠️ 错误: {len(errors)}条")
        for e in errors[:10]:
            print(f"  - {e}")
    
    return stats


def _parse_float(v):
    if v is None:
        return None
    v = str(v).strip().replace("%", "").replace("％", "")
    if not v:
        return None
    try:
        return float(v)
    except:
        return None


def _parse_int(v):
    if v is None:
        return None
    v = str(v).strip().replace(",", "").replace("，", "")
    if not v:
        return None
    try:
        return int(float(v))
    except:
        return None


if __name__ == "__main__":
    import sys
    csv_path = Path(__file__).parent.parent.parent / "data" / "college_data_import_template.csv"
    dry_run = "--dry-run" in sys.argv
    
    if len(sys.argv) > 1 and not sys.argv[1].startswith("--"):
        csv_path = Path(sys.argv[1])
    
    print(f"CSV导入: {csv_path}")
    print(f"模式: {'DRY RUN' if dry_run else 'REAL IMPORT'}")
    print()
    
    stats = import_csv(csv_path, dry_run=dry_run)
    
    if dry_run:
        print(f"\nDRY RUN: 本次会导入约{stats['imported']}条数据（不含实际写入）")
    else:
        print(f"\n导入完成: 新增{stats['imported']}条, 错误{stats['errors']}条")
        print(f"验证结果: 确认{stats.get('verified',0)}条, 导入后总数: {get_db().get_stats()['total_records']}")
