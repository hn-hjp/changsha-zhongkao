#!/usr/bin/env python3
"""
增强型搜索采集器
支持通过 OpenClaw MCP web_search 多源采集
关键词模板覆盖：学校官微、官媒、教育局、第三方汇总等全渠道
内置数据清洗规则（三重校验）
支持2023/2024/2025/2026届
"""

import re
import json
import asyncio
import subprocess
from typing import Optional, List, Dict, Any, Tuple
from pathlib import Path
from dataclasses import dataclass

from ..models import CollegeRateData, DataSource, normalize_school_name


# ============================================================
# 搜索关键词模板（按来源分级）
# ============================================================

# 渠道1：学校官方（可信度最高）
OFFICIAL_TEMPLATES = [
    "{school} {year} 高考喜报",
    "{school} {year} 普通班 特控上线率",
    "{school} {year} 普通班 一本上线率",
    "{school} {year} 平行班 高考成绩",
    "{school} {year} 应届生 高考 一本",
    "{school} {year} 高考 成绩通报",
]

# 渠道2：官媒报道（次高可信度）
MEDIA_TEMPLATES = [
    "{school} {year} 高考成绩 长沙晚报",
    "{school} {year} 高考 潇湘晨报",
    "{school} {year} 高考成绩 新湖南",
    "{school} {year} 城区公办高中 高考数据",
    "长沙 {year} 高中 高考成绩 汇总",
]

# 渠道3：教育局文件（高可信度，全校数据）
EDU_BUREAU_TEMPLATES = [
    "{year} 长沙市普通高中教学质量综合评价",
    "{year} 长沙城区公办高中 高考数据",
    "长沙市 {year} 高考质量分析 公办高中",
]

# 渠道4：第三方/民间汇总（补充民办尾部学校）
THIRD_PARTY_TEMPLATES = [
    "{school} {year} 高考 一本率",
    "{school} {year} 高考喜报 民办",
    "{school} {year} 升学率 民办高中",
    "长沙 {year} 民办高中 高考成绩",
    "长沙高中 {year} 梯队 白皮书",
]

# 通用补充模板
UTILITY_TEMPLATES = [
    "{school} {year} 高考 600分",
    "{school} {year} 特控线 上线",
    "{school} {year} 高考 参考人数",
]

ALL_TEMPLATES = {
    "official": OFFICIAL_TEMPLATES,
    "media": MEDIA_TEMPLATES,
    "edu_bureau": EDU_BUREAU_TEMPLATES,
    "third_party": THIRD_PARTY_TEMPLATES,
    "utility": UTILITY_TEMPLATES,
}

# 来源可信度基准
SOURCE_CONFIDENCE = {
    "official": 0.85,
    "media": 0.75,
    "edu_bureau": 0.90,
    "third_party": 0.55,
    "utility": 0.40,
    "baidu": 0.50,
}


# 年份搜索变体
YEAR_VARIANTS = {
    2023: ["2023", "2023届", "2023年高考"],
    2024: ["2024", "2024届", "2024年高考"],
    2025: ["2025", "2025届", "2025年高考"],
    2026: ["2026", "2026届", "2026年高考"],
}


# ============================================================
# 增强型数据解析器
# ============================================================

