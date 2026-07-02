#!/usr/bin/env python3
"""
长沙中考数据多源采集系统
模块4: 数据质量评分器 - 对每个数据源和数据点进行质量评分

评分维度：
1. 来源可信度（source_reliability）：P0官方=100分，P4论坛=40分
2. 数据完整性（completeness）：必填字段是否完整
3. 数据一致性（consistency）：多源数据是否一致
4. 时效性（recency）：数据是否为最新年份
5. 格式规范度（format_quality）：是否符合标准格式

综合评分 = 来源可信度×0.35 + 完整性×0.25 + 一致性×0.25 + 时效性×0.10 + 格式规范×0.05

入库决策：
- ≥80分：✅ 优质数据，直接入库
- 60-80分：⚠️ 良好数据，建议入库
- 40-60分：⚠️ 一般数据，需审核后入库
- <40分：❌ 低质量，暂不入库
"""

import re
import json
import sqlite3
import hashlib
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass, field
from collections import defaultdict


# ============================================================
# 评分常量
# ============================================================

class SourceTier:
    """来源层级评分"""
    P0_OFFICIAL_GOV = 100      # 政府官网
    P1_OFFICIAL_EDU = 90       # 教育厅/教育局
    P2_AUTHORITY_MEDIA = 75    # 权威媒体
    P3_EDU_PLATFORM = 60       # 教育平台
    P4_LOCAL_MEDIA = 55        # 本地媒体
    P5_FORUM = 40              # 论坛社区
    P6_SOCIAL = 30             # 社交媒体
    P7_UNKNOWN = 20            # 未知来源


@dataclass
class QualityScore:
    """质量评分详情"""
    source_reliability: float = 0.0     # 来源可信度
    completeness: float = 0.0            # 数据完整性
    consistency: float = 0.0            # 数据一致性
    recency: float = 0.0                # 时效性
    format_quality: float = 0.0         # 格式规范度
    
    overall: float = 0.0               # 综合评分
    decision: str = "unknown"          # 入库决策
    
    # 评分理由
    reasons: List[str] = field(default_factory=list)
    
    def calculate(self):
        """计算综合评分"""
        # 权重
        W_RELIABILITY = 0.35
        W_COMPLETENESS = 0.25
        W_CONSISTENCY = 0.25
        W_RECENCY = 0.10
        W_FORMAT = 0.05
        
        self.overall = (
            self.source_reliability * W_RELIABILITY +
            self.completeness * W_COMPLETENESS +
            self.consistency * W_CONSISTENCY +
            self.recency * W_RECENCY +
            self.format_quality * W_FORMAT
        )
        self.overall = round(self.overall, 2)
        
        # 决策（阈值0-1范围）
        if self.overall >= 0.80:
            self.decision = "✅ 优质，直接入库"
        elif self.overall >= 0.60:
            self.decision = "⚠️ 良好，建议入库"
        elif self.overall >= 0.40:
            self.decision = "⚠️ 一般，需审核"
        else:
            self.decision = "❌ 低质量，暂不入库"


@dataclass
class DataPointQuality:
    """数据点质量"""
    key: Any                      # DataPointKey
    school_name: str
    year: int
    batch: int
    
    # 多来源数据
    values: Dict[str, Dict] = field(default_factory=dict)  # source_id -> {score, rank, quota}
    
    # 各维度评分
    quality: QualityScore = None
    
    # 最终决定
    final_score: Optional[float] = None
    final_rank: Optional[int] = None
    final_quota: Optional[int] = None
    final_source: str = ""       # 最终采用的数据来源


# ============================================================
# 质量评分器
# ============================================================

