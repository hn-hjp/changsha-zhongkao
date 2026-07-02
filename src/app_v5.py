#!/usr/bin/env python3

"""

长沙中考划线生志愿填报系统 - Flask Web应用 v6

核心算法：位次冲稳保完整算法 v2（2026年政策适配）



关键变化（2026）：

- 总分700→630，1分对应同分人数更多

- 第一批次：6个平行志愿（原来是4个）

- 第二批次：12个平行志愿（原来是16个）

- 同分决胜看语数英三科（2026新规）

- Δ算法：Δ=R-S，Δ>0冲刺，Δ<0稳妥/保底

- 动态修正：波动系数K修正阈值

- 划线计划：仅总计划40%用于统招划线（60%为指标生）

"""



import json

import os

import sqlite3

from datetime import datetime

import math

from pathlib import Path

from flask import Flask, request, jsonify, render_template



app = Flask(__name__, template_folder="../templates", static_folder="../static")

app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0  # 禁用模板缓存

# ============================================================
# IP访问追踪（集成 ip_tracker）
# ============================================================

from ip_tracker import init_ip_tracker, log_ip_access, get_real_ip, get_access_stats, get_ip_detail

init_ip_tracker()  # 确保表已创建


# ============================================================
# 基础设施：连接池 + 请求缓存 + IP限流
# ============================================================
import time
import hashlib
import threading
from functools import lru_cache

# --- 连接池：从 ip_tracker 导入（统一复用） ---
from ip_tracker import _get_db_conn

# --- 推荐结果缓存（按 参数hash 缓存5分钟） ---
_rec_cache = {}
_cache_lock = threading.Lock()
_CACHE_TTL = 300  # 5分钟
_CACHE_MAX_SIZE = 200

def _make_cache_key(user_rank, score, grade, bio, geo, t_score):
    raw = f"{user_rank}|{score}|{grade}|{bio}|{geo}|{t_score}"
    return hashlib.md5(raw.encode()).hexdigest()

def _get_cached(key):
    with _cache_lock:
        entry = _rec_cache.get(key)
        if entry and time.time() - entry["ts"] < _CACHE_TTL:
            return entry["result"]
        return None

def _set_cached(key, result):
    with _cache_lock:
        _rec_cache[key] = {"result": result, "ts": time.time()}
        if len(_rec_cache) > _CACHE_MAX_SIZE:
            oldest = min(_rec_cache, key=lambda k: _rec_cache[k]["ts"])
            del _rec_cache[oldest]

# --- IP限流（滑动窗口：每IP 60秒最多20次推荐请求） ---
_rate_limit_map = {}
_rate_lock = threading.Lock()
_RATE_WINDOW = 60
_RATE_MAX = 20

def _check_rate_limit(ip):
    now = time.time()
    with _rate_lock:
        if ip not in _rate_limit_map:
            _rate_limit_map[ip] = []
        timestamps = [t for t in _rate_limit_map[ip] if now - t < _RATE_WINDOW]
        _rate_limit_map[ip] = timestamps
        if len(timestamps) >= _RATE_MAX:
            return False
        timestamps.append(now)
        return True



@app.before_request
def record_visitor_ip():
    """每个请求前记录访客IP（静态资源除外）"""
    if request.path.startswith('/static/') or request.path == '/favicon.ico':
        return
    ip = get_real_ip()
    log_ip_access(
        ip_address=ip,
        endpoint=request.path,
        method=request.method,
        user_agent=request.headers.get('User-Agent', '')[:200],
        referer=request.headers.get('Referer', '')[:200],
    )


@app.route("/api/access_stats", methods=["GET"])
def api_access_stats():
    """获取使用统计（累计使用人数、独立IP数、每日趋势）"""
    stats = get_access_stats(days=30)
    return jsonify({
        "code": 0,
        "data": {
            "total_unique_ips": stats["total_unique_ips"],
            "month_unique_ips": stats["month_unique_ips"],
            "month_total": stats["month_total"],
            "daily_stats": stats["daily_stats"],
            "top_ips": stats["top_ips"][:10],
            "start_date": stats["start_date"],
            "today": stats["today"],
        }
    })


@app.route("/api/access_stats/detail/<ip_address>", methods=["GET"])
def api_access_stats_detail(ip_address):
    """查看指定IP的访问明细"""
    rows = get_ip_detail(ip_address, limit=50)
    return jsonify({"code": 0, "data": rows})





DATA_FILE = Path(__file__).parent.parent / "data" / "schools_2026_v1.json"

with open(DATA_FILE, encoding="utf-8") as f:

    DATA = json.load(f)



BATCH1 = DATA["batch1"]

BATCH2 = DATA["batch2"]

SCHOOLS_INDEX = DATA.get("schools_index", {})  # name -> school for fast lookup



# ============================================================

# 2026年政策参数

# ============================================================

TOTAL_SCORE_2026 = 630

TOTAL_SCORE_2025 = 700

RATIO = TOTAL_SCORE_2026 / TOTAL_SCORE_2025  # 0.9



# 2026控制线（预估，待官方公布后修正）

BATCH_CONTROL = {

    "第一批次": {"2025": 636, "2026_equiv": int(636 * RATIO)},   # 572

    "第二批次": {"2025": 420, "2026_equiv": int(420 * RATIO)},   # 378

}



# 考生总量（用于百分位换算）

# 2025届：54,386人（来自两分段表）

# 2024届：约43,000人（估算）

TOTAL_POP_2025 = 54318   # 实测：cum_count/pct 验证值（与官方54,386误差-0.1%）

TOTAL_POP_2024 = 43000

_TOTAL_POP_REF = (TOTAL_POP_2024 + TOTAL_POP_2025) // 2  # ≈48693



# 每批次平行志愿数量（2026年新规）

BATCH_VOL = {"第一批次": 6, "第二批次": 12}



# 志愿配比规则

ALLOCATION = {

    "第一批次": {"冲": 2, "稳": 3, "保": 1},   # 标准配比

    "第二批次": {"冲": 3, "稳": 5, "保": 4},

}



# 批次整体扩招系数（2026 vs 2025，用于动态调整志愿配额）

# 计算公式：S_batch = Q_batch_2026 / Q_batch_2025

# 来源：school_rank_year.groupby(year,batch).sum(recruit_quota)

BATCH_EXPANSION = {

    "第一批次": 12755 / 11555,   # ≈ 1.104（扩招10.4%）

    "第二批次": 37945 / 37945,  # = 1.000（不变）

}



# 梯队固定加分

TIER_WEIGHT = {

    "四大": 300,

    "五小": 200,

    "中坚公办": 100,

    "民办": 0,

}



# 综合素质等第顺序（5A最优，5B最差）

GRADE_ORDER = ["5A", "4A1B", "3A2B", "2A3B", "1A4B", "5B", "-"]



# 2026新增：生物、地理等第顺序（A最优，D最差）

BIO_GEO_ORDER = ["A", "B", "C", "D"]





def biology_geography_satisfies(req_bio, req_geo, user_bio, user_geo):

    """

    判断考生生物、地理等第是否达到学校要求（2026年新增入围条件）。

    

    政策背景：2026年起，生物学、地理由计分科目调整为考查科目，

    同时新增两科等第作为高中招生入围硬性条件。

    

    规则（2026政策，待官方细则补充）：

    - 学校可要求生物/地理不低于某等第（如B等及以上）

    - 目前系统内学校数据尚未全面补充生物地理要求，

      因此默认req=None/"-"为无要求，不满足时才拦截。

    - D等直接判定不满足（普通高中一般要求C等及以上）。

    

    Args:

        req_bio: 学校对生物的最低要求（None/"-"/"B"/"C"）

        req_geo: 学校对地理的最低要求（None/"-"/"B"/"C"）

        user_bio: 考生生物等第（"A"/"B"/"C"/"D"）

        user_geo: 考生地理等第（"A"/"B"/"C"/"D"）

    Returns:

        (满足: bool, 原因: str)

    """

    # 无明确要求则通过

    if req_bio in (None, "-", ""):

        req_bio_ok = True

    else:

        try:

            req_idx = BIO_GEO_ORDER.index(str(req_bio).upper())

            user_idx = BIO_GEO_ORDER.index(str(user_bio).upper())

            req_bio_ok = user_idx <= req_idx  # 用户等级优于等于要求才算满足

        except ValueError:

            req_bio_ok = True  # 格式异常则放行



    if req_geo in (None, "-", ""):

        req_geo_ok = True

    else:

        try:

            req_idx = BIO_GEO_ORDER.index(str(req_geo).upper())

            user_idx = BIO_GEO_ORDER.index(str(user_geo).upper())

            req_geo_ok = user_idx <= req_idx

        except ValueError:

            req_geo_ok = True



    if not req_bio_ok:

        return False, f"生物要求{req_bio}等，您为{user_bio}等"

    if not req_geo_ok:

        return False, f"地理要求{req_geo}等，您为{user_geo}等"

    return True, ""





# ============================================================

# 工具函数

# ============================================================



def grade_satisfies(required, user):

    """

    判断用户综合素质是否达到学校要求。

    规则（2024政策）：

    - 4A1B及以上：四大名校+明德/周南/市实验/麓山/南雅（最多1个B）

    - 3A2B及以上：其他省示范性高中（最多2个B）

    - 5B及以上：其他公办普高（不能有C）

    - 含D：任何普通高中不予录取

    """

    if required in ("-", None, ""):

        return True

    r = str(required).upper()

    u = str(user).upper()

    # 含D直接不满足

    if "D" in u:

        return False

    # "5B"要求意味着不能有C（5B即最差的合法等级）

    if r == "5B" and "C" in u:

        return False

    try:

        ri = GRADE_ORDER.index(required)

        ui = GRADE_ORDER.index(user)

        return ui <= ri

    except ValueError:

        return True





def has_d_grade(grade):

    """

    判断综合素质是否有D等。

    D等考生：普通高中不予录取（中职可录取）。

    格式：如"4A1B"、"3A2B"、"5A"、"5B"、"1A3B1C"等。

    """

    g = str(grade).upper()

    return "D" in g  # 含D则为D等





def score_to_2025_eq(score_2026, ratio=RATIO):
    """
    2026分数→2025等价值。

    2026总分630，2025总分700，换算比例 RATIO = 0.9（630/700）。
    等价值 = round(score_2026 / RATIO)，结果超2025分段表范围时由
    estimate_rank_from_segment 的查表逻辑处理（超出部分用外推估算）。

    2026年教育局改发1分段表后，此换算逻辑不变，
    换算结果更精确地对应2025分段表的标准分。
    """
    return round(score_2026 / ratio)


