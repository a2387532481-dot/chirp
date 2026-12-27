"""AI 运营情报早报（去重+聚类+选题建议）、一键周报聚合与可观测性看板格式化。"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

import httpx

from .rss_reader import fetch_single_feed
from .storage import BotStorage


def _norm_title(title: str) -> str:
    return re.sub(r"[\W_]+", "", (title or "").lower())


def collect_deduped_rss_items(
    feeds: list[dict[str, Any]],
    *,
    per_feed: int = 5,
    http_client: httpx.Client | None = None,
    resolve_dns: bool = True,
) -> tuple[list[dict[str, str]], list[str]]:
    """拉取全部 RSS 源并按链接和归一化标题去重，返回 (去重条目列表, 失败源提示)。"""
    seen_links: set[str] = set()
    seen_titles: set[str] = set()
    items: list[dict[str, str]] = []
    errors: list[str] = []

    for f in feeds:
        name = str(f.get("name") or "未命名源")
        url = str(f.get("url") or "")
        try:
            res = fetch_single_feed(
                name,
                url,
                max_items=per_feed,
                http_client=http_client,
                resolve_dns=resolve_dns,
            )
            entries = res.get("entries") or []
            for e in entries:
                link = str(e.get("link") or "").strip()
                title = str(e.get("title") or "").strip()
                norm_t = _norm_title(title)
                if not title:
                    continue
                if (link and link in seen_links) or (norm_t and norm_t in seen_titles):
                    continue
                if link:
                    seen_links.add(link)
                if norm_t:
                    seen_titles.add(norm_t)
                items.append(
                    {
                        "source": name,
                        "title": title,
                        "link": link,
                        "summary": str(e.get("summary") or "")[:180],
                    }
                )
        except Exception as exc:
            errors.append(f"{name}：{exc}")

    return items, errors


def build_ops_brief_prompt(items: list[dict[str, str]], *, today_str: str | None = None) -> str:
    today = today_str or dt.datetime.now().strftime("%Y-%m-%d")
    lines = [
        f"以下是 {today} 去重后的最新行业资讯原始条目（共 {len(items)} 条）。",
        "请以资深 AI 产品/应用运营视角，生成一份极简高密度的飞书运营情报早报：",
        "1. **今日核心热点（按主题聚类 3~5 条）**：提炼真正重要的变化，附原链接；",
        "2. **行业趋势洞察（2~3 条）**：一句话点透背后信号，不讲空话；",
        "3. **可复用运营/内容选题建议（2 条）**：给可直接落地的切入角度与标题方向。",
        "",
        "原始资讯列表：",
    ]
    for idx, it in enumerate(items[:24], start=1):
        link_part = f" ({it['link']})" if it["link"] else ""
        sum_part = f" — {it['summary']}" if it["summary"] else ""
        lines.append(f"{idx}. [{it['source']}] {it['title']}{link_part}{sum_part}")
    return "\n".join(lines)


def build_weekly_report_prompt(
    storage: BotStorage,
    *,
    days: int = 7,
    tribody_state: dict[str, Any] | None = None,
) -> tuple[str, int]:
    """聚合近 N 天本地待办、收藏夹、群聊摘要与可选 TriBody 交付，返回 (周报提示词, 素材总条数)。"""
    act = storage.list_recent_activity(days=days)
    done_notes = act["done_notes"]
    open_notes = act["open_notes"]
    bookmarks = act["bookmarks"]
    group_msgs = act["group_messages"]

    tb_done: list[dict[str, Any]] = []
    tb_active: list[dict[str, Any]] = []
    if isinstance(tribody_state, dict):
        for t in tribody_state.get("tasks") or []:
            if t.get("status") == "done":
                tb_done.append(t)
            else:
                tb_active.append(t)

    total_items = len(done_notes) + len(open_notes) + len(bookmarks) + len(group_msgs) + len(tb_done) + len(tb_active)
    end_date = dt.datetime.now().strftime("%Y-%m-%d")
    start_date = (dt.datetime.now() - dt.timedelta(days=days)).strftime("%Y-%m-%d")

    lines = [
        f"请根据以下 {start_date} 至 {end_date}（近 {days} 天）的真实工作数据，生成一份可直接发飞书的高质量结构化周报：",
        "格式要求：",
        "- **一、本周核心产出**（动作 + 结果，优先前置具体交付物，剔除流水账）；",
        "- **二、推进中事项与卡点**（明确进度与下一步动作）；",
        "- **三、知识沉淀与关键讨论**（从收藏与群聊提炼高价值结论）；",
        "- **四、下周重点计划**（3 条以内可执行目标）。",
        "",
    ]

    if done_notes:
        lines.append("【本周已完成待办】")
        for n in done_notes:
            lines.append(f"- #{n['id']} {n['content']}")
    if open_notes:
        lines.append("【当前推进中待办】")
        for n in open_notes:
            lines.append(f"- #{n['id']} {n['content']}")
    if tb_done or tb_active:
        lines.append("【TriBody 协作项目进度】")
        for t in tb_done[:8]:
            lines.append(f"- [已完成] {t.get('title')}（{t.get('project', 'default')}）")
        for t in tb_active[:6]:
            lines.append(f"- [进行中 {t.get('progress', 0)}%] {t.get('title')}（{t.get('project', 'default')}）")
    if bookmarks:
        lines.append("【本周收藏沉淀】")
        for b in bookmarks[:12]:
            lines.append(f"- [{b['tag']}] {b['content'][:160]}")
    if group_msgs:
        lines.append("【近期群聊要点片段】")
        for m in group_msgs[:20]:
            lines.append(f"- [{m['created_at'][5:16]} {m['sender_name']}] {m['content'][:120]}")

    return "\n".join(lines), total_items


def format_telemetry_report(
    summary: dict[str, Any],
    *,
    knowledge_stats: dict[str, int] | None = None,
    skills_enabled: int = 0,
    skills_total: int = 0,
    memories_count: int = 0,
) -> str:
    """将 SQLite 可观测性数据排版为飞书指标卡片（可直接作为简历量化依据）。"""
    days = summary.get("days", 7)
    total = int(summary.get("total_calls", 0))
    lines = [f"**小鸡 · CHIRP 近 {days} 日运行与可观测性看板**", ""]

    if total == 0:
        lines.append("近 7 日暂无大模型调用记录。多聊几轮或体验 `/看图`、`/问知识库` 后再来查看！")
    else:
        lines.append(f"- **总调用次数**：`{total}` 次（成功率 **{summary['success_rate']}%**）")
        lines.append(
            f"- **响应延迟**：平均 `{summary['avg_latency_ms']} ms` · P95 `{summary['p95_latency_ms']} ms`"
        )
        lines.append(
            f"- **Token 消耗**：总计 `{summary['total_tokens']:,}`"
            f"（输入 `{summary['prompt_tokens']:,}` / 输出 `{summary['completion_tokens']:,}`）"
        )
        lines.append(
            f"- **Agent 工具调用**：共 `{summary['tool_calls']}` 次（成功率 **{summary['tool_success_rate']}%**）"
        )
        lines.append(f"- **多模型熔断降级**：触发 `{summary['fallback_count']}` 次")

        by_prov = summary.get("by_provider") or {}
        if by_prov:
            lines.append("")
            lines.append("**各模型通道分布**")
            for prov, info in by_prov.items():
                rate = round(info["ok"] * 100.0 / max(1, info["calls"]), 1)
                lines.append(
                    f"- `{prov}`：`{info['calls']}` 次 · 成功率 `{rate}%` · 均耗 `{info['avg_latency_ms']} ms` · Tokens `{info['tokens']:,}`"
                )

    lines.append("")
    lines.append("**个人资产与插件状态**")
    k_sources = (knowledge_stats or {}).get("sources", 0)
    k_chunks = (knowledge_stats or {}).get("chunks", 0)
    lines.append(f"- **知识库 RAG**：已索引 `{k_sources}` 份来源 / `{k_chunks}` 个语义片段")
    lines.append(f"- **长期用户记忆**：`{memories_count}` 条")
    lines.append(f"- **可插拔 Skills**：已启用 `{skills_enabled}` / 共 `{skills_total}` 套")
    return "\n".join(lines)
