#!/usr/bin/env python3
"""
可用的网页搜索客户端（无 API Key）

2026-10-22 实测重构，核心要点：
1. 当前 OpenClaw 版本已移除 `openclaw mcp call` 子命令 → 直接走公开搜索引擎 HTML 端点
2. 反爬：360 / 头条对高频匿名请求会返回「访问异常页面」或空结果（第 0 页）
   → 必须：复用带 Cookie 的会话 + 每引擎串行节流 + 失败退避 + 多引擎轮转
3. 实测可用：m.so.com（360 移动版）、so.toutiao.com（头条搜索）
   实测失效：cn.bing.com（CJK 多词查询被切词，返回无关结果）、www.baidu.com（安全验证 + 60s 超时）、
             www.so.com（反爬）、quark / yandex / mojeek（403 或超时）、m.sogou.com（403）

接口与 MCP web_search 保持一致：
    [{"title": str, "snippet": str, "link": str, "source": str}]
"""

import html
import re
import json
import random
import threading
import time
import urllib.parse
import urllib.request
import http.cookiejar
from typing import Dict, List, Optional

_UA_LIST = [
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
     "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
     "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"),
]

TIMEOUT = 12

# 每个引擎的最小请求间隔（秒），防止触发反爬
ENGINE_INTERVAL = {
    "360": 1.6,
    "toutiao": 1.8,
    "sogou": 2.0,
}


def _strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


class _Session:
    """带 Cookie 的共享会话（各引擎共用 CookieJar，模拟真实浏览器连访）"""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.lock = threading.Lock()
        self._last = {}          # engine -> last request ts
        self._blocked = {}       # engine -> 冷却截止时间戳

    def get(self, url: str, engine: str, referer: str = "") -> Optional[str]:
        # 1) 引擎级节流
        interval = ENGINE_INTERVAL.get(engine, 2.0)
        with self.lock:
            wait = self._last.get(engine, 0) + interval - time.time()
            if wait > 0:
                time.sleep(wait)
            if self._blocked.get(engine, 0) > time.time():
                return None
            ua = random.choice(_UA_LIST)
            headers = {
                "User-Agent": ua,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "identity",
                "Connection": "keep-alive",
            }
            if referer:
                headers["Referer"] = referer
            try:
                req = urllib.request.Request(url, headers=headers)
                with self.opener.open(req, timeout=TIMEOUT) as resp:
                    body = resp.read().decode("utf-8", "ignore")
                self._last[engine] = time.time()
                # 识别反爬页
                if ("访问异常" in body[:3000] or "安全验证" in body[:3000]
                        or "请输入验证码" in body[:3000]):
                    self._blocked[engine] = time.time() + 45
                    return None
                return body
            except Exception:
                self._last[engine] = time.time()
                self._blocked[engine] = time.time() + 20
                return None


SESSION = _Session()