class QualityScorer:
    """
    数据质量评分器
    
    评分流程：
    1. 对每个数据源进行可信度评分
    2. 对每个数据点的各字段进行完整性评分
    3. 对多源数据进行一致性评分
    4. 综合计算最终评分和入库建议
    """
    
    def __init__(self, source_registry=None):
        self.source_registry = source_registry
        self._source_tier_cache: Dict[str, int] = {}
    
    def _get_source_tier(self, source_id: str) -> int:
        """获取来源层级评分"""
        if source_id in self._source_tier_cache:
            return self._source_tier_cache[source_id]
        
        tier = SourceTier.P7_UNKNOWN
        if self.source_registry:
            sources = self.source_registry.get_all(enabled_only=False)
            for s in sources:
                if s.source_id == source_id:
                    tier = {
                        0: SourceTier.P0_OFFICIAL_GOV,
                        1: SourceTier.P1_OFFICIAL_EDU,
                        2: SourceTier.P2_AUTHORITY_MEDIA,
                        3: SourceTier.P3_EDU_PLATFORM,
                        4: SourceTier.P4_LOCAL_MEDIA,
                        5: SourceTier.P5_FORUM,
                        6: SourceTier.P6_SOCIAL,
                    }.get(s.priority, SourceTier.P7_UNKNOWN)
                    break
        
        self._source_tier_cache[source_id] = tier
        return tier
    
    def score_source_reliability(self, source_id: str) -> Tuple[float, List[str]]:
        """来源可信度评分"""
        tier = self._get_source_tier(source_id)
        score = tier / 100.0
        reasons = [f"来源层级: {tier}分 (source_id={source_id})"]
        
        # 成功率加成
        if self.source_registry:
            for s in self.source_registry.get_all(enabled_only=False):
                if s.source_id == source_id:
                    if s.success_count > 0:
                        rate = s.success_rate()
                        if rate >= 0.9:
                            score = min(1.0, score + 0.1)
                            reasons.append(f"历史成功率{rate:.0%}，+10%")
                        elif rate < 0.5:
                            score = max(0.0, score - 0.2)
                            reasons.append(f"历史成功率{rate:.0%}，-20%")
                    break
        
        return min(1.0, max(0.0, score)), reasons
    
    def score_completeness(self, record: Dict) -> Tuple[float, List[str]]:
        """
        数据完整性评分
        
        必填：学校名、分数（或位次）
        选填：计划、综合素质要求
        """
        score = 0.0
        reasons = []
        total_fields = 5
        filled_fields = 0
        
        # 学校名（必填）
        if record.get("school_name"):
            filled_fields += 1
        elif record.get("学校名称"):
            filled_fields += 1
        
        # 分数
        if record.get("min_line_score") or record.get("min_line_rank"):
            filled_fields += 1
        
        # 计划
        if record.get("recruit_quota"):
            filled_fields += 1
        
        # 批次
        if record.get("batch"):
            filled_fields += 1
        
        # 年份
        if record.get("year"):
            filled_fields += 1
        
        score = filled_fields / total_fields
        reasons.append(f"字段完整率: {filled_fields}/{total_fields}")
        
        return score, reasons
    
    def score_consistency(self, values_by_source: Dict[str, Dict],
                         cross_validator=None) -> Tuple[float, List[str]]:
        """
        数据一致性评分
        values_by_source: {source_id -> {score, rank, quota}}
        """
        reasons = []
        
        if len(values_by_source) < 2:
            # 单源数据，一致性无法评估
            return 0.7, ["单源数据，一致性默认0.7"]
        
        scores = []
        ranks = []
        quotas = []
        
        for source_id, vals in values_by_source.items():
            if vals.get("score"):
                scores.append(vals["score"])
            if vals.get("rank"):
                ranks.append(vals["rank"])
            if vals.get("quota"):
                quotas.append(vals["quota"])
        
        consistency_score = 1.0
        
        # 分数一致性
        if len(scores) >= 2:
            avg = sum(scores) / len(scores)
            diffs = [abs(s - avg) for s in scores]
            avg_diff = sum(diffs) / len(diffs)
            # 平均差异越小越好，超过10分开始扣分
            if avg_diff > 30:
                consistency_score -= 0.3
                reasons.append(f"分数差异大(avg_diff={avg_diff:.0f})")
            elif avg_diff > 10:
                consistency_score -= 0.1
                reasons.append(f"分数有差异(avg_diff={avg_diff:.0f})")
            else:
                reasons.append(f"分数一致性好(avg_diff={avg_diff:.0f})")
        
        # 位次一致性
        if len(ranks) >= 2:
            avg = sum(ranks) / len(ranks)
            diffs = [abs(r - avg) for r in ranks]
            avg_diff = sum(diffs) / len(diffs)
            if avg_diff > 500:
                consistency_score -= 0.2
                reasons.append(f"位次差异大(avg_diff={avg_diff:.0f})")
            elif avg_diff > 100:
                consistency_score -= 0.1
        
        return max(0.0, consistency_score), reasons if reasons else ["多源数据一致"]
    
    def score_recency(self, data_year: int, current_year: int = None) -> Tuple[float, List[str]]:
        """时效性评分"""
        if current_year is None:
            current_year = datetime.now().year
        
        years_old = current_year - data_year
        reasons = []
        
        if years_old == 0:
            score = 1.0
            reasons.append("数据为今年最新")
        elif years_old == 1:
            score = 0.7
            reasons.append("数据为去年")
        elif years_old == 2:
            score = 0.4
            reasons.append("数据为2年前")
        else:
            score = max(0.1, 0.4 - 0.1 * (years_old - 2))
            reasons.append(f"数据{years_old}年前，较旧")
        
        return score, reasons
    
    def score_format_quality(self, record: Dict) -> Tuple[float, List[str]]:
        """格式规范度评分"""
        score = 1.0
        reasons = []
        
        # 学校名格式
        name = record.get("school_name") or record.get("学校名称", "")
        if name:
            # 常见格式错误
            if len(name) < 3:
                score -= 0.2
                reasons.append("学校名过短")
            if any(c in name for c in ["%", "@", "#", "http"]):
                score -= 0.3
                reasons.append("学校名含特殊字符")
            if "..." in name or "～" in name:
                score -= 0.1
        
        # 分数范围
        score_val = record.get("min_line_score")
        if score_val:
            if not (200 <= score_val <= 750):
                score -= 0.3
                reasons.append(f"分数值异常({score_val})")
        
        # 位次范围
        rank_val = record.get("min_line_rank")
        if rank_val:
            if rank_val < 0 or rank_val > 100000:
                score -= 0.2
                reasons.append(f"位次值异常({rank_val})")
        
        return max(0.0, score), reasons if reasons else ["格式规范"]
    
    def score_datapoint(self, key: Any, values_by_source: Dict[str, Dict],
                      current_year: int = None) -> DataPointQuality:
        """
        对单个数据点进行完整评分
        """
        dq = DataPointQuality(
            key=key,
            school_name=key.school_name if hasattr(key, 'school_name') else str(key),
            year=key.year if hasattr(key, 'year') else current_year,
            batch=key.batch if hasattr(key, 'batch') else 2,
            values=values_by_source,
        )
        
        # 收集各维度评分
        all_reliability = []
        all_completeness = []
        all_consistency = []
        all_recency = []
        all_format = []
        all_reasons = defaultdict(list)
        
        for source_id, vals in values_by_source.items():
            rel, rel_r = self.score_source_reliability(source_id)
            all_reliability.append((rel, source_id))
            
            # 构造完整记录用于完整性评分
            complete_record = {
                'school_name': key.school_name if hasattr(key, 'school_name') else str(key),
                'year': vals.get('year', key.year if hasattr(key, 'year') else current_year),
                'batch': key.batch if hasattr(key, 'batch') else 2,
                **vals
            }
            comp, comp_r = self.score_completeness(complete_record)
            all_completeness.append(comp)
            all_reasons[f"source:{source_id}"].extend(rel_r + comp_r)
            
            rec, rec_r = self.score_recency(vals.get("year", current_year), current_year)
            all_recency.append(rec)
            all_reasons[f"source:{source_id}"].extend(rec_r)
            
            fmq, fmq_r = self.score_format_quality(vals)
            all_format.append(fmq)
            all_reasons[f"source:{source_id}"].extend(fmq_r)
        
        # 一致性（整体评估）
        consis, consis_r = self.score_consistency(values_by_source)
        all_consistency.append(consis)
        
        # 加权平均（按来源可信度）
        total_weight = sum(r for r, _ in all_reliability) if all_reliability else 1.0
        qs = QualityScore()
        
        qs.source_reliability = sum(r * w for (r, _), (_, w) in zip(all_reliability, [(1.0, 1.0)] * len(all_reliability))) / (total_weight * len(all_reliability)) if all_reliability else 0.0
        # 简化：取最高可信度来源的评分
        qs.source_reliability = max(r for r, _ in all_reliability) if all_reliability else 0.3
        qs.completeness = max(all_completeness) if all_completeness else 0.5
        qs.consistency = max(all_consistency) if all_consistency else 0.5
        qs.recency = max(all_recency) if all_recency else 0.5
        qs.format_quality = max(all_format) if all_format else 0.8
        
        qs.calculate()
        
        dq.quality = qs
        
        # 确定最终值（取最高可信度来源的值）
        if all_reliability:
            best_source = max(all_reliability, key=lambda x: x[0])[1]
            best_vals = values_by_source.get(best_source, {})
            dq.final_source = best_source
            dq.final_score = best_vals.get("score")
            dq.final_rank = best_vals.get("rank")
            dq.final_quota = best_vals.get("quota")
        
        return dq
    
    def completeness_score_for(self, record: Dict) -> Tuple[float, List[str]]:
        """对一个记录进行完整性评分"""
        return self.score_completeness(record)
    
    def score_batch(self, datapoints: List[DataPointQuality]) -> Dict:
        """
        批量评分并生成报告
        """
        if not datapoints:
            return {"total": 0, "decision_distribution": {}}
        
        distribution = {"✅优质入库": 0, "⚠️良好入库": 0, "⚠️需审核": 0, "❌不入库": 0}
        total_quality_sum = 0.0
        
        for dq in datapoints:
            if dq.quality:
                total_quality_sum += dq.quality.overall
                dec = dq.quality.decision
                if "优质" in dec:
                    distribution["✅优质入库"] += 1
                elif "良好" in dec:
                    distribution["⚠️良好入库"] += 1
                elif "审核" in dec:
                    distribution["⚠️需审核"] += 1
                else:
                    distribution["❌不入库"] += 1
        
        avg_quality = total_quality_sum / len(datapoints)
        
        return {
            "total_datapoints": len(datapoints),
            "avg_quality": round(avg_quality, 2),
            "decision_distribution": distribution,
            "high_quality_count": distribution["✅优质入库"],
            "review_needed": distribution["⚠️需审核"],
            "rejected": distribution["❌不入库"],
        }