def _detect_segment_format(segment_table):
    """
    自动检测分段表格式。

    返回: "v1_2分段" | "v2_1分段" | "unknown"

    v1 (2分段旧版): 每条记录有 score_max + score_min（段内跨多分数）
    v2 (1分段新版): 每条记录只有 score（精确到单一分数）
    """
    if not segment_table:
        return "unknown"
    first = segment_table[0]
    # 2分段表判断：同时有 score_max 和 score_min
    if "score_max" in first and "score_min" in first:
        return "v1_2分段"
    # 1分段表判断：只有 score 字段
    if "score" in first:
        return "v2_1分段"
    return "unknown"


def _estimate_rank_v1(score, segs, use_exclude_pre_enroll):
    """
    2分段表查表（兼容旧版）。
    分数落在 [score_min, score_max] 区间内，返回该段 cum_count。
    """
    score_2025_eq = score_to_2025_eq(score)

    for seg in segs:
        s_max = seg.get("score_max")
        s_min = seg.get("score_min")
        cum = seg.get("cum_count")
        if cum is None:
            cum = seg.get("cum_count_exclude") if use_exclude_pre_enroll else seg.get("cum_count_include")
        if cum is None:
            continue
        if s_max is None or s_min is None:
            continue

        if s_max >= score_2025_eq >= s_min:
            return cum
        if score_2025_eq >= s_max:
            return cum

    # 低于最低分段，外推
    if segs and score_2025_eq < segs[-1].get("score_min", 0):
        last = segs[-1]
        last_cum = last.get("cum_count") or last.get("cum_count_exclude", 0)
        last_s = last.get("score_min", 0)
        if last_s > score_2025_eq:
            return int(last_cum + (last_s - score_2025_eq) * 30)

    return None


def _estimate_rank_v2(score, segs, use_exclude_pre_enroll):
    """
    1分段表查表（2026年新版）。
    每条记录对应一个精确分数，精确匹配后返回该分数的累计人数。

    2026年1分段表特点：
    - 每个分数精确到人（如 score=660,cum_count=150 表示660分全市第150名）
    - 优先精确匹配2026原始分数（不经换算）
    - 若无匹配则尝试2025等价值换算（兼容跨年份数据）

    查表策略（优先级递减）：
    1. 直接精确匹配2026分数（主流场景，最准）
    2. 2025等价值换算后匹配（跨年份数据兼容兜底）
    3. 2026分数相邻分段线性插值（分数密集区精确）
    4. 外推（仅超高分/超低分）
    """
    # 构建分数→累计人数的映射（存2026原始分）
    score_to_cum = {}
    for seg in segs:
        sc = seg.get("score")
        cum = seg.get("cum_count")
        if cum is None:
            cum = seg.get("cum_count_exclude") if use_exclude_pre_enroll else seg.get("cum_count_include")
        if sc is not None and cum is not None:
            score_to_cum[sc] = cum

    if not score_to_cum:
        return None

    # 方式A：直接精确匹配2026分数（主流）
    if score in score_to_cum:
        return score_to_cum[score]

    sorted_scores = sorted(score_to_cum.keys(), reverse=True)  # 高分→低分

    # 方式B：2025等价值换算后匹配（跨年份兜底）
    score_2025_eq = score_to_2025_eq(score)
    if score_2025_eq in score_to_cum:
        return score_to_cum[score_2025_eq]

    # 方式C：相邻分段线性插值（分数在两个分段之间时）
    # 找score最近的高分和低分（相邻分数档位，而非第一个更高/第一个更低）
    # 策略：扫描所有分，找出 |diff| 最小的那个作为 higher 和 lower
    higher = None   # 最近的高分（>score，最接近score的那个）
    lower = None    # 最近的低分（<score，最接近score的那个）
    for sc in sorted_scores:
        if sc > score:
            if higher is None or sc - score < higher - score:
                higher = sc
        elif sc < score:
            if lower is None or score - sc < score - lower:
                lower = sc

    if higher is not None and lower is not None:
        # score在higher和lower之间，线性插值
        higher_cum = score_to_cum[higher]
        lower_cum = score_to_cum[lower]
        gap = higher - lower
        if gap > 0:
            # 线性插值：分数每降1分，人数增加 (higher_cum - lower_cum) / gap
            ratio = (higher - score) / gap
            interpolated = int(higher_cum - ratio * (higher_cum - lower_cum))
            return interpolated

    # 方式D：高于最高分段（头部外推，人数极少）
    if sorted_scores and score > sorted_scores[0]:
        return score_to_cum[sorted_scores[0]]

    # 方式E：低于最低分段（尾部外推）
    if sorted_scores and score < sorted_scores[-1]:
        last_s = sorted_scores[-1]
        last_cum = score_to_cum[last_s]
        if len(sorted_scores) >= 2:
            second_last_s = sorted_scores[-2]
            second_last_cum = score_to_cum[second_last_s]
            # 用相邻分段梯度（每降1分增加多少人）
            grad = max(second_last_cum - last_cum, 1)
        else:
            grad = 10
        extrapolated = int(last_cum + (last_s - score) * grad)
        return max(extrapolated, last_cum)

    return None


def estimate_rank_from_segment(score, segment_table, use_exclude_pre_enroll=True):
    """
    从分段表估算考生划线生位次（支持1分段/2分段双格式自动适配）。

    2026年教育局改发1分段表（精确到每个分数），本函数自动识别格式：
    - 2分段（旧版）：区间匹配，返回段顶累计人数
    - 1分段（新版）：精确匹配，返回该分数累计人数

    segment_table v1 (2分段):
        [{"score_max":670,"score_min":660,"cum_count":150},...]
    segment_table v2 (1分段) [2026年新格式]:
        [{"score":660,"cum_count":150},...]

    use_exclude_pre_enroll: True=用不含预录版（推荐），False=用含预录版
    """
    if not segment_table:
        return None

    fmt = _detect_segment_format(segment_table)

    if fmt == "v1_2分段":
        segs = sorted(segment_table, key=lambda x: x.get("score_max", 0), reverse=True)
        return _estimate_rank_v1(score, segs, use_exclude_pre_enroll)

    elif fmt == "v2_1分段":
        segs = sorted(segment_table, key=lambda x: x.get("score", 0), reverse=True)
        return _estimate_rank_v2(score, segs, use_exclude_pre_enroll)

    else:
        # 格式未知，尝试两种方式
        segs_v1 = sorted(segment_table, key=lambda x: x.get("score_max", 0), reverse=True)
        result = _estimate_rank_v1(score, segs_v1, use_exclude_pre_enroll)
        if result is None:
            segs_v2 = sorted(segment_table, key=lambda x: x.get("score", 0), reverse=True)
            result = _estimate_rank_v2(score, segs_v2, use_exclude_pre_enroll)
        return result




# =============================================================================
# 2026中考同分新规则：语数英修正因子 T
#
# 政策背景：2026年起同分排序规则变为——总分相同则比语数英三科总分，
# 语数英高的考生在同分段内排名更靠前，优先录取。
#
# T因子作用：修正考生在同分段内的等效位次，消除"同分但录取顺位不同"的偏差
# =============================================================================

# T因子偏移常量（覆盖同分段内全部人群的位次差异）
T_OFFSET_TOP = -50     # 同分段前20%（语数英顶尖）：等效位次前移50名
T_OFFSET_MID = 0        # 同分段中间60%：无修正
T_OFFSET_BOT = 50       # 同分段后20%（语数英偏弱）：等效位次后移50名

# 小分段阈值（人数<30时偏移减半，避免过度修正）
T_SPLIT_MIN = 30
T_OFFSET_TOP_SMALL = -25
T_OFFSET_BOT_SMALL = 25


def _parse_t_score(user_t_score_str):
    """
    解析用户输入的语数英三科总分字符串。
    
    支持格式：
    - 整数："360"、"327"
    - 带说明："327分"、"语文108数学119英语100"
    
    返回：(总分int, 是否有效)
    """
    if not user_t_score_str:
        return None, False
    s = str(user_t_score_str).strip()
    # 提取数字
    import re
    nums = re.findall(r'\d+', s)
    if not nums:
        return None, False
    # 取第一个数字（通常是总分）
    total = int(nums[0])
    # 合理范围校验（语数英满分360）
    if 0 <= total <= 340:
        return total, True
    return None, False


def _compute_t_offset(user_t_score, same_segment_count=None):
    """
    根据语数英总分计算位次偏移值 Offset(T)
    
    参数:
        user_t_score: 语数英三科总分（0-360）
        same_segment_count: 同分段人数（用于判断是否启用小分段修正）
    
    返回: int 偏移值（负=位次前移，正=位次后移）
    """
    if user_t_score is None:
        return 0  # 无数据时不做修正
    
    # 语数英满分340（语文120+数学120+英语100），按20%/60%/20%三分位划分
    # 前20%: ≥272分（顶尖，offset=-50）
    # 中间60%: 204-271分（中性，offset=0）
    # 后20%: <204分（偏弱，offset=+50）
    if user_t_score >= 272:  # 前20%（≥272/340）
        offset = T_OFFSET_TOP
    elif user_t_score >= 204:  # 中间60%（204-271）
        offset = T_OFFSET_MID
    else:  # 后20%
        offset = T_OFFSET_BOT
    
    # 小分段修正（人数<30时减半）
    if same_segment_count is not None and same_segment_count < T_SPLIT_MIN:
        offset = int(offset / 2)
    
    return offset


