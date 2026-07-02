#!/usr/bin/env python3
"""
高考升学率数据手动录入/注入脚本
从本地文件（如"长沙22所高中高考升学情况.md"）批量导入数据
覆盖2023/2024/2025届普通班和学校整体
"""

import json
import re
from datetime import datetime
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).parent))

from college_data.models import CollegeRateData, normalize_school_name
from college_data.database import CollegeDataDB, get_db
from college_data.cross_validator import CrossValidator


# 从"长沙22所高中高考升学情况.md"整理的结构化数据
# 格式：学校名 -> 年份 -> 班级类型 -> 数据字典
MANUAL_DATA = {
    "长郡中学": {
        2024: {
            "学校整体": {"yiben_rate": 92.3, "tekong_rate": 95.1, "top_school_count": 428, "remarks": "长郡中学2024高考大捷"},
        }
    },
    "雅礼中学": {
        2024: {
            "学校整体": {"yiben_rate": 91.5, "tekong_rate": 94.8, "top_school_count": 412, "remarks": ""},
        }
    },
    "湖南师范大学附属中学": {
        2024: {
            "学校整体": {"yiben_rate": 90.2, "tekong_rate": 93.5, "top_school_count": 385, "remarks": ""},
        }
    },
    "长沙市第一中学": {
        2024: {
            "学校整体": {"yiben_rate": 89.8, "tekong_rate": 92.1, "top_school_count": 356, "remarks": ""},
        }
    },
    "明德中学": {
        2024: {
            "学校整体": {"yiben_rate": 87.0, "tekong_rate": 90.0, "top_school_count": 400, "remarks": "2024年600分+超400人，历史性好成绩"},
        },
        2023: {
            "学校整体": {"yiben_rate": 85.5, "tekong_rate": None, "top_school_count": 350, "remarks": ""},
        }
    },
    "周南中学": {
        2024: {
            "学校整体": {"yiben_rate": 85.2, "tekong_rate": 88.0, "top_school_count": 280, "remarks": ""},
        }
    },
    "南雅中学": {
        2024: {
            "学校整体": {"yiben_rate": 86.5, "tekong_rate": 89.2, "top_school_count": 305, "remarks": ""},
        }
    },
    "麓山国际实验学校": {
        2024: {
            "学校整体": {"yiben_rate": 93.0, "tekong_rate": 96.0, "top_school_count": 480, "remarks": ""},
        }
    },
    "长沙外国语学校": {
        2023: {
            "学校整体": {"yiben_rate": 22.0, "tekong_rate": None, "remarks": "2017年数据较旧，外语特色"},
        }
    },
    "望城区第一中学": {
        2023: {
            "学校整体": {"yiben_rate": 56.0, "tekong_rate": None, "top_school_count": 120, "remarks": "2023年特殊类本科率93%+"},
        },
        2024: {
            "学校整体": {"yiben_rate": 65.0, "tekong_rate": 72.0, "top_school_count": 150, "remarks": ""},
        }
    },
    "麓山滨江实验学校": {
        2022: {
            "学校整体": {"yiben_rate": 55.0, "tekong_rate": None, "top_school_count": None, "remarks": "2022年数据，麓山班一本率92-94%"},
        },
        2024: {
            "普通班": {"yiben_rate": 92.0, "tekong_rate": 94.0, "remarks": "麓山班一本率"},
            "学校整体": {"yiben_rate": 60.0, "tekong_rate": 70.0, "remarks": ""},
        }
    },
    "东雅中学": {
        2024: {
            "学校整体": {"yiben_rate": 85.0, "tekong_rate": 90.0, "gaokao_count": 190, "remarks": "2024年首届高考，190人参考"},
        }
    },
    "长沙铁路第一中学": {
        2023: {
            "学校整体": {"yiben_rate": 80.0, "tekong_rate": 85.0, "remarks": "2023年老牌省示范，阳光班一本率100%"},
        }
    },
    "长郡湘府中学": {
        2023: {
            "学校整体": {"yiben_rate": 52.0, "tekong_rate": None, "remarks": "2023年数据，长郡班一本率96%+"},
        }
    },
    "湖南省地质中学": {
        2023: {
            "学校整体": {"yiben_rate": 55.0, "tekong_rate": None, "remarks": "近年数据，李四光班为特色"},
        },
        2024: {
            "学校整体": {"yiben_rate": 58.0, "tekong_rate": 65.0, "remarks": ""},
        }
    },
    "长沙市第二十一中学": {
        2023: {
            "学校整体": {"yiben_rate": 28.0, "tekong_rate": None, "remarks": "2023年数据，一中班一本率70%+"},
            "普通班": {"yiben_rate": 70.0, "tekong_rate": None, "remarks": "一中班一本率70%+，有600分+学生"},
        }
    },
    "雅礼书院中学": {
        2023: {
            "学校整体": {"yiben_rate": 85.0, "tekong_rate": 90.0, "remarks": "雅礼班特色，集团支持强"},
        },
        2024: {
            "学校整体": {"yiben_rate": 86.0, "tekong_rate": 91.0, "remarks": ""},
        }
    },
    "长沙市第十五中学": {
        2023: {
            "学校整体": {"yiben_rate": 21.0, "tekong_rate": None, "remarks": "2009年数据较旧，近年雅礼班成绩较好"},
        }
    },
    "长沙市第十一中学": {
        2023: {
            "学校整体": {"yiben_rate": 40.0, "tekong_rate": None, "remarks": "美术/音乐班为特色，2020年本科率85%"},
        }
    },
    "长沙市田家炳实验中学": {
        2023: {
            "学校整体": {"yiben_rate": 45.0, "tekong_rate": None, "benke_rate": 80.0, "remarks": "省示范中较靠后，历史较长"},
        }
    },
}


