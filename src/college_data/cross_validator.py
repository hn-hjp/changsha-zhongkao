#!/usr/bin/env python3
"""
交叉验证引擎
对多源采集数据进行一致性比对，输出可信度评分
"""

import statistics
from typing import List, Dict, Optional, Tuple, Any
from dataclasses import dataclass, field

from .models import CollegeRateData, VerificationRecord, normalize_school_name
from .database import CollegeDataDB, get_db


class CrossValidator:
    """
    交叉验证引擎
    
    核心逻辑：
    1. 收集同一学校、同一年的所有来源数据
    2. 计算各指标的均值、中位数、标准差
    3. 标准差越小 → 共识越强 → 可信度越高
    4. 异常值标记 → 进入人工复核队列
    """
    
    # 标准差阈值（百分比）
    THRESHOLD_EXCELLENT = 2.0   # <2% → 高度可信
    THRESHOLD_GOOD = 5.0        # <5% → 较好可信度
    THRESHOLD_FAIR = 10.0       # <10% → 一般可信度
    THRESHOLD_POOR = 20.0       # >20% → 需人工复核
    
    # 最少来源数
    MIN_SOURCES_FOR_VALIDATION = 2
    MIN_SOURCES_FOR_HIGH_CONFIDENCE = 3
    
    def __init__(self, db: Optional[CollegeDataDB] = None):
        self.db = db or get_db()
    
    def validate(self, school_name: str, year: int, 
                 class_type: str = "学校整体") -> VerificationRecord:
        """
        对指定学校某年数据进行交叉验证
        返回：VerificationRecord（验证结果）
        """
        school = normalize_school_name(school_name)
        
        # 获取所有来源数据
        sources_data = self.db.get_multi_source_data(school, year, class_type)
        
        if not sources_data:
            return VerificationRecord(
                school_name=school,
                year=year,
                class_type=class_type,
                sources_checked=[],
                source_data={},
                verification_status="no_data"
            )
        
        # 构建来源数据字典
        source_dict: Dict[str, Dict[str, Any]] = {}
        for d in sources_data:
            source_dict[d.source] = {
                "yiben_rate": d.yiben_rate,
                "tekong_rate": d.tekong_rate,
                "benke_rate": d.benke_rate,
                "gaokao_count": d.gaokao_count,
                "yiken_count": d.yiken_count,
                "tekong_count": d.tekong_count,
                "top_school_count": d.top_school_count,
                "confidence": d.confidence,
                "remarks": d.remarks
            }
        
        sources_checked = list(source_dict.keys())
        
        # 计算共识值
        yiben_rates = [d.yiben_rate for d in sources_data if d.yiben_rate is not None]
        tekong_rates = [d.tekong_rate for d in sources_data if d.tekong_rate is not None]
        benke_rates = [d.benke_rate for d in sources_data if d.benke_rate is not None]
        
        consensus_yiben = self._calc_consensus(yiben_rates)
        consensus_tekong = self._calc_consensus(tekong_rates)
        consensus_benke = self._calc_consensus(benke_rates)
        
        # 计算标准差
        std_yiben = self._calc_std(yiben_rates)
        std_tekong = self._calc_std(tekong_rates)
        std_benke = self._calc_std(benke_rates)
        
        # 检测异常
        anomalies = self._detect_anomalies(sources_data, consensus_yiben, consensus_tekong)
        
        # 计算综合可信度
        confidence = self._calc_confidence(
            sources_checked, std_yiben, std_tekong, len(sources_data)
        )
        
        # 确定验证状态
        status = self._determine_status(
            sources_checked, std_yiben, std_tekong, anomalies
        )
        
        # 是否需要人工复核
        # 只有真正矛盾（contradictory）或可信度低才进复核队列
        # "来源不足"状态本身不等于需要人工复核（单源高可信度数据可直接使用）
        need_manual_review = (
            (status == "contradictory") or
            (confidence < 0.4)
        )
        
        v = VerificationRecord(
            school_name=school,
            year=year,
            class_type=class_type,
            sources_checked=sources_checked,
            source_data=source_dict,
            consensus_yiben=consensus_yiben,
            consensus_tekong=consensus_tekong,
            std_yiben=std_yiben,
            std_tekong=std_tekong,
            confidence=confidence,
            verification_status=status,
            anomalies=anomalies,
            need_manual_review=need_manual_review,
            verified_at="",
            verified_by="system"
        )
        
        # 存入数据库
        self.db.upsert_verification(v)
        
        # 如果需要人工复核，加入复核队列
        if need_manual_review:
            self._add_to_review_queue(school, year, class_type, anomalies, source_dict)
        
        return v
    
    def _calc_consensus(self, values: List[float]) -> Optional[float]:
        """计算共识值（中位数，更稳健）"""
        if not values:
            return None
        if len(values) == 1:
            return values[0]
        return round(statistics.median(values), 2)
    
    def _calc_std(self, values: List[float]) -> float:
        """计算标准差"""
        if len(values) < 2:
            return 0.0
        return round(statistics.stdev(values), 2)
    
    def _calc_confidence(self, sources: List[str], 
                        std_yiben: float, std_tekong: float,
                        total_records: int) -> float:
        """
        计算综合可信度 0.0-1.0
        
        因素：
        1. 来源数量（越多越可信）
        2. 一本率标准差（越小越可信）
        3. 特控率标准差（越小越可信）
        """
        # 来源数量得分（最多3个来源满分）
        source_score = min(len(sources) / self.MIN_SOURCES_FOR_HIGH_CONFIDENCE, 1.0) * 0.3
        
        # 一本率一致性得分
        if std_yiben == 0.0:
            yiben_score = 0.35
        elif std_yiben < self.THRESHOLD_EXCELLENT:
            yiben_score = 0.35
        elif std_yiben < self.THRESHOLD_GOOD:
            yiben_score = 0.30
        elif std_yiben < self.THRESHOLD_FAIR:
            yiben_score = 0.20
        elif std_yiben < self.THRESHOLD_POOR:
            yiben_score = 0.10
        else:
            yiben_score = 0.0
        
        # 特控率一致性得分
        if std_tekong == 0.0:
            tekong_score = 0.35
        elif std_tekong < self.THRESHOLD_EXCELLENT:
            tekong_score = 0.35
        elif std_tekong < self.THRESHOLD_GOOD:
            tekong_score = 0.30
        elif std_tekong < self.THRESHOLD_FAIR:
            tekong_score = 0.20
        elif std_tekong < self.THRESHOLD_POOR:
            tekong_score = 0.10
        else:
            tekong_score = 0.0
        
        return round(min(source_score + yiben_score + tekong_score, 1.0), 2)
    
    def _determine_status(self, sources: List[str],
                         std_yiben: float, std_tekong: float,
                         anomalies: List[str]) -> str:
        """判定验证状态"""
        if len(sources) < self.MIN_SOURCES_FOR_VALIDATION:
            return "insufficient_sources"
        
        if std_yiben > self.THRESHOLD_POOR or std_tekong > self.THRESHOLD_POOR:
            return "contradictory"
        
        if anomalies:
            return "needs_review"
        
        if std_yiben < self.THRESHOLD_EXCELLENT and std_tekong < self.THRESHOLD_EXCELLENT:
            return "confirmed"
        
        if std_yiben < self.THRESHOLD_GOOD and std_tekong < self.THRESHOLD_GOOD:
            return "confirmed"
        
        return "pending"
    
    def _detect_anomalies(self, sources_data: List[CollegeRateData],
                          consensus_yiben: Optional[float],
                          consensus_tekong: Optional[float]) -> List[str]:
        """
        三重校验规则检测异常数据

        校验1：同一学校同一年份，教育局官方全校率 ≈ 学校喜报全校率（差值>3%标记存疑）
        校验2：普通班平均特控率 一定 ≤ 学校整体特控率（重点班拉高均值，若更高判定数据混杂）
        校验3：特控率 ≥ 本科率（逻辑校验）
        """
        anomalies = []

        # 按类型分组
        school_wide = [d for d in sources_data if d.class_type == "学校整体"]
        normal_class = [d for d in sources_data if d.class_type == "普通班"]

        for d in sources_data:
            anomaly_detail = []

            # 校验3：特控率与一本率/本科率逻辑
            if d.tekong_rate is not None and d.yiben_rate is not None:
                if d.tekong_rate < d.yiben_rate - 2:
                    anomaly_detail.append(f"特控率{d.tekong_rate}%<一本率{d.yiben_rate}%（湖南特控≥一本，异常）")

            # 校验3b：特控率 vs 本科率
            if d.tekong_rate is not None and d.benke_rate is not None:
                if d.tekong_rate > d.benke_rate + 5:
                    anomaly_detail.append(f"特控率{d.tekong_rate}%>本科率{d.benke_rate}%（逻辑矛盾）")

            # 校验2：普通班特控率 vs 学校整体特控率
            if d.class_type == "普通班" and consensus_tekong is not None and d.tekong_rate is not None:
                if d.tekong_rate > consensus_tekong + 3:
                    anomaly_detail.append(f"普通班特控率{d.tekong_rate}%>学校整体{consensus_tekong}%（应≤整体，重点班数据混入？）")

            # 校验1：与共识值偏差
            if d.yiben_rate is not None and consensus_yiben is not None:
                diff = abs(d.yiben_rate - consensus_yiben)
                if diff > 5.0:
                    anomaly_detail.append(f"一本率{d.yiben_rate}%与共识{consensus_yiben}%差{diff:.1f}%")

            if d.tekong_rate is not None and consensus_tekong is not None:
                diff = abs(d.tekong_rate - consensus_tekong)
                if diff > 5.0:
                    anomaly_detail.append(f"特控率{d.tekong_rate}%与共识{consensus_tekong}%差{diff:.1f}%")

            # 校验：人数逻辑
            if d.gaokao_count and d.tekong_count:
                implied = d.tekong_count / d.gaokao_count * 100
                if d.tekong_rate and abs(implied - d.tekong_rate) > 3:
                    anomaly_detail.append(f"人数推算特控率{implied:.1f}%与报称{d.tekong_rate}%不符（偏差>{abs(implied-d.tekong_rate):.1f}%）")

            # 备注特殊标注
            flags = []
            if "复读" in d.remarks:
                flags.append("含复读")
            if "艺体" in d.remarks:
                flags.append("含艺体")
            if flags:
                anomaly_detail.append(f"数据{','.join(flags)}，可信度打折")

            if anomaly_detail:
                anomalies.append(f"[{d.source}] " + "; ".join(anomaly_detail))

        # 跨类型交叉校验（校验2核心）
        if school_wide and normal_class:
            sw_tekong = consensus_tekong or self._calc_consensus(
                [d.tekong_rate for d in school_wide if d.tekong_rate is not None])
            for nc in normal_class:
                if nc.tekong_rate and sw_tekong and nc.tekong_rate > sw_tekong + 2:
                    anomalies.append(
                        f"[校验2] 普通班{nc.tekong_rate}%>学校整体{sw_tekong}%："
                        "疑似普通班数据混杂重点班样本，需拆分重新确认"
                    )

        return anomalies
    
    def _add_to_review_queue(self, school: str, year: int, class_type: str,
                             anomalies: List[str], source_data: Dict):
        """加入人工复核队列"""
        import json
        from datetime import datetime
        
        reason = f"标准差过大或来源不足：{', '.join(anomalies[:2])}" if anomalies else "多源数据分歧大"
        
        with self.db.get_cursor() as cur:
            cur.execute("""
                INSERT OR IGNORE INTO manual_review_queue 
                (school_name, year, class_type, reason, raw_data, priority, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                school, year, class_type, reason,
                json.dumps(source_data, ensure_ascii=False),
                5, datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))


    def validate_all_batch(self) -> Dict[str, Any]:
        """
        对数据库中所有数据进行交叉验证
        批量运行，返回统计结果
        """
        results = {"validated": 0, "confirmed": 0, "contradictory": 0, "pending": 0}
        
        # 获取所有学校-年份组合
        with self.db.get_cursor() as cur:
            cur.execute("""
                SELECT DISTINCT school_name, year, class_type 
                FROM college_rate_data
            """)
            combinations = cur.fetchall()
        
        for row in combinations:
            v = self.validate(row['school_name'], row['year'], row['class_type'])
            results["validated"] += 1
            if v.verification_status == "confirmed":
                results["confirmed"] += 1
            elif v.verification_status == "contradictory":
                results["contradictory"] += 1
            else:
                results["pending"] += 1
        
        return results


def validate_and_store(db: Optional[CollegeDataDB] = None) -> Dict[str, Any]:
    """
    对数据库中所有数据进行交叉验证
    批量运行，返回统计结果
    """
    validator = CrossValidator(db)
    return validator.validate_all_batch()


if __name__ == "__main__":
    results = validate_and_store()
    print("交叉验证结果:", results)