def _estimate_same_segment_count(score, segment_table):
    """
    估算同分段人数（获取与考生同分的总人数）
    
    通过分段表推断：某分数段的累计人数差 = 该分数段的总人数
    1分段表：直接查该分数的cum_count（该分数以上人数）
    2分段表：用段内人数估算
    
    返回: int 估算同分人数，或 None（无法估算）
    """
    if not segment_table:
        return None
    
    fmt = _detect_segment_format(segment_table)
    
    if fmt == "v2_1分段":
        # 1分段表：精确到每一分
        # 找该分数的累计人数，以及下一个分数的累计人数，差值即为该分数人数
        segs = sorted(segment_table, key=lambda x: x.get("score", 0), reverse=True)
        score_to_cum = {s.get("score"): s.get("cum_count") for s in segs}
        
        if score not in score_to_cum:
            return None
        
        cum_this = score_to_cum.get(score, 0)
        
        # 找下一个分数（下一个低分）
        sorted_scores = sorted(score_to_cum.keys(), reverse=True)
        next_score = None
        for i, sc in enumerate(sorted_scores):
            if sc == score and i + 1 < len(sorted_scores):
                next_score = sorted_scores[i + 1]
                break
        
        if next_score is not None:
            cum_next = score_to_cum.get(next_score, 0)
            return cum_this - cum_next
        
        # 最高分段，无下一分数，用总人数估算
        return cum_this
    
    elif fmt == "v1_2分段":
        # 2分段表：区间估算
        segs = sorted(segment_table, key=lambda x: x.get("score_max", 0), reverse=True)
        for seg in segs:
            s_max = seg.get("score_max")
            s_min = seg.get("score_min")
            if s_max is not None and s_min is not None:
                if s_max >= score >= s_min:
                    # 估算段内人数（段顶累计 - 段底累计）
                    cum_max = seg.get("cum_count", 0)
                    # 段内人数 ≈ cum_count差值（简化估算）
                    return max(1, cum_max // max(s_max - s_min, 1))
        return None
    
    return None


def apply_t_adjustment(user_rank, user_t_score, segment_table=None):
    """
    应用T因子修正，返回等效位次 S_adj
    
    参数:
        user_rank: 原始总分位次 S_raw
        user_t_score: 语数英三科总分（None=无数据，跳过修正）
        segment_table: 分段表（用于估算同分段人数，决定是否小分段修正）
    
    返回: (S_adj, T_offset, same_seg_count, t_tier)
        S_adj: 修正后等效位次
        T_offset: 本次使用的偏移值
        same_seg_count: 估算的同分段人数
        t_tier: "顶尖" | "中等" | "偏弱" | "未知"
    """
    if user_rank is None:
        return None, 0, None, "未知"
    
    if user_t_score is None:
        return user_rank, 0, None, "未知"
    
    same_seg_count = _estimate_same_segment_count(
        int(user_rank * 0.9) if user_rank else 0,  # 用2026分数估算（反向代理）
        segment_table
    )
    
    offset = _compute_t_offset(user_t_score, same_seg_count)
    S_adj = user_rank + offset  # offset为负时S_adj变小（排名更优）
    
    if offset == T_OFFSET_TOP or offset == T_OFFSET_TOP_SMALL:
        tier = "顶尖"
    elif offset == T_OFFSET_BOT or offset == T_OFFSET_BOT_SMALL:
        tier = "偏弱"
    elif offset == 0:
        tier = "中等"
    else:
        tier = "未知"
    
    return S_adj, offset, same_seg_count, tier


def apply_t_probability_adjustment(base_prob, t_offset, category):
    """
    T因子概率微调（在K修正后的概率基础上叠加）
    
    语数英顶尖：概率上限+8%（更安全）
    语数英偏弱：概率下限-8%（更保守）
    语数英中等：概率不变
    
    参数:
        base_prob: K修正后的基准概率
        t_offset: T因子偏移值
        category: 冲/稳/保（仅对冲/稳生效，保底不调）
    
    返回: 调整后概率
    """
    if category == "保":
        return base_prob  # 保底不调整
    
    if t_offset == 0:
        return base_prob  # 无修正
    
    # 概率调整量（8%）
    ADJ = 8.0
    
    if t_offset < 0:  # 语数英顶尖，概率上调
        adjusted = min(99.9, base_prob + ADJ)
    else:  # 语数英偏弱，概率下调
        adjusted = max(5.0, base_prob - ADJ)
    
    return round(adjusted, 1)


# =============================================================================
# 2026前置「入围资格校验」：增强版（综评/生地双拦截）
# =============================================================================

def check_entrance_qualification(user_grade, user_bio_grade, user_geo_grade, school):
    """
    入围资格校验（2026新规则完整版）。
    
    双准入条件：
    1. 综合素质评价达到学校要求
    2. 生物、地理无D等（2026新增硬性门槛）
    
    返回: (is_qualified: bool, reason: str)
    """
    # 条件1：综合素质等第
    req_grade = school.get("综合素质等第", "-")
    if not grade_satisfies(req_grade, user_grade):
        return False, f"综合素质要求{req_grade}，您为{user_grade}，不满足入围条件"
    
    # 条件2：生物/地理无D等（2026新增硬性要求）
    bio_d = str(user_bio_grade).upper() == "D" if user_bio_grade else False
    geo_d = str(user_geo_grade).upper() == "D" if user_geo_grade else False
    
    if bio_d or geo_d:
        d_desc = ""
        if bio_d: d_desc += "生物D等"
        if bio_d and geo_d: d_desc += "、"
        if geo_d: d_desc += "地理D等"
        return False, f"{d_desc}，不满足{school.get('学校名称','该校')}入围要求"
    
    return True, ""


def estimate_rank_from_ref(score_2025_eq, rank_ref):

    """基于参考排名表插值估算位次（备用方案）"""

    if not rank_ref:

        return None

    ref = sorted(rank_ref, key=lambda x: x[0], reverse=True)

    

    if score_2025_eq >= ref[0][0]:

        return ref[0][1]

    if score_2025_eq <= ref[-1][0]:

        last_s, last_r = ref[-1]

        return int(last_r + (last_s - score_2025_eq) * 30)

    

    for i in range(len(ref) - 1):

        s1, r1 = ref[i]

        s2, r2 = ref[i + 1]

        if s2 <= score_2025_eq < s1:

            t = (s1 - score_2025_eq) / (s1 - s2)

            return int(r1 + t * (r2 - r1))

    return None





# ============================================================

# 核心推荐算法

# ============================================================



def compute_volatility(school):

    """计算学校位次波动系数K"""

    avg = school.get("avg_rank", 0)

    std = school.get("rank_std", 0)

    if not avg or avg == 0:

        return 0

    return (std / avg) * 100





def _school_avg_rank(school):
    """
    获取学校参照系S（用于compute_delta比较）。
    策略：直接使用2025年实际录取门槛作为参照。
    school 优先字段（DB）：min_rank_2025（第1优先）
    school 备选字段（JSON）：录取位次 (=2025实际门槛)
    school 备选字段（DB/JSON）：avg_rank（第3优先）
    """
    # 优先：2025实际录取门槛（注意：avg_rank=0是有效值，需用is not None）
    s = school.get("min_rank_2025")
    if s is not None:
        return float(s)
    s = school.get("录取位次")
    if s is not None:
        return float(s)
    # 次选：3年均值
    s = school.get("avg")
    if s is not None:
        return float(s)
    s = school.get("avg_rank")
    if s is not None:
        return float(s)
    return None


    """

    计算招生计划修正系数 K_quota = Q_curr / Q_avg。

    

    含义：

      K_quota > 1 → 当年扩招 → 录取更容易 → 等效录取门槛下降

      K_quota < 1 → 当年缩招 → 录取更难   → 等效录取门槛上升

      K_quota = 1 → 计划持平 → 无需修正

    

    数据来源：

      school['quota_curr'] = 当年统招计划（school_rank_year.recruit_quota）

      school['avg_quota']  = 3年均计划（school_rank_stat.avg_quota）

    

    特殊处理：

      - avg_quota为NULL时：用历年实际录取人数（rank_max-rank_min）代替

      - 新学校（valid_year_count < 2）：不做个体修正，参考批次整体系数

    """

def _quota_adjustment(school, year):
    valid_years = school.get("valid_year_count", 0)

    

    # 新学校不适用个体修正

    if valid_years and valid_years < 2:

        return None  # 返回None表示"无个体修正，参考批次整体"

    

    q_curr = school.get("quota_curr")

    avg_q = school.get("avg_quota")

    

    # 回退方案：用历年实际录取人数估算

    if not q_curr or q_curr <= 0:

        rank_max = school.get("rank_max", 0)

        rank_min = school.get("rank_min", 0)

        if rank_max and rank_min and rank_max > rank_min:

            q_curr = rank_max - rank_min

    

    if not avg_q or avg_q <= 0 or not q_curr or q_curr <= 0:

        return None

    

    K_quota = float(q_curr) / float(avg_q)

    

    # v6新增：保护机制，当K_quota异常时不做修正

    # 合理范围：0.5 ~ 2.0（最多缩招50%或扩招100%）

    # 超出此范围说明数据可能有误，不应用来修正

    if K_quota < 0.5 or K_quota > 2.0:

        return None

    

    return K_quota



def _enrich_schools_with_quota(batch_schools, year):

    """

    从数据库补充各校当年统招计划数(quota_curr)和3年均计划(avg_quota)。

    在推荐前调用，修改原学校字典列表。

    """

    if not batch_schools:

        return batch_schools

    try:

        from rank_update_service import get_conn

        conn = get_conn()

        cur = conn.cursor()

        cur.execute("""

            SELECT r.school_id, r.recruit_quota, s.avg_quota

            FROM school_rank_year r

            LEFT JOIN school_rank_stat s ON r.school_id = s.school_id AND r.batch = s.batch

            WHERE r.year = ? AND r.recruit_quota > 0

        """, (year,))

        quota_map = {r[0]: {"quota_curr": r[1], "avg_quota": r[2]} for r in cur.fetchall()}

        conn.close()

        

        for school in batch_schools:

            sid = school.get("school_id")

            if not sid:

                sid = _guess_school_id(school.get("学校名称"))

            if sid and sid in quota_map:

                school["quota_curr"] = quota_map[sid]["quota_curr"]

                school["avg_quota"] = quota_map[sid]["avg_quota"]

            else:

                school["quota_curr"] = school.get("quota_curr")

                school["avg_quota"] = school.get("avg_quota")

    except Exception:

        pass  # 不因quota数据问题中断推荐

    return batch_schools





def _guess_school_id(school_name):

    """根据学校名称模糊匹配school_id（用于补充JSON数据的ID字段）"""

    if not school_name:

        return None

    try:

        from rank_update_service import get_conn

        conn = get_conn()

        cur = conn.cursor()

        cur.execute(

            "SELECT school_id FROM school_base WHERE school_name LIKE ? LIMIT 1",

            (school_name[:6] + "%",)

        )

        row = cur.fetchone()

        conn.close()

        return row[0] if row else None

    except Exception:

        return None







def _apply_quota_to_rank(rank, K_quota):

    """

    将招生计划修正系数应用于录取位次。

    

    公式：R_adj = R × (2 - K_quota)

    

    推导：

      K_quota = Q_curr / Q_avg

      扩招时：Q_curr > Q_avg → K > 1 → 2-K < 1 → R_adj < R（等效门槛下降）

      缩招时：Q_curr < Q_avg → K < 1 → 2-K > 1 → R_adj > R（等效门槛上升）

    

    例如：

      K=1.2（扩招20%）: R_adj = R × 0.8（门槛等效降低20%）

      K=0.8（缩招20%）: R_adj = R × 1.2（门槛等效上升20%）

    """

    if K_quota is None:

        return rank

    return rank * (2.0 - K_quota)





def _apply_quota_to_probability(prob, K_quota):

    """

    将招生计划修正系数应用于录取概率。

    

    扩招 → 概率上调；缩招 → 概率下调。

    调整幅度限制在±15%以内，避免过度修正。

    """

    if K_quota is None or prob is None:

        return prob

    # 每偏离1个百分点的计划变化，概率调整5%

    adjustment = (K_quota - 1.0) * 15

    return max(1.0, min(99.9, prob + adjustment))



def compute_delta(user_rank, school, total_pop=None):

    """

    计算位次差值。

    

    返回: (delta_raw, delta_pct, P_school, P_student)

    

    高分百分位定义 P = S/N×100：

    - P_student: 考生位次对应的百分位（越小排名越靠前，P=5%代表全市前5%）

    - P_school: 学校录取末位对应的百分位（越小学校门槛越高）

    - ΔP = P_school - P_student：正值代表考生排名优于学校录取底线，越大越稳

    

    改进点（v6）：

    1. 改用「高分百分位」替代「低分百分位」，家长直观易懂

    2. 直接返回P值，便于分层阈值计算

    """

    R = _school_avg_rank(school)

    if R is None or user_rank is None:

        return None, None, None, None

    ref = total_pop or _TOTAL_POP_REF

    delta_raw = R - user_rank

    

    # 高分百分位：P = S/N×100，越小成绩越好（与大众习惯一致）

    P_school = (R / ref) * 100

    P_student = (user_rank / ref) * 100

    delta_pct = P_school - P_student  # 正值=考生领先学校底线

    

    return delta_raw, delta_pct, P_school, P_student





def _get_tier_thresholds(school):

    """

    根据学校层级获取动态阈值（v6新增）。

    

    评审指出：头部学校（四大名校）0.2%的差距就会产生巨大录取分化，

    而尾部普高2%-4%的波动都正常。用统一阈值一刀切误差大。

    

    分层阈值（通过历年数据回测可进一步校准）：

    - 四大名校：最严格，阈值最小

    - 五小/省示范：中等

    - 普通公办/民办：较宽松

    """

    tier = school.get("tier", "民办")

    name = school.get("学校名称", "")

    

    # 四大名校：最顶级高中，竞争最激烈

    if tier == "四大" or "长郡" in name or "雅礼" in name or "一中" in name or "师大附中" in name:

        return {"baoj_bao": 1.5, "wen_upper": 0.3, "chong_lower": -0.3, "chong_high": -1.5}

    # 五小/省示范

    elif tier == "五小" or tier == "中坚公办":

        return {"baoj_bao": 2.5, "wen_upper": 1.0, "chong_lower": -1.0, "chong_high": -3.0}

    # 普通公办/民办

    else:

        return {"baoj_bao": 4.0, "wen_upper": 2.0, "chong_lower": -2.0, "chong_high": -5.0}





def _apply_k_volatility_adjustment(delta_pct, K, school):

    """

    K波动系数梯度扣减（v6优化）。

    

    评审指出原K≥5统一减20分存在缺陷：

    1. "减20分"定义模糊（是概率还是阈值？）

    2. 不区分波动强弱（K=5和K=20一样）

    3. 只修正冲刺档，保底/稳妥完全无修正

    

    改进：

    - 梯度扣减阈值而非概率，物理含义清晰

    - K越大扣减越多，覆盖全部档位

    - 波动院校整体保守，但不过度修正

    """

    if K < 5:

        return 0.0  # 无需修正

    

    tier_thr = _get_tier_thresholds(school)

    

    # 根据波动强度计算阈值扣减量

    if K >= 20:

        penalty = 2.0

    elif K >= 10:

        penalty = 1.5

    elif K >= 5:

        penalty = 0.8

    else:

        penalty = 0.0

    

    return penalty





def classify_by_delta(delta_raw, delta_pct, K, school):

    """

    根据Δ%和K分类冲/稳/保（v6优化版）。

    

    核心逻辑（高分百分位）：

      Δ% = P_school - P_student

      正值 → 学校录取底线百分位 > 考生百分位（考生排名优于学校历史底线）

      负值 → 考生排名弱于学校历史录取底线

    

    返回: (category, delta_raw, probability, risk_penalty, adjusted_delta_pct)

    """

    if delta_pct is None:

        return "不符合", delta_raw, 0, 0, delta_pct



    # 获取分层阈值

    thr = _get_tier_thresholds(school)

    

    # K波动修正：等效扩大"领先区"，缩小"落后区"

    # 效果：高波动学校降低录取预估，让家长更保守决策

    k_penalty = _apply_k_volatility_adjustment(delta_pct, K, school)

    adjusted_delta_pct = delta_pct - k_penalty

    

    # 分类边界（使用修正后的delta_pct）

    # Δ% > 阈值 → 保；Δ% > 阈值 → 稳；Δ% > 阈值 → 冲；否则 → 冲（高风险）

    

    # 保底：大幅领先学校底线

    if adjusted_delta_pct > thr["baoj_bao"]:

        return "保", delta_raw, 99.9, 0, adjusted_delta_pct

    

    # 稳妥：领先或基本持平

    if adjusted_delta_pct > thr["wen_upper"]:

        # 领先越多概率越高，上限99.9%

        excess = adjusted_delta_pct - thr["wen_upper"]

        prob = min(99.9, 90 + excess * 5)

        return "稳", delta_raw, round(prob, 1), 0, adjusted_delta_pct

    

    # 持平区：略弱于学校底线但差距不大

    if adjusted_delta_pct > thr["chong_lower"]:

        # 概率从稳妥上限平滑下降

        # thr["wen_upper"] → 90%, thr["chong_lower"] → 60%

        range_size = thr["wen_upper"] - thr["chong_lower"]

        position = (adjusted_delta_pct - thr["chong_lower"]) / range_size

        prob = max(60, 90 - (1 - position) * 30)

        return "稳", delta_raw, round(prob, 1), 0, adjusted_delta_pct

    

    # 冲刺区：明显弱于学校

    if adjusted_delta_pct > thr["chong_high"]:

        # 弱势冲刺，概率较低

        range_size = thr["chong_lower"] - thr["chong_high"]

        position = (adjusted_delta_pct - thr["chong_high"]) / range_size

        prob = max(20, 45 - position * 25)

        return "冲", delta_raw, round(prob, 1), 80, adjusted_delta_pct

    

    # 高风险冲刺：大幅弱于学校

    prob = max(5, 20 + adjusted_delta_pct * 3)

    return "冲", delta_raw, round(prob, 1), 120, adjusted_delta_pct

def compute_score(school, delta_raw, user_rank):

    """

    综合排序得分：Score = 10000/R - 0.6*|Δ| + TierWeight - RiskPenalty

    保留原始Δ用于得分计算（用户感知一致）。

    """

    R = _school_avg_rank(school)

    if not R:

        return 0

    tier = school.get("tier", "民办")

    tier_w = TIER_WEIGHT.get(tier, 0)

    K = compute_volatility(school)

    

    # v6: 波动系数梯度风险惩罚

    if K >= 20:

        risk_penalty = 150

    elif K >= 10:

        risk_penalty = 100

    elif K >= 5:

        risk_penalty = 60

    elif delta_raw > 1500:

        risk_penalty = 40

    else:

        risk_penalty = 0

    

    score = 10000 / R - 0.6 * abs(delta_raw) + tier_w - risk_penalty

    return round(score, 2)





def allocate_volunteers(categorized, batch_name, user_rank, total_pop):

    """

    按配比规则分配志愿数量。

    

    特殊调节：

    - 头部考生（rank<2000）：一批多冲，二批免保底警告

    - 临界学生（rank_ratio>0.45）：二批加重保底

    - 低分段（rank_ratio>0.7）：二批全力保底

    - 批次整体扩招时（根据BATCH_EXPANSION）：自动加重冲志愿比例

    

    保底不足时：自动将名额重新分配给稳/冲（不浪费名额）。

    """

    vol_count = BATCH_VOL.get(batch_name, 6)

    alloc = dict(ALLOCATION.get(batch_name, {"冲": 2, "稳": 3, "保": 1}))

    

    if user_rank and total_pop:

        rank_ratio = user_rank / total_pop

        

        # 批次整体扩招/缩招调节

        batch_exp = BATCH_EXPANSION.get(batch_name, 1.0)

        if batch_exp > 1.10:

            # 扩招>10%：多冲1所，志愿更激进

            extra_chong = min(2, round((batch_exp - 1.0) * 10))

            alloc["冲"] = min(vol_count - 2, alloc.get("冲", 2) + extra_chong)

            alloc["保"] = max(1, alloc.get("保", 1) - 1)

        elif batch_exp < 0.90:

            # 缩招>10%：多保1所，志愿更保守

            alloc["冲"] = max(1, alloc.get("冲", 2) - 1)

            alloc["保"] = min(vol_count - 1, alloc.get("保", 1) + 1)

        

        if rank_ratio < 0.04:        # 顶尖（前2%）：多冲稳

            alloc = {"冲": 3, "稳": 3, "保": 0}

        elif rank_ratio < 0.06:      # 头部（前6%）：多冲

            alloc = {"冲": 3, "稳": 2, "保": 1}

        elif rank_ratio > 0.75:      # 低分段（后25%）：全力保底

            alloc = {"冲": 1, "稳": 2, "保": max(2, vol_count - 3)}

        elif rank_ratio > 0.45:     # 临界普高线：加重保底

            alloc = {"冲": 1, "稳": 3, "保": max(4, vol_count - 4)}

    

    result = []

    

    # 分配时，若某类学校不足，剩余名额自动补到稳→冲

    for cat in ["冲", "稳", "保"]:

        schools = categorized.get(cat, [])

        schools_sorted = sorted(schools, key=lambda x: x.get("score", 0), reverse=True)

        count = min(alloc.get(cat, 0), len(schools_sorted))

        

        for s in schools_sorted[:count]:

            result.append({

                **s,

                "志愿序号": len(result) + 1,

                "分类": cat,

                "建议理由": _build_reason(cat, s.get("delta"), s.get("probability")),

            })

        

        # 名额节省：不够时记下差额，分配给后面的类别

        shortfall = alloc.get(cat, 0) - count

    

    # 若最终名额不足（保底不够且稳也不够），从冲中补充至 vol_count

    if len(result) < vol_count:

        already_used = {s["学校名称"] for s in result}

        remaining_slots = vol_count - len(result)

        

        # 优先从稳补，其次从冲补，最后从保补（应对顶尖考生所有学校都落入保类的极端情况）

        for cat in ["稳", "冲", "保"]:

            if remaining_slots <= 0:

                break

            schools = categorized.get(cat, [])

            schools_sorted = sorted(

                [s for s in schools if s["学校名称"] not in already_used],

                key=lambda x: x.get("score", 0), reverse=True

            )

            for s in schools_sorted:

                if remaining_slots <= 0:

                    break

                result.append({

                    **s,

                    "志愿序号": len(result) + 1,

                    "分类": cat,

                    "建议理由": _build_reason(cat, s.get("delta"), s.get("probability")),

                })

                already_used.add(s["学校名称"])

                remaining_slots -= 1

    

    return result





def _build_reason(cat, delta, prob):

    if cat == "冲":

        return f"位次差{delta}名，有希望（≈{prob}%概率）"

    elif cat == "稳":

        return f"位次领先{delta}名，把握大（≈{prob}%概率）"

    else:

        return f"强力保底，{prob}%概率录取"





def check_sliding_validation(allocated_batch1, allocated_batch2, user_grade, user_rank=None):

    """

    滑档校验（兜底安全机制）。

    

    user_rank：学生位次，用于判断是否高分学生（rank<2000=头部2%考生）。

    头部高分学生：二批保底要求自动豁免（因一批可录取优质学校）。

    低分临界学生（rank_ratio>0.45）：增加保底权重。

    """

    warnings = []

    

    # 1. 第一批次末尾必须有保底

    if allocated_batch1:

        last = allocated_batch1[-1]

        if last["分类"] != "保":

            warnings.append("⚠️ 第一批次最后一个志愿建议选1所保底学校，降低滑档风险")

    

    # 判断是否头部高分学生（rank<2000约前3.7%，一批可稳上好学校）

    is_top_student = user_rank is not None and user_rank < 2000

    

    # 2. 第二批次保底≥4个（头部高分学生豁免）

    b2_bao = [s for s in allocated_batch2 if s["分类"] == "保"]

    if not is_top_student and len(b2_bao) < 4:

        warnings.append(f"⚠️ 第二批次保底学校只有{len(b2_bao)}所，建议至少填4所保底")

    elif is_top_student and len(b2_bao) < 1:

        warnings.append("⚠️ 头部考生也建议二批填1所保底，以防一批滑档")

    

    # 3. 至少2所普通公办保底（头部高分学生豁免）

    b2_gongban_bao = [s for s in b2_bao if s.get("tier") != "民办"]

    if not is_top_student and len(b2_gongban_bao) < 2:

        warnings.append("⚠️ 公办保底不足，建议至少包含2所普通公办学校")

    

    # 4. 综评D等警告

    if has_d_grade(user_grade):

        warnings.append("🚨 您的综合素质评价有D等，一二批次普通高中可能无法录取，请关注中职志愿")

    

    return len(warnings) == 0, warnings





# ============================================================

# 主推荐函数

# ============================================================



def recommend_schools(user_rank, user_grade, user_score_2026, user_bio_grade, user_geo_grade, batch1_schools, batch2_schools, user_t_score=None, user_rank_orig=None):

    """

    完整推荐流程

    返回: {

        "batch1": {"冲": [...], "稳": [...], "保": [...], "allocated": [...]},

        "batch2": {...},

        "warnings": [...],

        "user_rank": ...,

        "滑档校验": {"safe": bool, "warnings": [...]}

    }

    """

    result = {

        "第一批次": {"冲": [], "稳": [], "保": [], "allocated": [], "不符合": []},

        "第二批次": {"冲": [], "稳": [], "保": [], "allocated": [], "不符合": []},

        "warnings": [],

        "user_rank": user_rank,

    }

    

    # 综合素质D等直接拦截

    if has_d_grade(user_grade):

        result["warnings"].append("🚨 综合素质评价有D等，一二批次普通高中无法录取，请重点关注中职志愿")

        return result

    

    # 2026新增：生物/地理D等拦截（若任一D等，入围受限）

    bio_d = str(user_bio_grade).upper() == "D" if user_bio_grade else False

    geo_d = str(user_geo_grade).upper() == "D" if user_geo_grade else False

    if bio_d or geo_d:

        result["warnings"].append(

            f"🚨 生物{'D等' if bio_d else ''}{'、' if bio_d and geo_d else ''}{'地理D等' if geo_d else ''}，部分优质高中可能无法录取，请关注中职志愿"

        )

    

    # 2026新增：T因子同分修正（第一层：修正考生等效位次）
    # 保存原始位次用于前端展示
    S_raw_for_output = user_rank_orig if user_rank_orig is not None else user_rank
    # 应用T因子修正：区分同分段内语数英强/弱考生的真实录取顺位
    S_adj, t_offset, same_seg_count, t_tier = apply_t_adjustment(user_rank, user_t_score)
    # 用修正后等效位次 S_adj 进行后续Δ计算（覆盖原有位次偏差）
    rank_for_delta = S_adj

    # 估算全市总人数

    TOTAL_POP = 50000  # 预估长沙市中考人数

    college_rate_map = {}  # 高考升学率缓存（2026年）



    # 从DB补充当年统招计划数据（用于招生计划修正）

    year = 2026  # TODO: 动态获取当前年份

    try:

        from rank_update_service import get_conn

        conn = get_conn()

        cur = conn.cursor()

        cur.execute("""

            SELECT r.school_id, r.recruit_quota, s.avg_quota

            FROM school_rank_year r

            LEFT JOIN school_rank_stat s ON r.school_id = s.school_id AND r.batch = s.batch

            WHERE r.year = ? AND r.recruit_quota > 0

        """, (year,))

        quota_map = {r[0]: {"quota_curr": r[1], "avg_quota": r[2]} for r in cur.fetchall()}



        # 批量查找缺失school_id的学校（一次查询，避免N+1）

        all_schools = batch1_schools + batch2_schools

        missing_sids = [sch for sch in all_schools if not sch.get("school_id")]

        if missing_sids:

            # 构造LIKE查询，一次获取所有匹配

            name_conditions = " OR ".join(["school_name LIKE ?" for _ in missing_sids])

            name_params = [sch.get("学校名称", "")[:6] + "%" for sch in missing_sids]

            cur.execute(f"SELECT school_id, school_name FROM school_base WHERE {name_conditions}")

            name_to_sid = {row[1][:6]: row[0] for row in cur.fetchall()}

            for sch in missing_sids:

                key = sch.get("学校名称", "")[:6]

                sch["school_id"] = name_to_sid.get(key)



        conn.close()



        # 注入配额数据

        for schools in [batch1_schools, batch2_schools]:

            for sch in schools:

                sid = sch.get("school_id")

                if sid and sid in quota_map:

                    sch["quota_curr"] = quota_map[sid]["quota_curr"]

                    sch["avg_quota"] = quota_map[sid]["avg_quota"]

                else:

                    sch["quota_curr"] = sch.get("quota_curr")

                    sch["avg_quota"] = sch.get("avg_quota")

    except Exception:

        pass  # 不因quota问题中断



    # 批量查询2026年高考升学率（独立于配额查询，确保总能执行）

    try:

        import os as _os_module

        db_path = _os_module.path.join(_os_module.path.dirname(__file__), "..", "data", "college_data.db")

        import sys as _sys

        conn2 = sqlite3.connect(db_path)

        conn2.row_factory = sqlite3.Row

        cur2 = conn2.cursor()

        cur2.execute("""

            SELECT school_name, MAX(tekong_rate) as tekong_rate, MAX(yiben_rate) as yiben_rate,

                   MAX(confidence) as confidence, MAX(source) as source

            FROM college_rate_data

            WHERE year=2026 AND class_type='学校整体'

            GROUP BY school_name

        """)

        rows_found = 0

        for r in cur2.fetchall():

            college_rate_map[r['school_name']] = {

                'tekong_rate': r['tekong_rate'],

                'yiben_rate': r['yiben_rate'],

                'confidence': r['confidence'],

                'source': r['source']

            }

            rows_found += 1

        conn2.close()

    except Exception as ex:

        import sys as _sys



    # 模糊匹配函数：处理"雅礼中学(光达校区)" → "雅礼中学" 等情况

    def _find_rate(school_name):

        """在college_rate_map中模糊查找升学率"""

        if school_name in college_rate_map:

            return college_rate_map[school_name]

        # 尝试去掉括号及内容（通用处理）

        import re

        core = re.sub(r'[（(][^)）]*[)）]', '', school_name).strip()

        if core in college_rate_map:

            return college_rate_map[core]

        # 尝试截取前6字（大多数学校前6字唯一）

        key6 = school_name[:6]

        for k in college_rate_map:

            if k.startswith(key6):

                return college_rate_map[k]

        return {}

    

    # 处理两批次

    for batch_name, schools in [("第一批次", batch1_schools), ("第二批次", batch2_schools)]:

        categorized = {"冲": [], "稳": [], "保": [], "不符合": []}

        

        for school in schools:

            # 跳过艺术特长（美术/音乐等）

            if school.get("是否艺术特长"):

                continue

            

            # 校验综合素质要求

            req_grade = school.get("综合素质等第", "-")

            if not grade_satisfies(req_grade, user_grade):

                categorized["不符合"].append({

                    **school,

                    "不符合原因": f"综合素质要求{req_grade}，您为{user_grade}"

                })

                continue

            

            # 2026新增：生物、地理等第入围校验

            req_bio = school.get("生物要求")

            req_geo = school.get("地理要求")

            bio_ok, bio_reason = biology_geography_satisfies(req_bio, req_geo, user_bio_grade, user_geo_grade)

            if not bio_ok:

                categorized["不符合"].append({

                    **school,

                    "不符合原因": bio_reason

                })

                continue

            

            # 计算Δ（原始 + 百分位差 + 招生计划修正）

            K = compute_volatility(school)

            quota_k = _quota_adjustment(school, 2026)

            

            delta_raw, delta_pct, P_school, P_student = compute_delta(rank_for_delta, school)

            if delta_raw is None:

                continue

            

            # 招生计划修正：将历史均值调整为当年等效录取位次

            if quota_k is not None:

                R_adj = _apply_quota_to_rank(delta_raw + rank_for_delta, quota_k)

                delta_raw = R_adj - rank_for_delta

                ref = TOTAL_POP_2025

                delta_pct = (R_adj / ref - user_rank / ref) * 100

            

            # 分类（使用百分位差）

            cat, adj_delta, prob, risk_penalty, adj_delta_pct = classify_by_delta(delta_raw, delta_pct, K, school)

            

            # 计算综合得分

            score = compute_score(school, delta_raw, user_rank)

            

            # 高考升学率计算（JSON优先，DB兜底，统一小数格式）

            _json_tekong = school.get("gaokao_tekong_rate")

            _json_yiben = school.get("gaokao_yiben_rate")

            _json_source = school.get("gaokao_source")

            _db_rate = _find_rate(school["学校名称"])

            _db_tekong = _db_rate.get("tekong_rate")

            _db_yiben = _db_rate.get("yiben_rate")

            if _json_tekong is not None:

                _tekong_final = _json_tekong

                _yiben_final = _json_yiben

                _source_final = _json_source

            elif _db_tekong is not None:

                _tekong_final = _db_tekong / 100 if _db_tekong > 1 else _db_tekong

                _yiben_final = _db_yiben / 100 if _db_yiben and _db_yiben > 1 else (_db_yiben or None)

                _source_final = _db_rate.get("source")

            else:

                _tekong_final = None

                _yiben_final = None

                _source_final = None



            school_info = {

                "学校名称": school["学校名称"],

                "班型": school.get("班型", "普通班"),

                "批次": school.get("批次"),

                "tier": school.get("tier", "民办"),

                "avg_rank": school.get("avg_rank"),

                "rank_max": school.get("rank_max"),

                "rank_min": school.get("rank_min"),

                "rank_std": school.get("rank_std"),

                "波动系数K": round(K, 1),

                "划线计划": school.get("划线计划"),

                "计划总数": school.get("计划录取人数"),

                "指标生占比": school.get("指标生占比", "60%"),

                "最低录取成绩_2025": school.get("最低录取成绩"),

                "最低录取成绩_2026_equiv": round(school.get("最低录取成绩", 0) * RATIO) if school.get("最低录取成绩") else None,

                "综合素质要求": req_grade,

                "delta": delta_raw,

                "delta_pct": round(delta_pct, 2),  # 高分百分位差

                "P_school": round(P_school, 2) if P_school else None,  # 学校录取底线百分位

                "P_student": round(P_student, 2) if P_student else None,  # 考生百分位

                "probability": _apply_quota_to_probability(
                    apply_t_probability_adjustment(prob, t_offset, cat), quota_k
                ),

                "score": score,

                "quota_curr": school.get("quota_curr"),

                "quota_k": round(quota_k, 3) if quota_k is not None else None,

                # v6新增：波动风险标注（梯度）

                "风险标注": ("语数英顶尖📈 " if t_offset < 0 else ("语数英偏弱📉 " if t_offset > 0 else "")) + ("极波动" if K >= 20 else ("强波动" if K >= 10 else ("波动" if K >= 5 else ("慎冲" if delta_raw > 1500 else "")))),

                "k_penalty": round(_apply_k_volatility_adjustment(delta_pct, K, school), 1),  # K修正量
                # 高考升学率（特控率/一本率）
                "特控率": _tekong_final,
                "一本率": _yiben_final,
                "升学率来源": _source_final,
                # 2026 T因子（语数英同分修正）
                "t_offset": t_offset,
                "t_tier": t_tier,
                "same_seg_count": same_seg_count,
                "S_raw": S_raw_for_output,
                "S_adj": S_adj,
            }

            

            categorized[cat].append(school_info)

        

        # 排序同类学校（按Score降序）

        for cat in ["冲", "稳", "保"]:

            categorized[cat] = sorted(categorized[cat], key=lambda x: x["score"], reverse=True)

        

        # 分配志愿

        allocated = allocate_volunteers(categorized, batch_name, user_rank, TOTAL_POP)

        

        result[batch_name] = {

            **categorized,

            "allocated": allocated,

            # 统计字段（供前端直接显示，消除计算歧义）

            "alloc_冲": len([s for s in allocated if s.get('分类') == '冲']),

            "alloc_稳": len([s for s in allocated if s.get('分类') == '稳']),

            "alloc_保": len([s for s in allocated if s.get('分类') == '保']),

            "pool_冲": len(categorized.get('冲', [])),

            "pool_稳": len(categorized.get('稳', [])),

            "pool_保": len(categorized.get('保', [])),

            # 预渲染的统计条HTML（后端计算，前端直接插，无缓存问题）

            "alloc_strip_html": f'<span class="alloc-pill chong">🚀 冲 {len([s for s in allocated if s.get("分类")=="冲"])}所</span>'

            f'<span class="alloc-pill wen">✅ 稳 {len([s for s in allocated if s.get("分类")=="稳"])}所</span>'

            f'<span class="alloc-pill bao">🛡️ 保 {len([s for s in allocated if s.get("分类")=="保"])}所</span>',

        }



    # 滑档校验

    safe, slide_warnings = check_sliding_validation(

        result["第一批次"]["allocated"],

        result["第二批次"]["allocated"],

        user_grade,

        user_rank

    )

    result["滑档校验"] = {"safe": safe, "warnings": slide_warnings}

    result["warnings"].extend(slide_warnings)

    # 2026 T因子结果透传到前端（用于展示语数英同分修正信息）
    result["t_score"] = user_t_score
    result["t_tier"] = t_tier
    result["t_offset"] = t_offset

    return result





def build_advice_text(user_rank, user_score_2026, score_2025_eq, grade, rec_result):

    """生成文字建议"""

    lines = []

    

    lines.append(f"📊 成绩换算：2026年{user_score_2026}分 ≈ 2025年{score_2025_eq}分")

    lines.append(f"📍 您的划线生位次：约第 {user_rank} 名（不含指标生）")

    lines.append(f"📋 综合素质等第：{grade}")

    lines.append("")

    

    b1_alloc = rec_result.get("第一批次", rec_result.get("batch1", {})).get("allocated", [])

    b2_alloc = rec_result.get("第二批次", rec_result.get("batch2", {})).get("allocated", [])

    

    if b1_alloc:

        chong1 = [s for s in b1_alloc if s["分类"] == "冲"]

        wen1 = [s for s in b1_alloc if s["分类"] == "稳"]

        bao1 = [s for s in b1_alloc if s["分类"] == "保"]

        

        lines.append(f"🟢 第一批次（6个平行志愿）：")

        if chong1:

            chong_show = chong1[:2]

            names = "、".join([s["学校名称"] for s in chong_show])

            lines.append(f"  冲（{len(chong_show)}所）：{names}")

        if wen1:

            wen_show = wen1[:3]

            names = "、".join([s["学校名称"] for s in wen_show])

            lines.append(f"  稳（{len(wen_show)}所）：{names}")

        if bao1:

            bao_show = bao1[:1]

            lines.append(f"  保（{len(bao_show)}所）：{bao_show[-1]['学校名称']}")

        lines.append("")

    

    if b2_alloc:

        chong2 = [s for s in b2_alloc if s["分类"] == "冲"]

        wen2 = [s for s in b2_alloc if s["分类"] == "稳"]

        bao2 = [s for s in b2_alloc if s["分类"] == "保"]

        

        lines.append(f"🟡 第二批次（12个平行志愿）：")

        if chong2:

            chong_show = chong2[:3]

            names = "、".join([s["学校名称"] for s in chong_show])

            lines.append(f"  冲（{len(chong_show)}所）：{names}")

        if wen2:

            wen_show = wen2[:5]

            names = "、".join([s["学校名称"] for s in wen_show])

            lines.append(f"  稳（{len(wen_show)}所）：{names}")

        if bao2:

            bao_show = bao2[:4]

            names = "、".join([s["学校名称"] for s in bao_show])

            lines.append(f"  保（{len(bao_show)}所）：{names}")

        lines.append("")

    

    # 警告

    for w in rec_result.get("warnings", []):

        lines.append(w)

    

    lines.append("")

    lines.append("⚠️ 免责声明：仅供参考，实际录取结果以官方发布为准。")

    

    return "\n".join(lines)





# ============================================================

# Flask 路由

# ============================================================



@app.route("/")

def index():

    from flask import make_response

    resp = make_response(render_template("index_v5.html"))

    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"

    resp.headers["Pragma"] = "no-cache"

    resp.headers["Expires"] = "0"

    return resp





@app.route("/api/recommend", methods=["POST"])

def api_recommend():

    """志愿推荐API（集成招生计划动态修正模型）"""

    from ip_tracker import _get_db_conn as get_conn

    payload = request.get_json()

    

    year = int(payload.get("year", 2026))

    score_2026 = int(payload.get("score", 0))

    grade = payload.get("grade", "4A1B")

    # 2026新增：生物、地理等第（考查科目，影响入围）

    bio_grade = payload.get("bio_grade")   # "A"/"B"/"C"/"D"/None

    geo_grade = payload.get("geo_grade")   # "A"/"B"/"C"/"D"/None

    user_rank_input = payload.get("user_rank")
    # IP限流检查
    client_ip = get_real_ip()
    if not _check_rate_limit(client_ip):
        return jsonify({"error": "请求过于频繁，请稍后再试", "code": 429}), 429

    # 2026新增：语数英三科分别输入（用于同分修正）
    # 优先使用三科分别输入的字段，其次兼容旧的 t_score 总分字段
    t_chinese  = payload.get("t_chinese")
    t_math      = payload.get("t_math")
    t_english   = payload.get("t_english")
    segment_data = payload.get("segment_table", [])

    # 方式1：三科分别输入 → 自动求和
    if t_chinese is not None or t_math is not None or t_english is not None:
        try:
            c = int(t_chinese) if t_chinese is not None else 0
            m = int(t_math)    if t_math     is not None else 0
            e = int(t_english) if t_english  is not None else 0
            user_t_score = c + m + e
        except (ValueError, TypeError):
            user_t_score = None
    # 方式2：旧接口 t_score 总分字段（向后兼容）
    else:
        t_score_raw = payload.get("t_score")
        user_t_score, _ = _parse_t_score(t_score_raw)
    # t_score无效时返回None（apply_t_adjustment会跳过修正，使用Offset=0）

    # 2026新增：兼容前端传的 student_t_score 字段（前端用了这个参数名）
    student_t = payload.get("student_t_score")
    if student_t is not None and user_t_score is None:
        user_t_score, _ = _parse_t_score(str(student_t))

    # 如果未提供分段表，从数据库自动加载（2025年两分段表）
    # 推荐结果缓存（命中则直接返回）
    cache_key = _make_cache_key(
        user_rank_input, score_2026, grade, bio_grade, geo_grade, user_t_score
    )
    cached = _get_cached(cache_key)
    if cached:
        # 缓存命中，包装标准响应格式后返回
        resp = {"code": 0, "_cached": True}
        resp.update(cached)
        return jsonify(resp)


    if not segment_data:

        conn = get_conn()

        cur = conn.cursor()

        cur.execute(

            "SELECT score_max, score_min, cum_count FROM score_segment WHERE year=? ORDER BY score_max DESC",

            (2025,)

        )

        rows = cur.fetchall()

        conn.close()

        if rows:

            segment_data = [{"score_max": r[0], "score_min": r[1], "cum_count": r[2]} for r in rows]

    

    batch1_ctrl_input = payload.get("batch1_control")

    batch2_ctrl_input = payload.get("batch2_control")

    

    # 分数校验

    if score_2026 < 200 or score_2026 > TOTAL_SCORE_2026:

        return jsonify({"error": f"请输入有效的2026年成绩（0-{TOTAL_SCORE_2026}分）"}), 400

    

    # 2026年其他科目满分（物理70+化学50+道法60+历史60+体育50=290）
    OTHER_SUBJECTS_MAX = 290
    if user_t_score is not None:
        other_score = score_2026 - user_t_score
        if user_t_score > score_2026:
            return jsonify({
                "error": f"成绩逻辑错误：语数英三科总分({user_t_score}分)超过了中考总分({score_2026}分)，请检查输入是否正确",
                "code": 400
            }), 400
        if other_score > OTHER_SUBJECTS_MAX:
            return jsonify({
                "error": f"成绩逻辑错误：语数英三科总分{user_t_score}分 + 其他科目{other_score}分 > 中考总分{score_2026}分，且其他科目最高只有{OTHER_SUBJECTS_MAX}分（物理70+化学50+道法60+历史60+体育50），请核对各科分数后重新输入",
                "code": 400
            }), 400

    # 2026分数 → 2025等价值

    score_2025_eq = score_to_2025_eq(score_2026)

    

    # 计算用户划线生位次

    user_rank = None

    if user_rank_input:

        user_rank = int(user_rank_input)

    elif segment_data:

        user_rank = estimate_rank_from_segment(score_2026, segment_data, use_exclude_pre_enroll=True)

    else:

        return jsonify({

            "error": "建议填入官方发布的【不含预录指标生】分段表（1分段表或2分段表均可）以获取更准确的排名推荐",

            "fallback_rank": None

        }), 400

    

    if user_rank is None or user_rank <= 0:

        return jsonify({"error": "无法从分段表解析有效排名，请检查格式或手动输入排名"}), 400

    

    # 执行推荐（_enrich_schools_with_quota 在 recommend_schools 内部调用）

    rec = recommend_schools(

        user_rank=user_rank,

        user_grade=grade,

        user_score_2026=score_2026,

        user_bio_grade=bio_grade,

        user_geo_grade=geo_grade,

        batch1_schools=BATCH1,

        batch2_schools=BATCH2,

        user_t_score=user_t_score,

        user_rank_orig=user_rank,

    )

    

    # 生成文字建议

    advice = build_advice_text(user_rank, score_2026, score_2025_eq, grade, rec)

    

    # 覆盖控制线（手动输入优先）

    control = dict(BATCH_CONTROL)

    if batch1_ctrl_input:

        control["第一批次"]["2026_equiv"] = int(int(batch1_ctrl_input) * RATIO)

    if batch2_ctrl_input:

        control["第二批次"]["2026_equiv"] = int(int(batch2_ctrl_input) * RATIO)

    

    # 构建响应字典并写入缓存
    result = {
        "year": year,
        "user_score_2026": score_2026,
        "score_2025_equiv": score_2025_eq,
        "user_grade": grade,
        "user_bio_grade": bio_grade,
        "user_geo_grade": geo_grade,
        "user_rank": user_rank,
        "ratio": RATIO,
        "control_scores": control,
        "batch_vol": BATCH_VOL,
        "quota_expansion": BATCH_EXPANSION,
        "recommendation": {
            "第一批次": rec.get("第一批次", rec.get("batch1")),
            "第二批次": rec.get("第二批次", rec.get("batch2")),
            "warnings": rec.get("warnings", []),
            "滑档校验": rec.get("滑档校验"),
        },
        "advice": advice,
        # T因子结果透传（语数英同分修正）
        "t_score": rec.get("t_score"),
        "t_tier": rec.get("t_tier"),
        "t_offset": rec.get("t_offset"),
        "total_pop_est": 50000,
    }
    _set_cached(cache_key, result)
    return jsonify(result)





@app.route("/api/schools", methods=["GET"])

def api_schools():

    batch = request.args.get("batch", "第一批次")

    # batch参数: 第一批次/第二批次/all

    all_schools = BATCH1 + BATCH2 if batch == "all" else (

        BATCH1 if batch == "第一批次" else BATCH2)

    return jsonify({

        "batch": batch,

        "count": len([s for s in all_schools if not s.get("是否艺术特长")]),

        "schools": [{

            "学校名称": s["学校名称"],

            "班型": s.get("班型", "普通班"),

            "tier": s.get("tier", "民办"),

            "avg_rank": s.get("avg_rank"),

            "rank_max": s.get("rank_max"),

            "rank_min": s.get("rank_min"),

            "rank_std": s.get("rank_std"),

            "划线计划": s.get("划线计划"),

            "计划总数": s.get("计划录取人数"),

            "指标生占比": s.get("指标生占比", "60%"),

            "最低录取成绩_2025": s.get("最低录取成绩"),

            "最低录取成绩_2026_equiv": round(s.get("最低录取成绩", 0) * RATIO) if s.get("最低录取成绩") else None,

            "综合素质要求": s.get("综合素质等第", "-"),

            "是否艺术特长": s.get("是否艺术特长", False),

        } for s in all_schools if not s.get("是否艺术特长")]

    })





@app.route("/api/stats", methods=["GET"])

def api_stats():

    return jsonify({

        "ratio": RATIO,

        "total_score_2026": TOTAL_SCORE_2026,

        "total_score_2025": TOTAL_SCORE_2025,

        "control": BATCH_CONTROL,

        "batch_vol": BATCH_VOL,

        "allocation": ALLOCATION,

        "tier_weights": TIER_WEIGHT,

        "data_version": DATA.get("version", "unknown"),

    })





# ============================================================

# 模块4：数据更新管理接口（集成rank_update_service）

# ============================================================



@app.route("/api/rank/import", methods=["POST"])

def api_import_year_data():

    """

    POST /api/rank/import

    文件导入接口：接收Excel/CSV/Txt文件，导入当年各校统招划线位次数据

    

    Form参数:

      year: int 导入年份（如2025）

      overwrite: bool 是否覆盖（默认true）

      file: multipart文件

    

    返回: {"success": bool, "imported": int, "stat_updated": int, "warnings": [...], "change_logs": [...]}

    """

    from rank_update_service import (

        init_db, get_conn, parse_year_data_file,

        import_year_data, batch_compute_and_update_stats, get_update_logs

    )

    

    year = request.form.get("year", type=int)

    overwrite = request.form.get("overwrite", "true").lower() == "true"

    file = request.files.get("file")

    

    if not year:

        return jsonify({"error": "缺少year参数"}), 400

    if not file:

        return jsonify({"error": "缺少file参数"}), 400

    

    init_db()

    

    file_content = file.read()

    records, parse_errors = parse_year_data_file(file_content, file.filename or "")

    

    if not records:

        return jsonify({

            "error": f"文件解析失败或无有效数据，错误: {parse_errors[:5]}"
        }), 400

    conn = _get_db_conn()
    result = import_year_data(conn, records, year, overwrite=overwrite)

    # 链路修复：导入后自动触发统计计算（更新 school_rank_stat + rank_update_log）
    stat_result = batch_compute_and_update_stats(conn, year=year)
    result["stat_updated"] = stat_result.get("stats_updated", 0)

    # 获取本次变更日志（最近20条）
    _, logs = get_update_logs(conn, year=year)
    result["change_logs"] = [
        {"school": log.school_name, "year": log.year,
         "change_type": log.change_type,
         "old_val": log.old_value, "new_val": log.new_value, "ts": log.update_ts}
        for log in logs[-20:]
    ]
    # 连接池统一管理，不手动 close

    

    # 附加解析错误（不影响导入）

    result["parse_warnings"] = parse_errors[:20]

    result["parse_total_lines"] = len(records) + len(parse_errors)

    

    # 写入缓存
    _set_cached(cache_key, result)
    return jsonify(result)





@app.route("/api/rank/crawl", methods=["POST"])

def api_crawl_rank():

    """

    POST /api/rank/crawl

    爬虫拉取接口：自动抓取教育局官网当年录取数据

    

    JSON参数: {"year": int, "urls": {...}}

    

    返回: {"success": bool, "imported": int, ...}

    """

    from rank_update_service import init_db, run_crawl_task

    

    payload = request.get_json() or {}

    year = payload.get("year") or datetime.now().year

    

    init_db()

    result = run_crawl_task(year=int(year))

    

    return jsonify(result)





@app.route("/api/rank/stats", methods=["GET"])

def api_rank_stats():

    """

    GET /api/rank/stats?batch=1

    读取统计表（avg_rank/rank_std等），供管理后台查看

    """

    from rank_update_service import init_db, get_conn, get_school_stats

    

    batch = request.args.get("batch", type=int)

    init_db()

    conn = get_conn()

    stats = get_school_stats(conn, batch=batch if batch in (1,2) else None)

    conn.close()

    return jsonify({"count": len(stats), "stats": stats})





@app.route("/api/rank/logs", methods=["GET"])

def api_rank_logs():

    """

    GET /api/rank/logs?year=2025&risk=warning&limit=50

    读取变更日志，辅助判断大小年波动

    """

    from rank_update_service import init_db, get_conn, get_update_logs

    

    year = request.args.get("year", type=int)

    risk = request.args.get("risk")  # warning/hint/normal

    limit = request.args.get("limit", 50, type=int)

    

    init_db()

    conn = get_conn()

    logs = get_update_logs(conn, year=year, risk_filter=risk, limit=limit)

    conn.close()

    return jsonify({"count": len(logs), "logs": logs})





@app.route("/api/rank/export", methods=["POST"])

def api_export_stats():

    """

    POST /api/rank/export

    导出统计表到JSON文件（可同步更新前端学校数据库）

    

    JSON参数: {"batch": int or null, "output_filename": "schools_2026_v2.json"}

    """

    from rank_update_service import init_db, get_conn, export_stats_to_json

    from pathlib import Path

    

    payload = request.get_json() or {}

    batch = payload.get("batch")  # 1/2/none

    filename = payload.get("output_filename", "schools_rank_export.json")

    

    init_db()

    conn = get_conn()

    output_path = Path(__file__).parent.parent / "data" / filename

    count = export_stats_to_json(conn, output_path, batch=batch if batch in (1,2) else None)

    conn.close()

    

    return jsonify({"success": True, "exported": count, "file": str(output_path)})





@app.route("/admin/rank")

def admin_rank():

    """院校位次数据管理后台页面"""

    return render_template("admin_rank.html")





# ============================================================

# 高考升学率数据模块 API (college_data)

# ============================================================

# Lazy import避免循环依赖

_college_manager = None



def _get_college_manager():

    global _college_manager

    if _college_manager is None:

        from college_data.crawler_manager import CrawlerManager

        from college_data.database import get_db

        _college_manager = CrawlerManager(get_db())

    return _college_manager





@app.route("/api/college_data/<school_name>", methods=["GET"])

def api_college_data(school_name):

    """

    GET /api/college_data/<学校名>

    获取学校升学率数据（含趋势、来源、可信度）

    ?year=2024 可指定年份



    响应格式（v2扁平化）:

    {

      "code": 0,

      "school_name": "长郡中学",

      "latest": { "yiben_rate": 92.3, "tekong_rate": 95.1, "year": 2024 },

      "years": { "2024": { "school_wide": {...}, "normal_class": {...} }, ... },

      "trend": { "yiben": [...], "tekong": [...] },

      "sources_summary": {...}

    }

    """

    year = request.args.get("year", type=int)

    mgr = _get_college_manager()

    raw = mgr.get_school_data(school_name, year)



    # 提取最新共识数据（用于快捷访问）

    latest = {}

    years_data = raw.get("data", {}) or {}

    # 按年份倒序，取第一个有school_wide的

    for y_str in sorted(years_data.keys(), reverse=True):

        yd = years_data[y_str]

        sw = yd.get("school_wide") if isinstance(yd, dict) else None

        if sw and sw.get("yiben_rate") is not None:

            latest = {"year": int(y_str), "yiben_rate": sw["yiben_rate"],

                     "tekong_rate": sw.get("tekong_rate"),

                     "gaokao_count": sw.get("gaokao_count"),

                     "confidence": sw.get("confidence", 0)}

            break



    # 保持 {code, data: {school_name, data: {...}, trend: {...}}} 结构以兼容前端

    # 同时在 data 下提供 latest 快捷访问

    return jsonify({

        "code": 0,

        "data": {

            "school_name": raw.get("school_name"),

            "latest": latest,

            "years": years_data,

            "trend": raw.get("trend", {}),

            "sources_summary": raw.get("sources_summary", {}),

        }

    })





@app.route("/api/college_data/validate/<school_name>", methods=["POST"])

def api_college_validate(school_name):

    """

    POST /api/college_data/validate/<学校名>

    手动触发交叉验证

    {"year": 2024, "class_type": "学校整体"}

    """

    from college_data.cross_validator import CrossValidator

    from college_data.database import get_db

    from college_data.models import TARGET_YEARS

    

    data = request.get_json() or {}

    year = data.get("year")

    class_type = data.get("class_type", "学校整体")

    validator = CrossValidator(get_db())

    

    if year:

        v = validator.validate(school_name, year, class_type)

        result = v

    else:

        results = []

        for y in TARGET_YEARS:

            v = validator.validate(school_name, y, class_type)

            results.append(v)

        result = results

    

    return jsonify({"code": 0, "data": result})





@app.route("/api/college_data/crawl", methods=["POST"])

def api_college_crawl():

    """

    POST /api/college_data/crawl

    触发数据采集

    {"schools": ["长郡中学"], "years": [2024], "force_refresh": true}

    """

    import asyncio

    data = request.get_json() or {}

    schools = data.get("schools")

    years = data.get("years")

    force = data.get("force_refresh", False)

    

    mgr = _get_college_manager()

    loop = asyncio.new_event_loop()

    asyncio.set_event_loop(loop)

    results = loop.run_until_complete(

        mgr.crawl_all(years=years, schools=schools, force_refresh=force)

    )

    loop.close()

    

    return jsonify({"code": 0, "data": results})





@app.route("/api/college_data/stats", methods=["GET"])

def api_college_stats():

    """

    GET /api/college_data/stats

    获取数据库统计和采集状态

    """

    from college_data.database import get_db

    mgr = _get_college_manager()

    db = get_db()

    return jsonify({

        "code": 0,

        "data": {

            "db_stats": db.get_stats(),

            "crawl_stats": mgr.get_crawl_stats()

        }

    })





@app.route("/api/college_data/review_queue", methods=["GET"])

def api_college_review_queue():

    """

    GET /api/college_data/review_queue

    获取待人工复核队列

    """

    from college_data.database import get_db

    db = get_db()

    with db.get_cursor() as cur:

        cur.execute("""

            SELECT * FROM manual_review_queue 

            WHERE status = 'pending'

            ORDER BY priority DESC, created_at ASC

            LIMIT 50

        """)

        rows = [dict(row) for row in cur.fetchall()]

    return jsonify({"code": 0, "data": rows})





@app.route("/api/college_data/review", methods=["POST"])

def api_college_review():

    """

    POST /api/college_data/review

    提交人工复核结果

    {"id": 1, "status": "approved", "reviewed_by": "admin", "notes": "..."}

    """

    from college_data.database import get_db

    from college_data.models import normalize_school_name

    

    data = request.get_json()

    if not data or not data.get("id"):

        return jsonify({"code": 1, "msg": "缺少id参数"}), 400

    

    db = get_db()

    with db.get_cursor() as cur:

        cur.execute("""

            UPDATE manual_review_queue 

            SET status = ?, reviewed_at = ?, reviewed_by = ?, review_notes = ?

            WHERE id = ?

        """, (

            data.get("status", "reviewed"),

            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),

            data.get("reviewed_by", "admin"),

            data.get("notes", ""),

            data.get("id")

        ))

    

    # 如果批准，同步更新原数据可信度

    if data.get("status") == "approved" and data.get("school_name"):

        school = normalize_school_name(data["school_name"])

        existing = db.get_rate_data(school, data["year"], data.get("class_type", "学校整体"))

        if existing:

            existing.confidence = 1.0

            existing.verified = True

            existing.verification_notes = data.get("notes", "")

            db.upsert_rate_data(existing)

    

    return jsonify({"code": 0, "msg": "复核结果已提交"})





