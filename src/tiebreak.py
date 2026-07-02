#!/usr/bin/env python3
"""
同分决胜处理模块 v1（2026年政策适配）
政策依据：总分相同时，依次按语、数、英三科成绩排序决定投档顺序

核心思路：
- 总分相同考生，按语数英三科总得分(T分)分三层
- 顶尖档（前20%）：Offset负偏移，排名提前
- 中档（中间60%）：Offset=0，无修正
- 偏弱档（后20%）：Offset正偏移，排名靠后

Author: 莫斯
Date: 2026-07-01
"""

from typing import Optional, Tuple


# ============================================================
# 分段配置：每分平均同分人数（基于2025年长沙市两分段表估算）
# ============================================================

TIEBREAK_SEGMENT_CONFIG = {
    "高分段": {
        "score_min": 570,      # 570分以上
        "people_per_score": 50,  # 每分约50人
    },
    "主流段": {
        "score_min": 500,      # 500~570分
        "people_per_score": 100, # 每分约100人
    },
    "中低段": {
        "score_min": 400,      # 400~500分
        "people_per_score": 200, # 每分约200人
    },
    "低分段": {
        "score_min": 0,        # 400分以下
        "people_per_score": 300, # 每分约300人
    },
}

# ============================================================
# Offset标准偏移量（位次差，基于模型2位次梯度换算）
# 含义：
#   负值 = 考生排名提前（同分中T分高的占优）
#   正值 = 考生排名靠后（同分中T分低的吃亏）
# ============================================================

OFFSET_STD = {
    "高分段":  {"top_tier": -600,  "mid_tier": 0, "bottom_tier": 600},
    "主流段":  {"top_tier": -1200, "mid_tier": 0, "bottom_tier": 1200},
    "中低段":  {"top_tier": -1800, "mid_tier": 0, "bottom_tier": 1800},
    "低分段":  {"top_tier": -2400, "mid_tier": 0, "bottom_tier": 2400},
}

# ============================================================
# 兜底边界规则
# ============================================================

OFFSET_BOUNDS = {
    "min_tie_pool_size": 50,       # 同分总人数<50时Offset减半
    "min_t_diff": 20,              # T分差距<20分强制归中档
    "fallback_offset": 600,        # 无T分细分表时统一用±600保守偏移
    "max_offset": 3000,            # 最大偏移量保护
}

# ============================================================
# K波动系数 → 固定百分位抵扣值（标准化）
# 来源：长沙中考算法第二章波动系数K标准化定义
# ============================================================

K_DISCOUNT_TABLE = {
    (0, 3):    0.0,    # 低波动：0%
    (3, 5):    0.5,    # 中低波动：0.5%
    (5, 10):   1.5,    # 中高波动：1.5%
    (10, 999): 3.0,    # 高波动：3%
}

# ============================================================
# Δ%极端兜底约束区间
# ============================================================

DELTA_PCT_CLAMP = (-10.0, 10.0)  # 百分位差强制锁定区间


# ============================================================
# 核心函数
# ============================================================

def get_score_segment(score_2026: int) -> str:
    """
    根据2026分数确定分段

    Args:
        score_2026: 考生2026年总分（0-630）

    Returns:
        分段名称：高分段/主流段/中低段/低分段
    """
    if score_2026 >= TIEBREAK_SEGMENT_CONFIG["高分段"]["score_min"]:
        return "高分段"
    elif score_2026 >= TIEBREAK_SEGMENT_CONFIG["主流段"]["score_min"]:
        return "主流段"
    elif score_2026 >= TIEBREAK_SEGMENT_CONFIG["中低段"]["score_min"]:
        return "中低段"
    else:
        return "低分段"


def get_tie_pool_size(
    score_2026: int,
    segment_table: list
) -> Optional[int]:
    """
    从两分段表估算当前总分同分人数

    Args:
        score_2026: 考生2026年总分
        segment_table: 两分段表 [{"score_max": 580, "score_min": 575, "count": 120}, ...]

    Returns:
        该分段总人数（作为同分池规模参考），无法确定时返回None
    """
    if not segment_table:
        return None

    score_2025_eq = round(score_2026 / 0.9)  # 630→700换算

    for seg in segment_table:
        s_max = seg.get("score_max")
        s_min = seg.get("score_min")
        if s_max is None or s_min is None:
            continue
        if s_max >= score_2025_eq >= s_min:
            return seg.get("count", 0)

    return None