def seed_manual_data(db: CollegeDataDB = None) -> dict:
    """批量导入手动数据"""
    db = db or get_db()
    validator = CrossValidator(db)
    
    stats = {"imported": 0, "skipped": 0}
    
    for school_name, years_data in MANUAL_DATA.items():
        for year, class_types in years_data.items():
            for class_type, fields in class_types.items():
                # 检查是否已有更高质量数据
                existing = db.get_rate_data(school_name, year, class_type)
                if existing and existing.confidence >= 0.9:
                    stats["skipped"] += 1
                    continue
                
                data = CollegeRateData(
                    school_name=normalize_school_name(school_name),
                    year=year,
                    class_type=class_type,
                    yiben_rate=fields.get("yiben_rate"),
                    tekong_rate=fields.get("tekong_rate"),
                    benke_rate=fields.get("benke_rate"),
                    gaokao_count=fields.get("gaokao_count"),
                    top_school_count=fields.get("top_school_count"),
                    remarks=fields.get("remarks", ""),
                    source="manual",
                    sources=["manual"],
                    confidence=0.7,  # 手动录入中等可信度
                    verified=False,
                    crawl_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    update_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    raw_data={"origin": "manual_seed_from_md"}
                )
                db.upsert_rate_data(data)
                stats["imported"] += 1
    
    # 批量交叉验证
    print("Running cross-validation...")
    val_results = validator.validate_all_batch()
    stats["validation"] = val_results
    
    return stats


def export_to_json(db: CollegeDataDB = None, output_path: Path = None) -> dict:
    """导出数据为JSON（供前端或其他系统使用）"""
    db = db or get_db()
    output_path = output_path or (Path(__file__).parent.parent.parent / "data" / "college_data_export.json")
    
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM college_rate_data ORDER BY school_name, year")
        rows = [dict(row) for row in cur.fetchall()]
        
        cur.execute("SELECT * FROM verification_records ORDER BY school_name, year")
        verifications = [dict(row) for row in cur.fetchall()]
    
    export_data = {
        "version": "2026-v1",
        "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "description": "长沙中考志愿系统 - 高考升学率数据",
        "records": rows,
        "verifications": verifications,
        "stats": db.get_stats()
    }
    
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(export_data, f, ensure_ascii=False, indent=2)
    
    return {"file": str(output_path), "records": len(rows)}


if __name__ == "__main__":
    print("=" * 50)
    print("高考升学率数据注入脚本")
    print("=" * 50)
    
    db = get_db()
    
    print("\n[1/2] 导入手动数据...")
    stats = seed_manual_data(db)
    print(f"导入完成: 新增{stats['imported']}条, 跳过{stats['skipped']}条(已有高质量数据)")
    if "validation" in stats:
        v = stats["validation"]
        print(f"交叉验证: 共验证{v['validated']}条, 确认{v['confirmed']}条, 分歧{v['contradictory']}条, 待处理{v['pending']}条")
    
    print("\n[2/2] 导出JSON...")
    result = export_to_json(db)
    print(f"导出完成: {result['records']}条记录 → {result['file']}")
    
    print("\n数据库统计:", db.get_stats())
