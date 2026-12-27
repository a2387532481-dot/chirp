"""轻量 RSS 2.0 / Atom 订阅抓取与科技资讯早报模块（纯标准库 XML 解析）。"""

from __future__ import annotations

import datetime as dt
import logging
import re
from xml.etree import ElementTree as ET

import httpx

from .web_tools import validate_public_http_url

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed_xml(xml_text: str, max_items: int = 5) -> list[dict[str, str]]:
    """解析标准 RSS 2.0 或 Atom XML，返回 [{title, link, summary}]。"""
    root = ET.fromstring(xml_text.strip().encode("utf-8", errors="replace"))
    items: list[dict[str, str]] = []

    for node in root.iter():
        tag = _local_tag(node.tag)
        if tag not in ("item", "entry"):
            continue
        title = ""
        link = ""
        summary = ""
        for child in node:
            ctag = _local_tag(child.tag)
            if ctag == "title" and not title:
                title = (child.text or "").strip()
            elif ctag == "link" and not link:
                href = (child.attrib.get("href") or "").strip()
                link = href or (child.text or "").strip()
            elif ctag in ("description", "summary", "content") and not summary:
                raw_sum = (child.text or "").strip()
                summary = re.sub(r"\s+", " ", _TAG_RE.sub("", raw_sum)).strip()[:120]
        if title:
            items.append({"title": title, "link": link, "summary": summary})
        if len(items) >= max_items:
            break
    return items


def fetch_single_feed(
    name: str,
    url: str,
    *,
    max_items: int = 4,
    http_client: httpx.Client | None = None,
    resolve_dns: bool = True,
) -> dict:
    safe_url = validate_public_http_url(url, resolve_dns=resolve_dns)
    headers = {"User-Agent": "Chirp/2.0 (+RSS Reader)"}
    if http_client is not None:
        resp = http_client.get(safe_url, headers=headers, follow_redirects=True, timeout=12.0)
    else:
        with httpx.Client(timeout=12.0) as client:
            resp = client.get(safe_url, headers=headers, follow_redirects=True)
    resp.raise_for_status()
    entries = parse_feed_xml(resp.text, max_items=max_items)
    return {"name": name, "url": safe_url, "entries": entries}


def build_rss_digest(
    feeds: list[dict[str, str]],
    *,
    per_feed: int = 3,
    http_client: httpx.Client | None = None,
    resolve_dns: bool = True,
) -> str:
    """拉取全部已订阅 RSS 源并排版为极简中文早报 Markdown。"""
    if not feeds:
        return (
            "当前还没有订阅任何 RSS 资讯源。\n\n"
            "发送 `/订阅 <名称> <RSS链接>` 即可添加，例如：\n"
            "`/订阅 阮一峰 https://www.ruanyifeng.com/blog/atom.xml`"
        )

    today = dt.datetime.now().strftime("%Y-%m-%d")
    lines = [f"**每日科技/RSS 资讯早报（{today}）**", ""]
    any_entry = False

    for feed in feeds:
        fname = feed["name"]
        furl = feed["url"]
        try:
            res = fetch_single_feed(
                fname,
                furl,
                max_items=per_feed,
                http_client=http_client,
                resolve_dns=resolve_dns,
            )
            entries = res["entries"]
            lines.append(f"**{fname}**")
            if entries:
                any_entry = True
                for item in entries:
                    if item["link"]:
                        lines.append(f"- [{item['title']}]({item['link']})")
                    else:
                        lines.append(f"- {item['title']}")
            else:
                lines.append("- 暂无最新条目")
            lines.append("")
        except Exception as exc:
            logger.warning("拉取 RSS 源 %s 失败：%s", fname, exc)
            lines.append(f"**{fname}**")
            lines.append(f"- 拉取失败：{exc}")
            lines.append("")

    if not any_entry:
        lines.append("> 提示：若源站需要代理，请确认本机网络通畅或检查 RSS 链接是否正确。")
    return "\n".join(lines).strip()