# ============================================================

# 数据质量 API

# ============================================================



@app.route("/api/data_quality_report")

def api_data_quality_report():

    """

    GET /api/data_quality_report

    返回数据质量仪表盘数据，供前端展示数据缺口和更新状态

    """

    import sqlite3

    from pathlib import Path



    rank_db = Path(__file__).parent.parent / "data" / "changsha_zhongkao_rank.db"

    conn = sqlite3.connect(rank_db)

    cur = conn.cursor()



    result = {

        "generated_at": datetime.now().isoformat(),

        "total_schools": 0,

        "batch_data": {},

        "score_segment_year": None,

        "alerts": [],

        "missing_schools_summary": {},

    }



    # 学校总数

    cur.execute('SELECT COUNT(*) FROM school_base WHERE is_active=1')

    result["total_schools"] = cur.fetchone()[0]



    # 各批次数据完整性

    for batch, batch_name in [(1, "第一批次"), (2, "第二批次")]:

        cur.execute(f'SELECT COUNT(*) FROM school_base WHERE is_active=1 AND batch={batch}')

        total = cur.fetchone()[0]

        cur.execute(f'''

            SELECT COUNT(*) FROM school_rank_year r

            JOIN school_base s ON s.school_id = r.school_id

            WHERE r.year=2026 AND s.batch={batch}

            AND r.min_line_rank IS NOT NULL AND r.min_line_score IS NOT NULL

        ''')

        complete = cur.fetchone()[0]

        result["batch_data"][batch_name] = {

            "total": total,

            "complete": complete,

            "incomplete": total - complete,

            "complete_pct": round(complete / total * 100, 1) if total > 0 else 0,

        }



    # 分段表年份

    cur.execute('SELECT MAX(year) FROM score_segment')

    result["score_segment_year"] = cur.fetchone()[0]



    # 缺失学校摘要

    cur.execute('''

        SELECT s.batch, s.tier, COUNT(*) as cnt

        FROM school_rank_year r

        JOIN school_base s ON s.school_id = r.school_id

        WHERE r.year=2026 AND r.min_line_rank IS NULL

        GROUP BY s.batch, s.tier

    ''')

    for row in cur.fetchall():

        batch_key = "第一批次" if row[0] == 1 else "第二批次"

        if batch_key not in result["missing_schools_summary"]:

            result["missing_schools_summary"][batch_key] = {}

        result["missing_schools_summary"][batch_key][row[1]] = row[2]



    # 告警

    if result["score_segment_year"] < 2026:

        result["alerts"].append({

            "level": "critical",

            "message": "2026年分段表未导入，推荐算法中位次→分数换算可能不准确",

            "action": "请导入2026年官方分段表数据"

        })

    incomplete_pct = (result["batch_data"].get("第一批次", {}).get("incomplete", 0) + result["batch_data"].get("第二批次", {}).get("incomplete", 0))

    total_incomplete = result["batch_data"].get("第一批次", {}).get("incomplete", 0) +  result["batch_data"].get("第二批次", {}).get("incomplete", 0)

    if total_incomplete > 10:

        result["alerts"].append({

            "level": "warning",

            "message": f"{total_incomplete}所学校缺少2026年录取位次数据（多为新增/民办/职业学校）",

            "action": "民办学校无划线录取，可忽略；新增学校请运行: python3 src/admin_dashboard.py estimate"

        })



    conn.close()

    return jsonify({"code": 0, "data": result})