class _Cache:
    """进程内查询缓存（同一关键词只请求一次）"""

    def __init__(self):
        self._d: Dict[str, List[Dict]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[List[Dict]]:
        with self._lock:
            return self._d.get(key)

    def set(self, key: str, value: List[Dict]) -> None:
        with self._lock:
            self._d[key] = value


CACHE = _Cache()


# ------------------------------------------------------------
# 360 移动版（主力）
# ------------------------------------------------------------

def _parse_360m(page: str, count: int) -> List[Dict]:
    out: List[Dict] = []
    blocks = re.split(r'<div[^>]*class="[^"]*res-list[^"]*"', page)[1:]
    for block in blocks:
        t = re.search(r'<h3[^>]*class="res-title[^"]*"[^>]*>(.*?)</h3>', block, re.S)
        if not t:
            continue
        title = _strip_tags(t.group(1))
        if not title:
            continue
        link = re.search(r'data-pcurl="([^"]+)"', block)
        desc = re.search(r'<p[^>]*class="[^"]*summary[^"]*"[^>]*>(.*?)</p>', block, re.S)
        if not desc:
            desc = re.search(r'<p[^>]*class="g-main"[^>]*>(.*?)</p>', block, re.S)
        out.append({
            "title": title,
            "snippet": _strip_tags(desc.group(1)) if desc else "",
            "link": html.unescape(link.group(1)) if link else "",
            "source": "360",
        })
        if len(out) >= count:
            break
    return out


def _search_360m(query: str, count: int) -> List[Dict]:
    url = "https://m.so.com/s?q=" + urllib.parse.quote(query)
    page = SESSION.get(url, "360", referer="https://m.so.com/")
    if not page:
        return []
    return _parse_360m(page, count)


# ------------------------------------------------------------
# 头条搜索
# ------------------------------------------------------------

def _json_str(chunk: str, key: str) -> Optional[str]:
    """从 JSON 片段中取字符串值（兼容 {"text":"..."} 与 "key":"..." 两种形态）"""
    m = re.search(r'"' + key + r'":\{"(?:[^"\\]|\\.)*?"text":"((?:[^"\\]|\\.)*)"',
                  chunk)
    if not m:
        m = re.search(r'"' + key + r'":"((?:[^"\\]|\\.)*)"', chunk)
    if not m:
        return None
    try:
        val = json.loads('"' + m.group(1) + '"')
    except Exception:
        val = m.group(1)
    val = re.sub(r"</?em>", "", val)
    return val.strip()


def _parse_toutiao(page: str, count: int) -> List[Dict]:
    """
    头条搜索结果解析。

    2026-10-22 修复：页面结构为 SSR 注入的 JSON 数组，每个结果项以
    `"id_str":"..."` 分隔，标题在 `display.data_ext.title.text`、
    摘要（含高亮 <em> 标签）在 `display.data_ext.summary.text`。
    旧实现匹配 `"abstract":"..."` / 顶层 `"title":"..."` —— 这些键在当前
    页面已不存在，导致取到的是 cr-params 属性串而非真实标题/摘要，
    最终解析器拿不到「一本率/特控率」数字。
    """
    out: List[Dict] = []
    seen = set()
    blocks = page.split('"id_str":')[1:]
    for b in blocks:
        title = _json_str(b, "title")
        summary = _json_str(b, "summary")
        if not title:
            continue
        url = _json_str(b, "url") or ""
        # 优先用 site_name 作为来源站点
        site = _json_str(b, "site_name") or ""
        sig = title[:40]
        if sig in seen:
            continue
        seen.add(sig)
        out.append({
            "title": title,
            "snippet": (summary or "")[:600],
            "link": url,
            "source": site or "toutiao",
        })
        if len(out) >= count:
            break
    return out


def _search_toutiao(query: str, count: int) -> List[Dict]:
    url = "https://so.toutiao.com/search?keyword=" + urllib.parse.quote(query)
    page = SESSION.get(url, "toutiao", referer="https://www.toutiao.com/")
    if not page:
        return []
    return _parse_toutiao(page, count)


# ------------------------------------------------------------
# 搜狗移动版（备选）
# ------------------------------------------------------------

def _parse_sogou_m(page: str, count: int) -> List[Dict]:
    out: List[Dict] = []
    blocks = re.split(r'<div[^>]*class="[^"]*(?:vrwrap|results)[^"]*"', page)[1:]
    for block in blocks:
        t = re.search(r'<h3[^>]*>(.*?)</h3>', block, re.S)
        if not t:
            continue
        title = _strip_tags(t.group(1))
        if not title:
            continue
        link = re.search(r'<a[^>]*href="([^"]+)"', t.group(1))
        desc = re.search(r'<p[^>]*class="[^"]*(?:str_info|text-layout|abstract)[^"]*"[^>]*>(.*?)</p>', block, re.S)
        out.append({
            "title": title,
            "snippet": _strip_tags(desc.group(1)) if desc else "",
            "link": html.unescape(link.group(1)) if link else "",
            "source": "sogou",
        })
        if len(out) >= count:
            break
    return out


def _search_sogou_m(query: str, count: int) -> List[Dict]:
    url = "https://m.sogou.com/web/searchList.jsp?keyword=" + urllib.parse.quote(query)
    page = SESSION.get(url, "sogou", referer="https://m.sogou.com/")
    if not page:
        return []
    return _parse_sogou_m(page, count)


ENGINES = [
    ("360", _search_360m),
    ("toutiao", _search_toutiao),
    ("sogou", _search_sogou_m),
]


def search(query: str, count: int = 8, use_cache: bool = True) -> List[Dict]:
    """执行搜索，依次尝试各引擎，返回合并去重后的结果"""
    key = f"{query}|{count}"
    if use_cache:
        cached = CACHE.get(key)
        if cached is not None:
            return cached

    merged: List[Dict] = []
    seen = set()
    for name, fn in ENGINES:
        try:
            results = fn(query, count)
        except Exception:
            results = []
        for r in results:
            sig = (r["title"][:40], r["snippet"][:40])
            if sig in seen:
                continue
            seen.add(sig)
            merged.append(r)
        if len(merged) >= count:
            break

    merged = merged[:count]
    if use_cache:
        CACHE.set(key, merged)
    return merged
