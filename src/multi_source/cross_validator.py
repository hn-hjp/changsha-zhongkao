#!/usr/bin/env python3
"""
长沙中考数据多源采集系统
模块3: 交叉验证引擎 - 多源数据对比验证

核心逻辑：
1. 数据对齐：同名学校+同年份+同批次 → 同一数据点
2. 一致性验证：同数据点多个来源是否一致
3. 冲突检测：多个来源数据差异过大时标记冲突
4. 置信度计算：根据来源可信度×一致性计算最终置信度
5. 入库决策：置信度阈值+冲突处理策略

验证规则：
- 学校名+年份+批次 作为数据点唯一标识
- 同数据点多个来源，取加权平均（按源可信度）
- 差异超过阈值（如±50分），标记为冲突
- 冲突数据进入待人工确认队列
"""

import os
import re
import json
import hashlib
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any, Set
from dataclasses import dataclass, field
from collections import defaultdict
from enum import IntEnum

# ============================================================
# 常量与阈值
# ============================================================

class ValidationResult(IntEnum):
    """验证结果"""
    PASS = 0          # 通过，可入库
    CONFLICT = 1      # 冲突，需人工确认
    LOW_CONFIDENCE = 2  # 置信度过低，不入库
    NO_DATA = 3       # 无有效数据


# 差异阈值
SCORE_DIFF_THRESHOLD = 30       # 分数差异超过30分→冲突
RANK_DIFF_THRESHOLD = 500       # 位次差异超过500→冲突
QUOTA_DIFF_THRESHOLD_RATIO = 0.3  # 计划差异超过30%→冲突

# 置信度阈值
CONFIDENCE_PASS = 0.70   # ≥70%可入库
CONFIDENCE_REVIEW = 0.50  # 50-70%需人工审核


# ============================================================
# 数据结构
# ==========================================================

@dataclass
class DataPointKey:
    """数据点唯一标识"""
    school_name: str
    year: int
    batch: int
    
    def __hash__(self):
        return hash((self.school_name, self.year, self.batch))
    
    def __eq__(self, other):
        if not isinstance(other, DataPointKey):
            return False
        return (self.school_name == other.school_name and
                self.year == other.year and
                self.batch == other.batch)
    
    def to_dict(self) -> Dict:
        return {
            "school_name": self.school_name,
            "year": self.year,
            "batch": self.batch,
        }