@app.route("/api/admin/quality")

def api_admin_quality():

    """

    GET /api/admin/quality

    管理员视图：完整的数据缺口清单（可导出）

    """

    import sqlite3

    from pathlib import Path



    rank_db = Path(__file__).parent.parent / "data" / "changsha_zhongkao_rank.db"

    conn = sqlite3.connect(rank_db)

    cur = conn.cursor()



    cur.execute('''

        SELECT s.school_name, s.batch, s.tier,

               r.min_line_rank, r.min_line_score, r.recruit_quota,

               r.year

        FROM school_rank_year r

        JOIN school_base s ON s.school_id = r.school_id

        WHERE r.year IN (2024, 2025, 2026) AND s.is_active=1

        ORDER BY s.batch, s.tier, s.school_name, r.year

    ''')

    rows = cur.fetchall()

    conn.close()



    # 整理成 {学校名: {年份: data}}

    school_data = {}

    for row in rows:

        name, batch, tier = row[0], row[1], row[2]

        yr, rank, score, quota = row[6], row[3], row[4], row[5]

        if name not in school_data:

            school_data[name] = {"batch": batch, "tier": tier, "years": {}}

        school_data[name]["years"][yr] = {"rank": rank, "score": score, "quota": quota}



    return jsonify({"code": 0, "data": school_data})





if __name__ == "__main__":

    print("🚀 长沙中考划线生志愿填报系统 v6（Δ算法+动态修正+T分同分修正）")

    print(f"   2026总分: {TOTAL_SCORE_2026} | 换算比例: {RATIO}")

    print(f"   第一批次: {BATCH_VOL['第一批次']}个志愿 {ALLOCATION['第一批次']}")

    print(f"   第二批次: {BATCH_VOL['第二批次']}个志愿 {ALLOCATION['第二批次']}")

    app.run(host="0.0.0.0", port=5199, debug=False)