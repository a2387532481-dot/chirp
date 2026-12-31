"""实时联网搜索与网页正文安全速读模块（零额外付费 Key，内置 SSRF 防护）。"""

from __future__ import annotations

import html
import ipaddress
import logging
import re
import socket
import urllib.parse
from html.parser import HTMLParser
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _TextExtractor(HTMLParser):
    """基于标准库 HTMLParser 的轻量正文与标题提取器。"""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "template"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section", "article"):
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = data.strip()
        if not cleaned:
            return
        if self._in_title:
            self.title_parts.append(cleaned)
        else:
            self.text_parts.append(cleaned + " ")


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", "", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def validate_public_http_url(url: str, *, resolve_dns: bool = True) -> str:
    """校验 URL 为公网 http/https 地址，阻断 file:// 与内网 SSRF。"""
    raw = url.strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http:// 或 https:// 公网网页链接。")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("网页链接缺少有效域名或主机名。")
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
        raise ValueError(f"安全策略禁止访问本地或内网地址：{host}")

    def _check_ip(ip_str: str) -> None:
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError(f"安全策略禁止访问内网或保留地址：{ip_str}")

    try:
        _check_ip(host)
        return raw
    except ValueError as exc:
        if "安全策略禁止" in str(exc):
            raise

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                addr = info[4][0]
                _check_ip(addr)
        except socket.gaierror as exc:
            raise ValueError(f"无法解析域名 {host}：{exc}") from exc
    return raw