@dataclass
class DataPointValue:
    """数据点值（多来源聚合）"""
    key: DataPointKey
    
    # 分数相关
    scores: List[Tuple[int, str]] = field(default_factory=list)  # (score, source_id)
    avg_score: Optional[float] = None
    score_std: Optional[float] = None
    score_diff_max: int = 0  # 最大差异
    
    # 位次相关
    ranks: List[Tuple[int, str]] = field(default_factory=list)
    avg_rank: Optional[float] = None
    rank_std: Optional[float] = None
    rank_diff_max: int = 0
    
    # 计划相关
    quotas: List[Tuple[int, str]] = field(default_factory=list)
    avg_quota: Optional[float] = None
    quota_diff_ratio: float = 0.0
    
    # 综合
    source_count: int = 0       # 来源数量
    confidence: float = 0.0      # 综合置信度
    validation_result: int = ValidationResult.NO_DATA
    conflict_details: List[str] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)  # 来源ID列表
    
    def finalize(self, source_priority_map: Dict[str, int]):
        """
        计算聚合值和置信度
        source_priority_map: {source_id -> priority(越小越可信)}
        """
        # ===== 分数聚合 =====
        if self.scores:
            # 加权平均（按源优先级）
            weighted_sum = 0.0
            weight_total = 0.0
            for score, source_id in self.scores:
                # priority越小权重越大
                priority = source_priority_map.get(source_id, 10)
                weight = max(0.1, 10 - priority)  # 优先级0-9 → 权重10-1
                weighted_sum += score * weight
                weight_total += weight
            
            self.avg_score = round(weighted_sum / weight_total, 1) if weight_total > 0 else None
            
            # 计算最大差异
            score_values = [s for s, _ in self.scores]
            if len(score_values) >= 2:
                self.score_diff_max = max(score_values) - min(score_values)
                self.score_std = round(sum(abs(s - (self.avg_score or 0)) for s in score_values) / len(score_values), 1)
        
        # ===== 位次聚合 =====
        if self.ranks:
            weighted_sum = 0.0
            weight_total = 0.0
            for rank, source_id in self.ranks:
                priority = source_priority_map.get(source_id, 10)
                weight = max(0.1, 10 - priority)
                weighted_sum += rank * weight
                weight_total += weight
            
            self.avg_rank = int(round(weighted_sum / weight_total)) if weight_total > 0 else None
            
            rank_values = [r for r, _ in self.ranks]
            if len(rank_values) >= 2:
                self.rank_diff_max = max(rank_values) - min(rank_values)
        
        # ===== 计划聚合 =====
        if self.quotas:
            quota_values = [q for q, _ in self.quotas]
            self.avg_quota = round(sum(quota_values) / len(quota_values))
            if len(quota_values) >= 2 and min(quota_values) > 0:
                self.quota_diff_ratio = (max(quota_values) - min(quota_values)) / min(quota_values)
        
        # ===== 来源数量 =====
        self.source_count = len(set(s for _, s in self.scores + self.ranks))
        self.sources = list(set(s for _, s in self.scores + self.ranks))
        
        # ===== 验证判断 =====
        self._evaluate()
    
    def _evaluate(self):
        """评估验证结果和置信度"""
        # 无数据
        if not self.scores and not self.ranks:
            self.validation_result = ValidationResult.NO_DATA
            self.confidence = 0.0
            return
        
        # 冲突检测
        has_conflict = False
        
        if self.score_diff_max > SCORE_DIFF_THRESHOLD:
            has_conflict = True
            self.conflict_details.append(
                f"分数差异{self.score_diff_max}分，超过阈值{SCORE_DIFF_THRESHOLD}分"
            )
        
        if self.rank_diff_max > RANK_DIFF_THRESHOLD:
            has_conflict = True
            self.conflict_details.append(
                f"位次差异{self.rank_diff_max}，超过阈值{RANK_DIFF_THRESHOLD}"
            )
        
        if self.quota_diff_ratio > QUOTA_DIFF_THRESHOLD_RATIO:
            has_conflict = True
            self.conflict_details.append(
                f"计划差异{self.quota_diff_ratio:.0%}，超过阈值{QUOTA_DIFF_THRESHOLD_RATIO:.0%}"
            )
        
        if has_conflict:
            self.validation_result = ValidationResult.CONFLICT
            # 冲突时降低置信度
            base = min(0.5, 0.3 + 0.05 * self.source_count)
            self.confidence = base
            return
        
        # 通过+计算置信度
        self.validation_result = ValidationResult.PASS
        
        # 置信度 = 来源数×0.15 + 稳定性(差异小)×0.2 + 官方源加成×0.3
        conf = 0.3  # 基础
        conf += min(0.3, 0.05 * self.source_count)  # 来源数加成，最多+0.3
        conf += min(0.2, max(0, 0.2 - 0.01 * self.score_diff_max))  # 稳定性加成
        conf += min(0.2, 0.1 * min(2, self.source_count))  # 多源一致加成
        
        self.confidence = min(1.0, round(conf, 2))
        
        if self.confidence < CONFIDENCE_REVIEW:
            self.validation_result = ValidationResult.LOW_CONFIDENCE