# ============================================================
# 入库决策管理器
# ============================================================

class IngestionDecision:
    """
    入库决策管理器
    
    决策流程：
    1. QualityScorer 给出评分
    2. 根据阈值决定是否入库
    3. 冲突数据进入人工确认队列
    4. 所有决策记录日志
    """
    
    DECISION_THRESHOLDS = {
        "auto_import": 0.80,   # ≥0.80自动入库
        "review_import": 0.60, # ≥0.60需审核后入库
        "reject": 0.40,        # <0.40拒绝入库
    }
    
    def __init__(self, scorer: QualityScorer = None):
        self.scorer = scorer or QualityScorer()
        self.decision_log: List[Dict] = []
    
    def decide(self, datapoint: DataPointQuality) -> str:
        """
        决定是否入库
        返回决策字符串
        """
        if not datapoint.quality:
            return "❌ 无法评分，拒绝入库"
        
        overall = datapoint.quality.overall
        
        if overall >= self.DECISION_THRESHOLDS["auto_import"]:
            decision = "AUTO_IMPORT"
            desc = "✅ 自动入库"
        elif overall >= self.DECISION_THRESHOLDS["review_import"]:
            decision = "REVIEW_IMPORT"
            desc = "⚠️ 需人工审核后入库"
        else:
            decision = "REJECT"
            desc = "❌ 拒绝入库"
        
        # 记录决策
        log_entry = {
            "school": datapoint.school_name,
            "year": datapoint.year,
            "batch": datapoint.batch,
            "quality_score": overall,
            "decision": decision,
            "final_source": datapoint.final_source,
            "timestamp": datetime.now().isoformat(),
        }
        self.decision_log.append(log_entry)
        
        datapoint.decision = decision
        datapoint.decision_desc = desc
        
        return desc
    
    def decide_batch(self, datapoints: List[DataPointQuality]) -> Dict:
        """批量决策"""
        auto_import = []
        review_import = []
        rejected = []
        
        for dq in datapoints:
            dec = self.decide(dq)
            if "自动" in dec:
                auto_import.append(dq)
            elif "审核" in dec:
                review_import.append(dq)
            else:
                rejected.append(dq)
        
        return {
            "auto_import": auto_import,
            "review_import": review_import,
            "rejected": rejected,
            "total": len(datapoints),
            "auto_count": len(auto_import),
            "review_count": len(review_import),
            "rejected_count": len(rejected),
        }
    
    def save_decision_log(self, path: Path = None):
        """保存决策日志"""
        if path is None:
            base_dir = Path(__file__).parent.parent.parent / "data"
            path = base_dir / "ingestion_decision_log.json"
        
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.decision_log[-1000:], f, ensure_ascii=False, indent=2)
        
        return len(self.decision_log)