def parse_duckduckgo_html(page_html: str, max_results: int = 5) -> list[dict[str, str]]:
    """解析 DuckDuckGo HTML 搜索结果页。"""
    results: list[dict[str, str]] = []
    # 匹配结果块中的标题链接与摘要
    link_matches = list(
        re.finditer(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            page_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
    )
    snippet_matches = list(
        re.finditer(
            r'<(?:a|div)[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>',
            page_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
    )
    for idx, m in enumerate(link_matches):
        href = html.unescape(m.group(1)).strip()
        if "uddg=" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            if qs.get("uddg"):
                href = qs["uddg"][0]
        title = _strip_tags(m.group(2))
        snippet = _strip_tags(snippet_matches[idx].group(1)) if idx < len(snippet_matches) else ""
        if title and href.startswith(("http://", "https://")):
            results.append({"title": title, "url": href, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


def parse_bing_html(page_html: str, max_results: int = 5) -> list[dict[str, str]]:
    """解析 Bing 搜索结果页（作为中文查询兜底源）。"""
    results: list[dict[str, str]] = []
    blocks = re.findall(
        r'<li[^>]+class="[^"]*b_algo[^"]*"[^>]*>(.*?)</li>',
        page_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for block in blocks:
        link = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, flags=re.IGNORECASE | re.DOTALL)
        if not link:
            continue
        href = html.unescape(link.group(1)).strip()
        title = _strip_tags(link.group(2))
        snip_m = re.search(r"<p[^>]*>(.*?)</p>", block, flags=re.IGNORECASE | re.DOTALL)
        snippet = _strip_tags(snip_m.group(1)) if snip_m else ""
        if title and href.startswith(("http://", "https://")):
            results.append({"title": title, "url": href, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


_DICT_NOISE_HINTS = (
    "新华字典",
    "汉语字典",
    "在线字典",
    "汉典",
    "字的意思",
    "组词",
    "笔顺",
    "拼音",
    "部首",
    "欧模网",
)
_DICT_QUERY_HINTS = ("字典", "词典", "拼音", "部首", "笔顺", "组词", "什么意思", "怎么读")


def parse_baidu_html(page_html: str, max_results: int = 5) -> list[dict[str, str]]:
    """解析百度搜索结果页（中文餐厅/本地生活/攻略高召回）。"""
    results: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    # 匹配常见百度结果容器
    blocks = re.findall(
        r'<div[^>]+class="[^"]*(?:c-container|result)[^"]*"[^>]*>(.*?)</div>\s*(?=<div[^>]+class="[^"]*(?:c-container|result)|$)',
        page_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not blocks:
        blocks = re.findall(r"<h3[^>]*>.*?</h3>.*?(?=<h3|$)", page_html, flags=re.IGNORECASE | re.DOTALL)

    for block in blocks:
        link = re.search(r'<h3[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, flags=re.IGNORECASE | re.DOTALL)
        if not link:
            continue
        href = html.unescape(link.group(1)).strip()
        title = _strip_tags(link.group(2))
        if not title or title in seen_titles:
            continue
        if href.startswith("/"):
            href = "https://www.baidu.com" + href
        if not href.startswith(("http://", "https://")):
            continue
        body_no_h3 = re.sub(r"<h3[^>]*>.*?</h3>", "", block, count=1, flags=re.IGNORECASE | re.DOTALL)
        snippet = _strip_tags(body_no_h3)[:220]
        seen_titles.add(title)
        results.append({"title": title, "url": href, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


def parse_sogou_html(page_html: str, max_results: int = 5) -> list[dict[str, str]]:
    """解析搜狗搜索结果页（覆盖中文点评、知乎与微信文章）。"""
    results: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    blocks = re.findall(
        r'<div[^>]+class="[^"]*(?:vrwrap|rb)[^"]*"[^>]*>(.*?)</div>\s*(?=<div[^>]+class="[^"]*(?:vrwrap|rb)|$)',
        page_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for block in blocks:
        link = re.search(r'<h3[^>]*>.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, flags=re.IGNORECASE | re.DOTALL)
        if not link:
            continue
        href = html.unescape(link.group(1)).strip()
        title = _strip_tags(link.group(2))
        if not title or title in seen_titles:
            continue
        if href.startswith("/"):
            href = "https://www.sogou.com" + href
        if not href.startswith(("http://", "https://")):
            continue
        snip_m = re.search(r'<p[^>]*>(.*?)</p>', block, flags=re.IGNORECASE | re.DOTALL)
        snippet = _strip_tags(snip_m.group(1))[:220] if snip_m else ""
        seen_titles.add(title)
        results.append({"title": title, "url": href, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


def filter_search_results(query: str, items: list[dict[str, str]]) -> list[dict[str, str]]:
    """剔除中文单字拆词导致的字典/词典等明显噪音结果，防止“欧记大排档 -> 欧字字典”式跑偏。"""
    if not items:
        return []
    q = (query or "").strip()
    q_low = q.lower()
    is_dict_query = any(h in q_low for h in _DICT_QUERY_HINTS)

    # 提取中文连续词组（>=2字）与英文/数字词元用于基础相关性验证
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", q)
    en_tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9]{2,}", q)]
    # 拆 2-gram 词片以便容错匹配（如“欧记大排档” -> “欧记”、“排档”、“大排档”）
    key_grams: list[str] = []
    for run in cjk_runs:
        if len(run) <= 4:
            key_grams.append(run)
        if len(run) >= 2:
            key_grams.append(run[:2])
            key_grams.append(run[-2:])

    cleaned: list[dict[str, str]] = []
    for item in items:
        title = str(item.get("title") or "")
        snippet = str(item.get("snippet") or "")
        hay = f"{title} {snippet}".lower()
        if not is_dict_query and any(noise in hay for noise in _DICT_NOISE_HINTS):
            continue
        cleaned.append(item)

    if not cleaned:
        return []

    # 若查询包含明确中文专名（>=3字），检查是否至少有一条结果命中核心 2-gram，避免全盘跑偏
    if len(cjk_runs) > 0 and max(len(r) for r in cjk_runs) >= 3 and key_grams:
        matched = [
            it for it in cleaned
            if any(g.lower() in f"{it.get('title', '')} {it.get('snippet', '')}".lower() for g in key_grams)
        ]
        if matched:
            return matched
        # 若结果一条核心词片都没命中，判定整批结果跑偏，触发换源重搜
        return []

    if en_tokens:
        matched_en = [
            it for it in cleaned
            if any(tok in f"{it.get('title', '')} {it.get('snippet', '')}".lower() for tok in en_tokens)
        ]
        if matched_en:
            return matched_en
    return cleaned


def web_search(
    query: str,
    max_results: int = 5,
    http_client: httpx.Client | None = None,
) -> list[dict[str, str]]:
    """执行免费联网搜索（中文多源聚合：百度 + 搜狗 + Bing 精准词 + DuckDuckGo 容错 + 垃圾词典过滤）。"""
    q = query.strip()
    if not q:
        raise ValueError("搜索关键词不能为空。")
    limit = max(1, min(8, int(max_results)))
    headers = {"User-Agent": _USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

    def _run(client: httpx.Client) -> list[dict[str, str]]:
        # 1. 国内中文查询优先百度与搜狗（本地门店、餐厅招牌菜、大众点评、攻略远比 cn.bing.com 准确）
        has_cjk = bool(re.search(r"[\u4e00-\u9fff]", q))
        if has_cjk:
            try:
                resp = client.get(
                    "https://www.baidu.com/s",
                    params={"wd": q, "rn": str(max(limit, 8))},
                    headers=headers,
                    follow_redirects=True,
                    timeout=8.0,
                )
                if resp.status_code == 200:
                    items = filter_search_results(q, parse_baidu_html(resp.text, max_results=limit + 3))
                    if items:
                        return items[:limit]
            except Exception as exc:
                logger.debug("百度搜索失败，尝试下一源：%s", exc)

            try:
                resp = client.get(
                    "https://www.sogou.com/web",
                    params={"query": q},
                    headers=headers,
                    follow_redirects=True,
                    timeout=8.0,
                )
                if resp.status_code == 200:
                    items = filter_search_results(q, parse_sogou_html(resp.text, max_results=limit + 3))
                    if items:
                        return items[:limit]
            except Exception as exc:
                logger.debug("搜狗搜索失败，尝试 Bing：%s", exc)

        # 2. Bing 中文搜索（若原词被拆成字典垃圾，自动加引号精准重搜）
        bing_queries = [q] if (not has_cjk or " " in q or '"' in q) else [q, f'"{q}"']
        for bq in bing_queries:
            try:
                resp = client.get(
                    "https://cn.bing.com/search",
                    params={"q": bq, "setlang": "zh-Hans"},
                    headers=headers,
                    follow_redirects=True,
                    timeout=8.0,
                )
                if resp.status_code == 200:
                    items = filter_search_results(q, parse_bing_html(resp.text, max_results=limit + 3))
                    if items:
                        return items[:limit]
            except Exception as exc:
                logger.debug("Bing 搜索失败，准备切换 DuckDuckGo 兜底：%s", exc)
                break

        # 3. DuckDuckGo HTML 兜底
        try:
            resp = client.get(
                "https://html.duckduckgo.com/html/",
                params={"q": q},
                headers=headers,
                follow_redirects=True,
                timeout=8.0,
            )
            if resp.status_code == 200:
                items = filter_search_results(q, parse_duckduckgo_html(resp.text, max_results=limit + 3))
                if items:
                    return items[:limit]
        except Exception as exc:
            logger.warning("DuckDuckGo 兜底搜索失败：%s", exc)
        return []

    if http_client is not None:
        return _run(http_client)
    with httpx.Client(timeout=12.0) as client:
        return _run(client)


def search_via_bocha(
    query: str,
    api_key: str,
    *,
    max_results: int = 6,
    base_url: str = "https://api.bochaai.com/v1/web-search",
    http_client: httpx.Client | None = None,
) -> list[dict[str, str]]:
    """调用博查（Bocha）AI 联网搜索 API（国内免翻墙首选，稳定返回真实 URL 与中文摘要）。"""
    q = (query or "").strip()
    key = (api_key or "").strip()
    if not q or not key:
        return []
    limit = max(1, min(10, int(max_results)))
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": q,
        "summary": True,
        "freshness": "noLimit",
        "count": limit,
    }

    def _call(client: httpx.Client) -> httpx.Response:
        return client.post(base_url, headers=headers, json=payload, timeout=12.0)

    if http_client is not None:
        resp = _call(http_client)
    else:
        with httpx.Client(timeout=14.0) as client:
            resp = _call(client)

    resp.raise_for_status()
    body = resp.json()
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    web_pages = (data.get("webPages") or {}) if isinstance(data, dict) else {}
    raw_items = web_pages.get("value") or []

    results: list[dict[str, str]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        snippet = str(item.get("summary") or item.get("snippet") or "").strip()[:360]
        site = str(item.get("siteName") or "").strip()
        if title and url.startswith(("http://", "https://")):
            results.append({"title": title, "url": url, "snippet": snippet, "site": site})
        if len(results) >= limit:
            break
    return results


def search_via_tavily(
    query: str,
    api_key: str,
    *,
    max_results: int = 6,
    base_url: str = "https://api.tavily.com/search",
    http_client: httpx.Client | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """调用 Tavily AI 搜索 API，返回 (摘要答案, 结构化真实链接列表)。"""
    q = (query or "").strip()
    key = (api_key or "").strip()
    if not q or not key:
        return "", []
    limit = max(1, min(10, int(max_results)))
    payload = {
        "api_key": key,
        "query": q,
        "search_depth": "basic",
        "max_results": limit,
        "include_answer": True,
    }

    def _call(client: httpx.Client) -> httpx.Response:
        return client.post(base_url, json=payload, timeout=14.0)

    if http_client is not None:
        resp = _call(http_client)
    else:
        with httpx.Client(timeout=16.0) as client:
            resp = _call(client)

    resp.raise_for_status()
    body = resp.json()
    answer = str(body.get("answer") or "").strip()
    results: list[dict[str, str]] = []
    for item in body.get("results") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        snippet = str(item.get("content") or "").strip()[:360]
        if title and url.startswith(("http://", "https://")):
            results.append({"title": title, "url": url, "snippet": snippet, "site": ""})
        if len(results) >= limit:
            break
    return answer, results


def smart_web_search(
    query: str,
    *,
    max_results: int = 5,
    bocha_api_key: str = "",
    bocha_api_base: str = "https://api.bochaai.com/v1/web-search",
    tavily_api_key: str = "",
    tavily_api_base: str = "https://api.tavily.com/search",
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """专业 AI 搜索 API 优先（博查 -> Tavily），未配置或故障时自动降级多源中文免费搜索。"""
    errors: list[str] = []
    if bocha_api_key:
        try:
            items = search_via_bocha(
                query,
                bocha_api_key,
                max_results=max_results,
                base_url=bocha_api_base,
                http_client=http_client,
            )
            if items:
                return {"source": "bocha", "answer": "", "results": items, "errors": errors}
        except Exception as exc:
            errors.append(f"bocha: {str(exc)[:100]}")
            logger.warning("博查搜索 API 调用失败，自动降级：%s", exc)

    if tavily_api_key:
        try:
            ans, items = search_via_tavily(
                query,
                tavily_api_key,
                max_results=max_results,
                base_url=tavily_api_base,
                http_client=http_client,
            )
            if items or ans:
                return {"source": "tavily", "answer": ans, "results": items, "errors": errors}
        except Exception as exc:
            errors.append(f"tavily: {str(exc)[:100]}")
            logger.warning("Tavily 搜索 API 调用失败，自动降级：%s", exc)

    items = web_search(query, max_results=max_results, http_client=http_client)
    return {"source": "web_multi_search", "answer": "", "results": items, "errors": errors}


def fetch_webpage(
    url: str,
    max_chars: int = 5000,
    http_client: httpx.Client | None = None,
    *,
    resolve_dns: bool = True,
) -> dict[str, str]:
    """安全抓取公网网页标题与纯文本正文。"""
    safe_url = validate_public_http_url(url, resolve_dns=resolve_dns)
    headers = {"User-Agent": _USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

    def _get(client: httpx.Client) -> httpx.Response:
        return client.get(safe_url, headers=headers, follow_redirects=True, timeout=15.0)

    if http_client is not None:
        resp = _get(http_client)
    else:
        with httpx.Client(timeout=15.0) as client:
            resp = _get(client)

    resp.raise_for_status()
    content_type = resp.headers.get("content-type", "").lower()
    if "html" in content_type or "<html" in resp.text[:500].lower():
        parser = _TextExtractor()
        parser.feed(resp.text)
        title = " ".join(parser.title_parts).strip() or safe_url
        raw_text = "".join(parser.text_parts)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines()]
        clean_text = "\n".join(ln for ln in lines if ln)
    else:
        title = safe_url
        clean_text = resp.text.strip()

    if len(clean_text) < 120 and http_client is None:
        # 疑似 JS 前端动态渲染页（知乎/公众号/SPA 等），在 SSRF 校验通过后尝试 Jina Reader 提取正文
        try:
            with httpx.Client(timeout=15.0) as jina_client:
                j_resp = jina_client.get(
                    f"https://r.jina.ai/{safe_url}",
                    headers={"User-Agent": _USER_AGENT, "Accept": "text/plain"},
                    follow_redirects=True,
                )
                if j_resp.status_code == 200 and len(j_resp.text.strip()) > len(clean_text):
                    clean_text = j_resp.text.strip()
        except Exception as exc:
            logger.debug("Jina Reader 兜底提取失败（忽略）：%s", exc)

    if len(clean_text) > max_chars:
        clean_text = clean_text[:max_chars].rstrip() + "\n……（网页正文较长，已截断）"

    return {
        "title": title,
        "url": str(resp.url),
        "content": clean_text or "（网页未提取到可读正文，可能依赖前端动态渲染）",
    }


def format_search_results(query: str, results: list[dict[str, str]]) -> str:
    if not results:
        return f"未检索到与「{query}」相关的联网结果，请换个关键词重试。"
    lines = [f"**联网搜索：{query}**", ""]
    for idx, item in enumerate(results, start=1):
        lines.append(f"{idx}. **[{item['title']}]({item['url']})**")
        if item.get("snippet"):
            lines.append(f"   {item['snippet']}")
    return "\n".join(lines)


def fetch_weather(city: str = "上海", http_client: httpx.Client | None = None) -> str:
    """查询免费实时天气与今明预报（基于 wttr.in JSON API，免 Key）。"""
    target = city.strip() or "上海"
    encoded = urllib.parse.quote(target)
    url = f"https://wttr.in/{encoded}?format=j1&lang=zh"
    headers = {"User-Agent": _USER_AGENT}

    if http_client is not None:
        resp = http_client.get(url, headers=headers, timeout=10.0)
    else:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(url, headers=headers)
    resp.raise_for_status()
    data = resp.json()

    current = (data.get("current_condition") or [{}])[0]
    weather_days = data.get("weather") or []

    desc_list = current.get("lang_zh") or current.get("weatherDesc") or [{}]
    desc = str(desc_list[0].get("value") or "未知")
    temp_c = current.get("temp_C", "?")
    feels_c = current.get("FeelsLikeC", "?")
    humidity = current.get("humidity", "?")
    wind = current.get("windspeedKmph", "?")

    lines = [
        f"**{target} 实时天气**",
        f"- 当前：**{desc}** · **{temp_c}°C**（体感 {feels_c}°C）",
        f"- 湿度：{humidity}% · 风速：{wind} km/h",
    ]
    day_labels = ("今天", "明天", "后天")
    if weather_days:
        lines.append("")
        lines.append("**未来预报**")
        for idx, day in enumerate(weather_days[:3]):
            label = day_labels[idx] if idx < len(day_labels) else str(day.get("date", ""))
            min_t = day.get("mintempC", "?")
            max_t = day.get("maxtempC", "?")
            hourly = day.get("hourly") or []
            rain_chances = [int(h.get("chanceofrain", 0) or 0) for h in hourly]
            max_rain = max(rain_chances) if rain_chances else 0
            rain_tip = f" · 降雨概率 {max_rain}%" if max_rain >= 20 else ""
            lines.append(f"- {label}（{day.get('date', '')}）：{min_t}°C ~ {max_t}°C{rain_tip}")
    return "\n".join(lines)