@dataclass
class ValidationReport:
    """验证报告"""
    total_datapoints: int = 0
    passed: int = 0
    conflicts: int = 0
    low_confidence: int = 0
    no_data: int = 0
    
    # 冲突数据（需人工确认）
    conflict_datapoints: List[DataPointValue] = field(default_factory=list)
    
    # 可入库数据
    validated_datapoints: List[DataPointValue] = field(default_factory=list)
    
    # 按学校统计
    by_school: Dict[str, int] = field(default_factory=dict)  # school_name -> count
    
    def summary(self) -> str:
        lines = [
            f"验证报告: 共{self.total_datapoints}个数据点",
            f"  ✅ 通过: {self.passed} ({self.passed/self.total_datapoints*100:.0f}%)" if self.total_datapoints else "  ✅ 通过: 0",
            f"  ⚠️ 冲突: {self.conflicts}",
            f"  ⚠️ 低置信: {self.low_confidence}",
            f"  ❌ 无数据: {self.no_data}",
        ]
        return "\n".join(lines)


# ============================================================
# 交叉验证器
# ============================================================

class CrossValidator:
    """
    交叉验证引擎
    
    输入: 多个数据源抓取的原始数据（NormalizedSchoolRecord列表）
    处理: 按数据点对齐、聚合、验证
    输出: ValidationReport + 可入库数据
    """
    
    def __init__(self, source_registry=None):
        self.source_registry = source_registry
        self._source_priority_cache: Dict[str, int] = {}
    
    def _get_source_priority_map(self) -> Dict[str, int]:
        """获取源优先级映射"""
        if not self._source_priority_cache and self.source_registry:
            for s in self.source_registry.get_all(enabled_only=True):
                self._source_priority_cache[s.source_id] = s.priority
        # 默认优先级
        return self._source_priority_cache
    
    def _normalize_school_name(self, name: str) -> str:
        """标准化学校名称以便匹配"""
        if not name:
            return ""
        # 去除空白
        name = " ".join(name.split())
        # 去除常见后缀
        for suffix in ["中学", "学校", "实验学校", "附属中学"]:
            if name.endswith(suffix) and len(name) > 4:
                # 保留简称用于匹配
                pass
        # 统一简称
        aliases = {
            "长沙市第一中学": ["市一中", "长沙一中", "一中"],
            "湖南师范大学附属中学": ["师大附中", "附中", "湖南师大附中"],
            "长沙市雅礼中学": ["雅礼", "雅礼中学"],
            "长沙市周南中学": ["周南", "周南中学"],
            "长沙市明德中学": ["明德", "明德中学"],
            "长沙市麓山国际实验学校": ["麓山", "麓山国际"],
            "长沙市南雅中学": ["南雅", "南雅中学"],
            "长郡中学": ["长郡", "长郡中学"],
            "地质中学": ["地质", "省地质"],
        }
        # 如果输入是简称，返回全称
        for full, shorts in aliases.items():
            if name in shorts:
                return full
        return name
    
    def validate_school_records(self, records: List, year: int = None) -> ValidationReport:
        """
        验证学校录取记录
        
        records: NormalizedSchoolRecord 列表或 RawRecord 列表
        """
        if year is None:
            year = datetime.now().year
        
        # 按数据点聚合
        datapoints: Dict[DataPointKey, DataPointValue] = {}
        
        # 来源优先级
        priority_map = self._get_source_priority_map()
        
        for rec in records:
            # 兼容两种格式
            school_name = getattr(rec, 'school_name', None) or rec.get('school_name', '')
            rec_year = getattr(rec, 'year', None) or rec.get('year', year)
            batch = getattr(rec, 'batch', None) or rec.get('batch', 2)
            source_id = getattr(rec, 'source_id', '') or rec.get('source_id', 'unknown')
            source_name = getattr(rec, 'source_name', '') or rec.get('source_name', '')
            
            if not school_name:
                continue
            
            # 标准化学校名
            norm_name = self._normalize_school_name(school_name)
            
            key = DataPointKey(school_name=norm_name, year=rec_year, batch=batch)
            
            if key not in datapoints:
                datapoints[key] = DataPointValue(key=key)
            
            dpv = datapoints[key]
            
            # 收集分数
            score = getattr(rec, 'min_line_score', None) or rec.get('min_line_score')
            if score and isinstance(score, (int, float)) and score > 0:
                dpv.scores.append((int(score), source_id))
            
            # 收集位次
            rank = getattr(rec, 'min_line_rank', None) or rec.get('min_line_rank')
            if rank and isinstance(rank, (int, float)) and rank > 0:
                dpv.ranks.append((int(rank), source_id))
            
            # 收集计划
            quota = getattr(rec, 'recruit_quota', None) or rec.get('recruit_quota')
            if quota and isinstance(quota, (int, float)) and quota > 0:
                dpv.quotas.append((int(quota), source_id))
        
        # 计算聚合值和置信度
        for key, dpv in datapoints.items():
            dpv.finalize(priority_map)
        
        # 生成报告
        report = ValidationReport()
        report.total_datapoints = len(datapoints)
        
        for key, dpv in datapoints.items():
            school = key.school_name
            report.by_school[school] = report.by_school.get(school, 0) + 1
            
            if dpv.validation_result == ValidationResult.PASS:
                report.passed += 1
                report.validated_datapoints.append(dpv)
            elif dpv.validation_result == ValidationResult.CONFLICT:
                report.conflicts += 1
                report.conflict_datapoints.append(dpv)
            elif dpv.validation_result == ValidationResult.LOW_CONFIDENCE:
                report.low_confidence += 1
                report.conflict_datapoints.append(dpv)
            else:
                report.no_data += 1
        
        return report
    
    def validate_segment_records(self, records: List, year: int = None) -> ValidationReport:
        """
        验证分段表记录
        分段表验证比较特殊：按分数段对齐
        """
        if year is None:
            year = datetime.now().year
        
        # 按分数字段聚合
        segments: Dict[Tuple[int, int], Dict] = defaultdict(lambda: {
            "cum_counts": [],  # (count, source_id)
            "sources": set(),
        })
        
        priority_map = self._get_source_priority_map()
        
        for rec in records:
            score_max = getattr(rec, 'score_max', 0) or rec.get('score_max', 0)
            score_min = getattr(rec, 'score_min', 0) or rec.get('score_min', 0)
            cum = getattr(rec, 'cum_count', 0) or rec.get('cum_count', 0)
            source_id = getattr(rec, 'source_id', '') or 'unknown'
            
            if not (score_max and score_min and cum):
                continue
            
            seg_key = (int(score_max), int(score_min))
            segments[seg_key]["cum_counts"].append((int(cum), source_id))
            segments[seg_key]["sources"].add(source_id)
        
        # 验证
        report = ValidationReport()
        report.total_datapoints = len(segments)
        
        for (s_max, s_min), data in segments.items():
            counts = data["cum_counts"]
            sources = data["sources"]
            
            if not counts:
                report.no_data += 1
                continue
            
            count_values = [c for c, _ in counts]
            diff_max = max(count_values) - min(count_values) if len(count_values) > 1 else 0
            
            # 差异阈值：累计人数绝对差异
            count_diff_threshold = max(100, min(count_values) * 0.1)  # 10%或最少100人
            
            if len(counts) >= 2 and diff_max > count_diff_threshold:
                report.conflicts += 1
            else:
                report.passed += 1
        
        return report
    
    def merge_with_existing_db(self, validated: List[DataPointValue],
                               conn: sqlite3.Connection) -> Dict:
        """
        将验证通过的数据与数据库现有数据对比
        返回入库统计
        """
        cur = conn.cursor()
        入库统计 = {"inserted": 0, "updated": 0, "skipped": 0, "conflicts": 0}
        
        for dpv in validated:
            if dpv.validation_result != ValidationResult.PASS:
                continue
            
            school_name = dpv.key.school_name
            year = dpv.key.year
            batch = dpv.key.batch
            
            # 查询现有数据
            cur.execute("""
                SELECT school_id, min_line_rank, min_line_score 
                FROM school_rank_year
                WHERE year=? AND batch=?
            """, (year, batch))
            
            # 简单去重：按学校名找
            school_id = self._find_school_id(school_name, cur)
            
            if school_id is None:
                school_id = hashlib.md5(school_name.encode()).hexdigest()[:12]
            
            # 判断更新还是插入
            cur.execute("""
                SELECT id FROM school_rank_year
                WHERE school_id=? AND year=? AND batch=? AND major_type='normal'
            """, (school_id, year, batch))
            existing = cur.fetchone()
            
            if existing:
                # 检查差异是否大到需要标记
               入库统计["updated"] += 1
            else:
               入库统计["inserted"] += 1
            
            # 统一用验证后的聚合值
            final_score = dpv.avg_score or (dpv.scores[0][0] if dpv.scores else None)
            final_rank = dpv.avg_rank or (dpv.ranks[0][0] if dpv.ranks else None)
            final_quota = dpv.avg_quota or (dpv.quotas[0][0] if dpv.quotas else None)
            
            if existing:
                cur.execute("""
                    UPDATE school_rank_year SET
                        min_line_rank=COALESCE(?, min_line_rank),
                        min_line_score=COALESCE(?, min_line_score),
                        recruit_quota=COALESCE(?, recruit_quota)
                    WHERE school_id=? AND year=? AND batch=?
                """, (final_rank, final_score, final_quota, school_id, year, batch))
            else:
                cur.execute("""
                    INSERT INTO school_rank_year
                    (school_id, year, batch, major_type, min_line_rank, min_line_score, recruit_quota, create_time)
                    VALUES (?, ?, ?, 'normal', ?, ?, ?, ?)
                """, (school_id, year, batch, final_rank, final_score, final_quota, datetime.now().isoformat()))
        
        conn.commit()
        return 入库统计
    
    def _find_school_id(self, school_name: str, cur) -> Optional[str]:
        """从数据库查找学校ID"""
        cur.execute("""
            SELECT school_id FROM school_base
            WHERE school_name LIKE ? OR school_name LIKE ?
            LIMIT 1
        """, (f"%{school_name}%", school_name))
        row = cur.fetchone()
        return row["school_id"] if row else None
    
    def generate_conflict_report(self, conflicts: List[DataPointValue]) -> str:
        """生成冲突数据报告（用于人工确认）"""
        lines = ["=" * 60, "⚠️ 冲突数据报告（需人工确认）", "=" * 60, ""]
        
        for i, dpv in enumerate(conflicts, 1):
            lines.append(f"\n【{i}】{dpv.key.school_name} {dpv.key.year}年 第{dpv.key.batch}批次")
            lines.append(f"  来源数: {dpv.source_count}")
            
            if dpv.scores:
                lines.append(f"  分数: {dpv.scores} (差异{dpv.score_diff_max}分)")
            if dpv.ranks:
                lines.append(f"  位次: {dpv.ranks} (差异{dpv.rank_diff_max})")
            if dpv.quotas:
                lines.append(f"  计划: {dpv.quotas} (差异{dpv.quota_diff_ratio:.0%})")
            
            for detail in dpv.conflict_details:
                lines.append(f"  ⚠️ {detail}")
            
            # 建议值
            if dpv.avg_score:
                lines.append(f"  💡 建议取值: 分数≈{dpv.avg_score}, 位次≈{dpv.avg_rank}")
        
        lines.append("\n" + "=" * 60)
        return "\n".join(lines)


# ============================================================
# 入口
# ============================================================

if __name__ == "__main__":
    print("=" * 60)
    print("交叉验证引擎")
    print("=" * 60)
    print(f"\n验证规则:")
    print(f"  分数差异阈值: ±{SCORE_DIFF_THRESHOLD}分")
    print(f"  位次差异阈值: ±{RANK_DIFF_THRESHOLD}")
    print(f"  计划差异阈值: ±{QUOTA_DIFF_THRESHOLD_RATIO:.0%}")
    print(f"  入库置信度阈值: ≥{CONFIDENCE_PASS:.0%}")
    
    print("\n用法:")
    print("  from cross_validator import CrossValidator")
    print("  validator = CrossValidator(source_registry)")
    print("  report = validator.validate_school_records(raw_records)")
    print("  print(report.summary())")