# ============================================================
# 入口
# ============================================================

if __name__ == "__main__":
    print("=" * 60)
    print("数据质量评分器")
    print("=" * 60)
    
    scorer = QualityScorer()
    
    print("\n来源层级评分标准:")
    print(f"  P0 政府官网: {SourceTier.P0_OFFICIAL_GOV}分")
    print(f"  P1 教育厅/教育局: {SourceTier.P1_OFFICIAL_EDU}分")
    print(f"  P2 权威媒体: {SourceTier.P2_AUTHORITY_MEDIA}分")
    print(f"  P3 教育平台: {SourceTier.P3_EDU_PLATFORM}分")
    print(f"  P4 本地媒体: {SourceTier.P4_LOCAL_MEDIA}分")
    print(f"  P5 论坛: {SourceTier.P5_FORUM}分")
    print(f"  P6 社交媒体: {SourceTier.P6_SOCIAL}分")
    print(f"  P7 未知: {SourceTier.P7_UNKNOWN}分")
    
    print("\n入库阈值:")
    print(f"  ≥80分: ✅ 优质，直接入库")
    print(f"  60-80分: ⚠️ 良好，需审核")
    print(f"  <40分: ❌ 低质量，拒绝")
    
    print("\n评分维度权重:")
    print("  来源可信度: 35%")
    print("  数据完整性: 25%")
    print("  数据一致性: 25%")
    print("  时效性: 10%")
    print("  格式规范: 5%")