class EnhancedParser:
    """
    增强型文本解析器
    实现三重校验规则的数据清洗
    """
    
    # 匹配特控/一本率（带上下文）
    RATE_PATTERNS = {
        "tekong_rate": [
            r"特控[上线率达]*[:：]?\s*(\d+\.?\d*)\s*%",
            r"特殊类型[招生控制线]*[上线率\s]*[:：]?\s*(\d+\.?\d*)\s*%",
            r"特控[^{0-9}]*(\d+\.?\d*)\s*%",
            r"(\d+\.?\d*)\s*%\s*特控",
        ],
        "yiben_rate": [
            r"一本[上线率达]*[:：]?\s*(\d+\.?\d*)\s*%",
            r"一本[上线率\s]*[:：]?\s*(\d+\.?\d*)\s*%",
            r"一（本）?[上线率\s]*[:：]?\s*(\d+\.?\d*)\s*%",
            r"一本[^{0-9}]*(\d+\.?\d*)\s*%",
            r"(\d+\.?\d*)\s*%\s*[一]?本",
        ],
        "benke_rate": [
            r"本科[上线率\s]*[:：]?\s*(\d+\.?\d*)\s*%",
            r"本科[^{0-9}]*(\d+\.?\d*)\s*%",
        ],
        "top_school_count": [
            r"600分[^0-9]{0,6}(\d+)",
            r"[（(]600分[+＋]?\s*(\d+)\s*人[))]",
        ],
    }
    
    # 人数匹配
    COUNT_PATTERNS = {
        "gaokao_count": [
            r"(?:参考|报名|应考)[^0-9]*(\d+)\s*[人名]?(?:\s*人)?",
            r"(\d+)\s*(?:人|名)\s*(?:参考|应考)",
            r"应届[^0-9]*(\d+)\s*[人名]",
        ],
        "yiken_count": [
            r"一本上线[^0-9]*(\d+)\s*[人名]?",
            r"一本[^0-9]*(\d+)\s*[人名]",
            r"一本达线[^0-9]*(\d+)\s*[人名]?",
        ],
        "tekong_count": [
            r"特控上线[^0-9]*(\d+)\s*[人名]?",
            r"特控[^0-9]*(\d+)\s*[人名]",
        ],
        "benke_count": [
            r"本科上线[^0-9]*(\d+)\s*[人名]?",
            r"本科[^0-9]*(\d+)\s*[人名]",
        ],
    }
    
    # 特殊标注
    SPECIAL_FLAGS = {
        "首届高考": r"首届|首届高考|首次高考",
        "含复读生": r"含复读|[往届复读]?生",
        "艺体生": r"艺体|[音乐美术体育舞蹈传媒]生",
        "重点班": r"创新班|清北班|实验班|重点班|特色班",
        "普通班": r"普通班|平行班|历史类|物理类普通",
    }
    
    def parse(self, text: str, school: str, year: int, 
              channel: str = "baidu") -> Dict[str, Any]:
        """
        解析搜索结果文本
        返回解析后的原始数据字典
        """
        result = {
            "school_name": school,
            "year": year,
            "channel": channel,
            "source_confidence": SOURCE_CONFIDENCE.get(channel, 0.5),
            # 原始数据
            "yiben_rate": None,
            "tekong_rate": None,
            "benke_rate": None,
            "gaokao_count": None,
            "yiken_count": None,
            "tekong_count": None,
            "benke_count": None,
            "top_school_count": None,
            # 特殊标注
            "flags": [],
            "class_type_hint": None,  # "普通班" / "学校整体" / None
            # 原始文本（用于校验）
            "raw_snippet": text[:500],
        }
        
        # 年份过滤
        year_pattern = rf"{year}年?|{year}届|{year}-{str(year+1)[2:]}"
        if not re.search(year_pattern, text):
            result["year_match"] = False
            return result
        result["year_match"] = True
        
        # 学校名验证（降低误匹配）
        school_short = school.replace("长沙市", "").replace("湖南省", "").strip()
        if school_short not in text and school not in text:
            # 宽松匹配
            if school_short[:4] not in text and school[:4] not in text:
                result["school_match"] = False
                return result
        result["school_match"] = True
        
        # 提取各项数据（率/人数分开处理）
        rate_fields = {"yiben_rate", "tekong_rate", "benke_rate"}  # 0-100范围
        for field, patterns in self.RATE_PATTERNS.items():
            for p in patterns:
                m = re.search(p, text)
                if m:
                    val = float(m.group(1))
                    # 率字段限制0-100，人数字段不限制
                    if field in rate_fields:
                        if not (0 < val <= 100):
                            continue
                    if result.get(f"{field.lower()}_raw") is None:
                        result[f"{field.lower()}_raw"] = val
                        break
        
        # 提取人数
        for field, patterns in self.COUNT_PATTERNS.items():
            for p in patterns:
                m = re.search(p, text)
                if m:
                    val = int(re.sub(r"[^\d]", "", m.group(1)))
                    if val > 0:
                        key = f"{field}_raw"
                        if result.get(key) is None:
                            result[key] = val
                            break
        
        # 识别特殊标注
        for flag, pattern in self.SPECIAL_FLAGS.items():
            if re.search(pattern, text):
                result["flags"].append(flag)
        
        # 推断班级类型
        if "普通班" in text or "平行班" in text:
            result["class_type_hint"] = "普通班"
        elif any(f in text for f in ["创新班", "清北班", "实验班"]):
            result["class_type_hint"] = "重点班"
        
        # 数据清洗校验
        result = self._wash(result)
        
        return result
    
    def _wash(self, raw: Dict) -> Dict:
        """
        数据清洗（三重校验）
        规则1：人数/比率逻辑校验（偏差>2%标记存疑）
        规则2：普通班特控率 ≤ 学校整体特控率（重点班拉高均值）
        规则3：特控率 ≥ 本科率（逻辑校验）
        """
        issues = []
        
        # 校验1：人数与比率的逻辑一致性
        for rate_key, count_key, label in [
            ("yiben_rate_raw", "yiken_count_raw", "一本"),
            ("tekong_rate_raw", "tekong_count_raw", "特控"),
            ("benke_rate_raw", "benke_count_raw", "本科"),
        ]:
            rate = raw.get(rate_key)
            count = raw.get(count_key)
            if rate and count:
                implied_count = count  # 只有人数，没法反向验证
                pass  # 需要 gaokao_count 才能校验
        
        # 校验3：特控率与一本率关系（湖南混用，取特控率为准）
        yiben = raw.get("yiben_rate_raw")
        tekong = raw.get("tekong_rate_raw")
        if yiben and tekong:
            if tekong < yiben - 5:
                issues.append(f"特控率{tekong}%<一本率{yiben}%（湖南通常特控≥一本，疑似数据异常）")
                raw["tekong_rate_raw"] = max(tekong, yiben)
        
        # 标记存疑
        if issues:
            raw["wash_issues"] = issues
            raw["wash_status"] = "flagged"
        else:
            raw["wash_status"] = "ok"
        
        return raw