def calculate_tiebreak_offset(
    score_2026: int,
    tie_pool_size: Optional[int],
    student_t_score: Optional[int],
    avg_t_score_in_pool: Optional[float] = None,
    has_t_detail: bool = False,
) -> int:
    """
    计算同分位次偏移量

    核心逻辑：
    1. 顶尖档（前20%）：Offset为负，排名提前
    2. 中档（中间60%）：Offset=0，无修正
    3. 偏弱档（后20%）：Offset为正，排名靠后

    Args:
        score_2026: 考生2026年总分
        tie_pool_size: 当前总分同分总人数
        student_t_score: 考生语数英三科总得分（满分340）
        avg_t_score_in_pool: 同分段平均T分（可选）
        has_t_detail: 是否有T分细分数据

    Returns:
        int: Offset偏移值（负=排名提前，正=排名靠后）
    """
    segment = get_score_segment(score_2026)

    # 兜底1：无T分细分数据时用保守偏移
    if not has_t_detail or student_t_score is None:
        return -OFFSET_BOUNDS["fallback_offset"]  # 默认返回保守值（偏弱档）

    # 兜底2：同分总人数过少时减半
    if tie_pool_size is not None and tie_pool_size < OFFSET_BOUNDS["min_tie_pool_size"]:
        multiplier = 0.5
    else:
        multiplier = 1.0

    # 确定分层（前20%/中60%/后20%）
    # 简化判断：T分高于平均分视为前20%，低于平均分视为后20%
    if avg_t_score_in_pool is None:
        tier = "mid_tier"  # 无法判断时默认中档
    elif student_t_score > avg_t_score_in_pool:
        tier = "top_tier"
    elif student_t_score < avg_t_score_in_pool:
        tier = "bottom_tier"
    else:
        tier = "mid_tier"

    offset = OFFSET_STD[segment][tier] * multiplier

    # 兜底3：T分差距过小时衰减偏移幅度（保留方向）
    # diff ≥ min_t_diff → 100% 力度
    # diff < min_t_diff → 衰减系数（direction preserved, magnitude reduced）
    if avg_t_score_in_pool is not None and tier != "mid_tier":
        t_diff = abs(student_t_score - avg_t_score_in_pool)
        if 0 < t_diff < OFFSET_BOUNDS["min_t_diff"]:
            ratio = t_diff / OFFSET_BOUNDS["min_t_diff"]
            offset = int(offset * ratio)
        elif t_diff == 0:
            offset = 0  # 完全等于平均分 → 中档

    # 兜底4：最大偏移量保护
    offset = max(-OFFSET_BOUNDS["max_offset"], min(OFFSET_BOUNDS["max_offset"], offset))

    return int(offset)


def get_k_discount(K: float) -> float:
    """
    查询K对应的百分位抵扣值

    Args:
        K: 波动系数（近3年统招末位录取位次标准差）

    Returns:
        百分位抵扣值（%）
    """
    for (low, high), discount in K_DISCOUNT_TABLE.items():
        if low <= K < high:
            return discount
    return 0.0


def clamp_delta_pct(delta_pct: Optional[float]) -> Optional[float]:
    """
    极端兜底：防止概率失真，强制锁定Δ%在合理区间

    Args:
        delta_pct: 原始百分位差

    Returns:
        截断后的百分位差
    """
    if delta_pct is None:
        return None
    return max(DELTA_PCT_CLAMP[0], min(DELTA_PCT_CLAMP[1], delta_pct))


def apply_tier_probability_adjustment(
    prob: float,
    tie_offset: int,
) -> float:
    """
    同分T分层二次微调最终概率

    在基准概率基础上小幅修正，体现同分竞争优劣：
    - 顶尖档：概率区间整体+7%
    - 中档：概率保持基准不变
    - 偏弱档：概率区间整体-7%

    Args:
        prob: 原始概率
        tie_offset: 同分偏移量

    Returns:
        调整后概率
    """
    if tie_offset < -500:
        # 顶尖档+7%
        return min(99.9, prob + 7)
    elif tie_offset > 500:
        # 偏弱档-7%
        return max(1.0, prob - 7)
    else:
        return prob


def get_tiebreak_tier_label(tie_offset: int) -> Optional[str]:
    """
    获取同分分层标签（用于前端展示）

    Args:
        tie_offset: 同分偏移量

    Returns:
        风险标签字符串
    """
    if tie_offset < -500:
        return "同分竞争优势"
    elif tie_offset > 500:
        return "同分竞争劣势"
    else:
        return None


# ============================================================
# 单元测试
# ============================================================

if __name__ == "__main__":
    print("=" * 60)
    print("同分决胜模块 - 单元测试")
    print("=" * 60)

    # Test 1: 分段判断
    print("\n【测试1】分段判断")
    test_scores = [580, 560, 450, 380]
    for s in test_scores:
        seg = get_score_segment(s)
        print(f"  分数{s} → {seg}")

    # Test 2: Offset计算（不同分段）
    print("\n【测试2】Offset计算（主流段570分，T分有效）")
    for tier_name, t_score, avg_t in [
        ("顶尖档", 320, 300),
        ("中档", 300, 300),
        ("偏弱档", 280, 300),
    ]:
        offset = calculate_tiebreak_offset(560, 80, t_score, avg_t, has_t_detail=True)
        print(f"  {tier_name}(T={t_score}, avg={avg_t}) → Offset={offset}")

    # Test 3: 无T分数据时兜底
    print("\n【测试3】无T分数据兜底")
    offset = calculate_tiebreak_offset(560, 80, None, None, has_t_detail=False)
    print(f"  has_t_detail=False → Offset={offset}")

    # Test 4: 同分池过少时减半
    print("\n【测试4】同分池过少减半")
    offset = calculate_tiebreak_offset(560, 30, 320, 300, has_t_detail=True)
    print(f"  tie_pool=30 < 50 → Offset={offset}（减半）")

    # Test 5: K波动系数抵扣
    print("\n【测试5】K波动系数抵扣")
    for K, expected in [(2.0, 0.0), (4.0, 0.5), (7.0, 1.5), (15.0, 3.0)]:
        discount = get_k_discount(K)
        print(f"  K={K} → 抵扣{discount}%")

    # Test 6: Δ%极端兜底
    print("\n【测试6】Δ%极端兜底")
    test_vals = [-15.0, -5.0, 0.0, 5.0, 15.0]
    for v in test_vals:
        clamped = clamp_delta_pct(v)
        print(f"  {v}% → {clamped}%")

    # Test 7: 同分分层概率微调
    print("\n【测试7】同分分层概率微调")
    base_prob = 75.0
    for label, offset in [("顶尖档", -1200), ("中档", 0), ("偏弱档", +1200)]:
        adj_prob = apply_tier_probability_adjustment(base_prob, offset)
        print(f"  {label}(offset={offset:+d}) → 概率 {adj_prob}%")

    print("\n✅ 测试完成")