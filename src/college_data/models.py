#!/usr/bin/env python3
"""
高考升学率数据模型
支持2023/2024/2025/2026届，数据覆盖普通班和学校整体两个维度
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional, List, Dict, Any
from enum import Enum
import json

TARGET_YEARS = [2022, 2023, 2024, 2025, 2026]


class ClassType(Enum):
    """班级类型"""
    NORMAL_CLASS = "普通班"       # 普通班升学率
    SCHOOL_WIDE = "学校整体"      # 学校整体升学率


class DataSource(Enum):
    """数据来源平台"""
    BAIDU = "baidu"               # 百度搜索
    SCHOOL_OFFICIAL = "school_official"  # 学校官网
    TIKTOK = "tiktok"            # 抖音
    XIAOHONGSHU = "xiaohongshu"  # 小红书
    WECHAT = "wechat"            # 微信搜一搜
    EDUCATION_BUREAU = "edu_bureau"  # 教育局文件
    MANUAL = "manual"             # 手动录入


@dataclass
class CollegeRateData:
    """
    单条升学率数据记录
    """
    # 标识
    id: Optional[int] = None
    
    # 学校信息
    school_name: str = ""
    school_name_alias: str = ""   # 别名（如"长郡"对应"长郡中学"）
    
    # 年份（高考年份）
    year: int = 0                 # 2023/2024/2025/2026
    
    # 班级类型
    class_type: str = "学校整体"   # "普通班" 或 "学校整体"
    
    # 升学率数据（百分比，e.g. 85.3 表示 85.3%）
    yiben_rate: Optional[float] = None      # 一本上线率
    tekong_rate: Optional[float] = None     # 特控线上线率
    benke_rate: Optional[float] = None      # 本科上线率
    gaokao_count: Optional[int] = None      # 高考报名人数
    yiken_count: Optional[int] = None       # 一本上线人数
    tekong_count: Optional[int] = None      # 特控线上线人数
    
    # 附加信息
    top_school_count: Optional[int] = None  # 600分+人数
    remarks: str = ""                       # 备注（如"首届高考"）
    
    # 数据质量
    source: str = ""                         # 主来源
    sources: List[str] = field(default_factory=list)  # 所有来源列表
    confidence: float = 0.0                 # 可信度 0.0-1.0
    verified: bool = False                   # 是否人工复核
    verification_notes: str = ""             # 复核备注
    
    # 原始数据
    raw_data: Dict[str, Any] = field(default_factory=dict)  # 原始爬取JSON
    
    # 元数据
    crawl_time: str = ""                     # 首次采集时间
    update_time: str = ""                    # 最后更新时间
    expire_time: str = ""                    # 数据过期时间（学校官网一般保留1年）
    
    def __post_init__(self):
        if not self.crawl_time:
            self.crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not self.update_time:
            self.update_time = self.crawl_time
        if not self.sources and self.source:
            self.sources = [self.source]
    
    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop('id', None)
        return d
    
    @staticmethod
    def from_dict(d: dict) -> 'CollegeRateData':
        """从字典创建，兼容数据库查询结果"""
        d.pop('id', None)
        return CollegeRateData(**d)


@dataclass
class VerificationRecord:
    """
    交叉验证记录
    """
    school_name: str
    year: int
    class_type: str
    sources_checked: List[str]           # 已检查的数据源
    source_data: Dict[str, Dict]          # source -> {yiben_rate, tekong_rate, ...}
    
    # 验证结果
    consensus_yiben: Optional[float] = None   # 共识一本率（多源平均/中位数）
    consensus_tekong: Optional[float] = None
    std_yiben: float = 0.0                    # 一本率标准差
    std_tekong: float = 0.0
    
    # 可信度评估
    confidence: float = 0.0
    verification_status: str = "pending"   # pending/confirmed/contradictory/no_data
    
    # 异常标记
    anomalies: List[str] = field(default_factory=list)  # 异常描述
    need_manual_review: bool = False
    
    verified_at: str = ""
    verified_by: str = "system"
    
    def __post_init__(self):
        if not self.verified_at:
            self.verified_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# 学校名称标准化映射表（处理别名）
SCHOOL_NAME_ALIAS = {
    "长郡": "长郡中学",
    "长郡中学": "长郡中学",
    "雅礼": "雅礼中学",
    "雅礼中学(东塘校区)": "雅礼中学",
    "雅礼东塘": "雅礼中学",
    "附中": "湖南师范大学附属中学",
    "湖南师范大学附属中学(桃子湖校区)": "湖南师范大学附属中学",
    "师大附中": "湖南师范大学附属中学",
    "市一中": "长沙市第一中学",
    "长沙市第一中学(清水塘校区)": "长沙市第一中学",
    "一中": "长沙市第一中学",
    "明德": "明德中学",
    "明德中学": "明德中学",
    "周南": "周南中学",
    "周南中学": "周南中学",
    "南雅": "南雅中学",
    "南雅中学": "南雅中学",
    "麓山": "麓山国际实验学校",
    "麓山国际": "麓山国际实验学校",
    "地质中学": "湖南省地质中学",
    "地质": "湖南省地质中学",
    "长沙外国语": "长沙外国语学校",
    "外国语": "长沙外国语学校",
    "望城一中": "望城区第一中学",
    "望一": "望城区第一中学",
    "铁路一中": "长沙铁路第一中学",
    "长铁": "长沙铁路第一中学",
    "长郡湘府": "长郡湘府中学",
    "湘府": "长郡湘府中学",
    "麓山滨江": "麓山滨江实验学校",
    "麓滨": "麓山滨江实验学校",
    "东雅": "东雅中学",
    "雅礼书院": "雅礼书院中学",
    "田家炳": "长沙市田家炳实验中学",
    "十五中": "长沙市第十五中学",
    "长沙外国语": "长沙外国语学校",
    "长沙铁路": "长沙铁路第一中学",
    "长郡斑马湖": "长郡斑马湖中学",
    "斑马湖": "长郡斑马湖中学",
    "长郡智谷": "长郡智谷中学",
    "智谷": "长郡智谷中学",
    "一中城南": "长沙市第一中学城南中学",
    "一中梅溪湖": "长沙市第一中学梅溪湖中学",
    "周南实验": "周南实验中学",
    "地质": "湖南省地质中学",
}

def normalize_school_name(name: str) -> str:
    """标准化学校名称"""
    name = name.strip()
    return SCHOOL_NAME_ALIAS.get(name, name)