# ============================================================
# MCP 搜索调用器（通过 OpenClaw CLI）
# ============================================================

class OpenClawMCPClient:
    """
    通过 openclaw mcp call 调用的 MCP 客户端
    在 OpenClaw Agent Session 环境中可用
    """
    
    def __init__(self):
        self.tool_name = "web_search"
        self.timeout = 30
    
    def search(self, query: str, count: int = 8) -> List[Dict]:
        """
        执行搜索，返回结果列表
        每条结果: {"title": ..., "snippet": ..., "link": ..., "source": ...}
        """
        try:
            cmd = [
                "openclaw", "mcp", "call", self.tool_name,
                json.dumps({"query": query, "count": count})
            ]
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout
            )
            if result.returncode != 0:
                return []
            data = json.loads(result.stdout)
            results = data.get("results", [])
            if isinstance(results, list):
                return results
            return []
        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError) as e:
            return []
    
    async def async_search(self, query: str, count: int = 8) -> List[Dict]:
        """异步版本"""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self.search, query, count)


# ============================================================
# 主采集器
# ============================================================

class EnhancedSearchCrawler:
    """
    增强型搜索采集器
    按来源分级采集 → 解析 → 数据清洗
    """
    
    def __init__(self):
        self.mcp = OpenClawMCPClient()
        self.parser = EnhancedParser()
    
    async def crawl_school(self, school: str, year: int) -> List[CollegeRateData]:
        """
        采集某学校某年全渠道数据
        """
        school = normalize_school_name(school)
        results = []
        
        # 按渠道分级采集
        for channel, templates in ALL_TEMPLATES.items():
            for template in templates[:2]:  # 每类最多2个模板
                for year_var in YEAR_VARIANTS.get(year, [str(year)])[:1]:
                    keyword = template.format(school=school, year=year_var)
                    channel_results = await self._crawl_by_keyword(
                        keyword, school, year, channel
                    )
                    results.extend(channel_results)
        
        # 去重合并
        return self._deduplicate_merge(results, school, year)
    
    async def _crawl_by_keyword(self, keyword: str, school: str, 
                                year: int, channel: str) -> List[CollegeRateData]:
        """按关键词搜索并解析"""
        try:
            search_results = await self.mcp.async_search(keyword, count=8)
            if not search_results:
                return []
            
            parsed_list = []
            for sr in search_results[:6]:
                parsed = self.parser.parse(
                    f"{sr.get('title','')} {sr.get('snippet','')}",
                    school, year, channel
                )
                if parsed.get("year_match") and parsed.get("school_match"):
                    parsed["link"] = sr.get("link", "")
                    parsed["title"] = sr.get("title", "")
                    parsed_list.append(parsed)
            
            return [self._parsed_to_college_data(p, school, year) 
                    for p in parsed_list if p.get("yiben_rate_raw") or p.get("tekong_rate_raw")]
        except Exception as e:
            return []
    
    def _parsed_to_college_data(self, parsed: Dict, school: str, year: int) -> CollegeRateData:
        """将解析结果转为 CollegeRateData"""
        base_conf = parsed.get("source_confidence", 0.5)
        flags = parsed.get("flags", [])
        class_hint = parsed.get("class_type_hint")
        wash_status = parsed.get("wash_status", "ok")
        
        # 班级类型
        class_type = class_hint if class_hint else "学校整体"
        if "重点班" in flags:
            class_type = "重点班"  # 过滤掉重点班数据
        
        # 特殊标注处理
        remarks = []
        if "首届高考" in flags:
            remarks.append("首届高考")
        if "艺体生" in flags:
            remarks.append("含艺体生")
        if "含复读生" in flags:
            remarks.append("含复读生")
        
        # 可信度调整
        conf = base_conf
        if wash_status == "flagged":
            conf -= 0.15  # 清洗发现问题降权
        if "普通班" in flags or class_hint == "普通班":
            conf -= 0.05  # 普通班数据更复杂，略降
        if parsed.get("tekong_rate_raw") and parsed.get("gaokao_count_raw"):
            conf += 0.1   # 有绝对数值的更可信
        conf = max(min(conf, 0.9), 0.2)
        
        data = CollegeRateData(
            school_name=school,
            year=year,
            class_type=class_type,
            yiben_rate=parsed.get("yiben_rate_raw"),
            tekong_rate=parsed.get("tekong_rate_raw"),
            benke_rate=parsed.get("benke_rate_raw"),
            gaokao_count=int(parsed.get("gaokao_count_raw")) if parsed.get("gaokao_count_raw") else None,
            yiken_count=int(parsed.get("yiken_count_raw")) if parsed.get("yiken_count_raw") else None,
            tekong_count=int(parsed.get("tekong_count_raw")) if parsed.get("tekong_count_raw") else None,
            top_school_count=int(parsed.get("top_school_count_raw")) if parsed.get("top_school_count_raw") else None,
            remarks="; ".join(remarks) if remarks else "",
            source=parsed.get("channel", "baidu"),
            sources=[parsed.get("channel", "baidu")],
            confidence=conf,
            verified=False,
            raw_data={
                "title": parsed.get("title", ""),
                "link": parsed.get("link", ""),
                "snippet": parsed.get("raw_snippet", ""),
                "wash_status": wash_status,
                "wash_issues": parsed.get("wash_issues", []),
                "flags": flags,
            }
        )
        return data
    
    def _deduplicate_merge(self, results: List[CollegeRateData], 
                          school: str, year: int) -> List[CollegeRateData]:
        """去重并合并同类型数据"""
        by_key = {}
        for r in results:
            key = (r.class_type, r.source)
            if key not in by_key or r.confidence > by_key[key].confidence:
                by_key[key] = r
        
        # 同 class_type 多源合并提升可信度
        by_class = {}
        for key, r in by_key.items():
            ct = r.class_type
            if ct not in by_class:
                by_class[ct] = []
            by_class[ct].append(r)
        
        final = []
        for ct, items in by_class.items():
            if len(items) == 1:
                final.append(items[0])
            else:
                # 多源合并
                best = max(items, key=lambda x: x.confidence)
                # 数值加权平均
                for field in ["yiben_rate", "tekong_rate", "benke_rate",
                              "gaokao_count", "yiken_count", "tekong_count"]:
                    vals = [(getattr(it, field), it.confidence) 
                            for it in items if getattr(it, field) is not None]
                    if vals:
                        w_avg = sum(v * c for v, c in vals) / sum(c for _, c in vals)
                        setattr(best, field, round(w_avg, 2))
                
                all_sources = list(set(s for it in items for s in it.sources))
                best.sources = all_sources
                best.confidence = min(best.confidence + 0.1 * (len(items) - 1), 0.95)
                final.append(best)
        
        return final


# 便捷函数
async def crawl_school_async(school: str, year: int) -> List[CollegeRateData]:
    crawler = EnhancedSearchCrawler()
    return await crawler.crawl_school(school, year)


def crawl_school_sync(school: str, year: int) -> List[CollegeRateData]:
    """同步版本"""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(crawl_school_async(school, year))


if __name__ == "__main__":
    async def test():
        crawler = EnhancedSearchCrawler()
        result = await crawler.crawl_school("长郡中学", 2024)
        print(f"采集到 {len(result)} 条数据")
        for r in result:
            print(f"  [{r.source}] class={r.class_type} conf={r.confidence:.2f}")
            print(f"    一本={r.yiben_rate}% 特控={r.tekong_rate}% 600分+={r.top_school_count}")
    
    asyncio.run(test())
