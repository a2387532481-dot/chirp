"""极简中文消息与飞书交互卡片格式化器。"""

from __future__ import annotations

import datetime as dt
from typing import Any

ROLE_LABELS = {
    "hub": "Hub（主控）",
    "executor": "Executor（执行）",
    "advisor": "Advisor（顾问）",
}

STATUS_LABELS = {
    "in_progress": "进行中",
    "review": "待验收",
    "done": "已完成",
    "blocked": "已阻塞",
    "queued": "排队中",
}


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "未知"
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return str(value)


def _fmt_int(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def format_quotas_report(state: dict[str, Any]) -> str:
    quotas = state.get("quotas") or {}
    routing = state.get("routing") or {}
    lines = ["**三体额度状态**"]

    for role in ("hub", "executor", "advisor"):
        q = quotas.get(role) or {}
        rem = _fmt_pct(q.get("remaining_pct"))
        burn = q.get("burn_rate_pct_per_h")
        burn_str = f" · 速率 {float(burn):.1f}%/h" if burn is not None else ""
        source = q.get("source") or "未知"
        resets = q.get("resets_at")
        reset_str = f" · 重置 {str(resets)[:16].replace('T', ' ')}" if resets else ""
        lines.append(f"- {ROLE_LABELS[role]}：**{rem}**{burn_str}{reset_str}（来源：{source}）")

    track = routing.get("track") or routing.get("recommended_track") or ""
    reason = routing.get("reason") or routing.get("summary") or ""
    if track or reason:
        lines.append("")
        lines.append(f"当前路由：{track} {reason}".strip())
    return "\n".join(lines)


def format_decisions_report(state: dict[str, Any]) -> str:
    decisions = [d for d in (state.get("decisions") or []) if d.get("status") == "pending"]
    if not decisions:
        return "当前没有待拍板的决策项。"

    lines = [f"**待拍板决策（{len(decisions)} 项）**"]
    for item in decisions:
        dec_id = item.get("decision_id", "未知ID")
        question = item.get("question", "未填写问题")
        options = item.get("options") or []
        recommended = item.get("recommended")
        lines.append(f"\n- `{dec_id}`：{question}")
        if options:
            opt_parts = []
            for idx, opt in enumerate(options, start=1):
                mark = "（推荐）" if recommended and opt == recommended else ""
                opt_parts.append(f"{idx}. {opt}{mark}")
            lines.append("  选项：" + " ｜ ".join(opt_parts))
    lines.append("\n回复 `/拍板 <决策ID> <序号或选项>` 或直接告诉我你的选择即可完成拍板。")
    return "\n".join(lines)


def format_status_report(state: dict[str, Any], tokens: dict[str, Any] | None = None) -> str:
    mode = "演示模式" if state.get("is_demo") else "实盘模式"
    tasks = state.get("tasks") or []
    active_tasks = [t for t in tasks if t.get("status") != "done"]
    done_tasks = [t for t in tasks if t.get("status") == "done"]
    pending_decisions = [d for d in (state.get("decisions") or []) if d.get("status") == "pending"]
    dispatches = state.get("dispatches") or []

    lines = [f"**TriBody 监工台概览（{mode}）**", ""]
    lines.append(format_quotas_report(state))

    lines.append("")
    lines.append(f"**任务看板**（进行中 {len(active_tasks)} / 已完成 {len(done_tasks)}）")
    if active_tasks:
        for t in active_tasks[:6]:
            st = STATUS_LABELS.get(str(t.get("status")), str(t.get("status")))
            owner = ROLE_LABELS.get(str(t.get("owner")), str(t.get("owner")))
            prog = t.get("progress", 0)
            lines.append(f"- [{st} {prog}%] {t.get('title')}（{t.get('project', 'default')} · {owner}）")
    elif done_tasks:
        for t in done_tasks[:4]:
            verified = "已验收" if t.get("receipt_verified") else "已完成"
            lines.append(f"- [{verified}] {t.get('title')}（{t.get('project', 'default')}）")
    else:
        lines.append("- 暂无任务记录")

    if pending_decisions:
        lines.append("")
        lines.append(format_decisions_report(state))

    if dispatches:
        lines.append("")
        lines.append("**近期协作动态**")
        for ev in dispatches[:4]:
            src = ev.get("source", "?")
            tgt = ev.get("target", "?")
            kind = ev.get("kind", "dispatch")
            summary = ev.get("summary", "")
            lines.append(f"- [{kind}] {src} → {tgt}：{summary}")

    if tokens:
        totals = tokens.get("totals") or {}
        days = tokens.get("days", 7)
        lines.append("")
        lines.append(
            f"**近 {days} 日 Token 消耗**：总计 {_fmt_int(totals.get('total'))}"
            f"（Hub {_fmt_int(totals.get('hub'))} / Executor {_fmt_int(totals.get('executor'))} / Advisor {_fmt_int(totals.get('advisor'))}）"
        )

    return "\n".join(lines)


def format_daily_report(
    state: dict[str, Any],
    tokens: dict[str, Any] | None = None,
    date_str: str | None = None,
) -> str:
    today = date_str or dt.datetime.now().strftime("%Y-%m-%d")
    tasks = state.get("tasks") or []
    today_done = [
        t
        for t in tasks
        if t.get("status") == "done" and str(t.get("updated_at") or "").startswith(today)
    ]
    in_progress = [t for t in tasks if t.get("status") != "done"]
    pending_decisions = [d for d in (state.get("decisions") or []) if d.get("status") == "pending"]
    dispatches = state.get("dispatches") or []
    today_dispatches = [d for d in dispatches if str(d.get("at") or "").startswith(today)]

    lines = [f"**TriBody 每日成果汇报（{today}）**", ""]
    lines.append(f"**今日交付成果（{len(today_done)} 项）**")
    if today_done:
        for t in today_done[:10]:
            verified = " · 已验收" if t.get("receipt_verified") else ""
            note = f" — {t.get('notes')}" if t.get("notes") else ""
            lines.append(f"- {t.get('title')}（{t.get('project', 'default')}{verified}）{note}")
    else:
        recent_done = [t for t in tasks if t.get("status") == "done"][:3]
        if recent_done:
            lines.append("- 今日暂无新增完成任务，最近交付：")
            for t in recent_done:
                lines.append(f"  - {t.get('title')}（{t.get('project', 'default')}）")
        else:
            lines.append("- 今日暂无完成记录")

    if in_progress:
        lines.append("")
        lines.append(f"**推进中任务（{len(in_progress)} 项）**")
        for t in in_progress[:5]:
            st = STATUS_LABELS.get(str(t.get("status")), str(t.get("status")))
            lines.append(f"- [{st} {t.get('progress', 0)}%] {t.get('title')}（{t.get('project', 'default')}）")

    lines.append("")
    lines.append(f"**今日派单与回执**：共 {len(today_dispatches)} 次（最近记录共 {len(dispatches)} 条）")

    if pending_decisions:
        lines.append("")
        lines.append(format_decisions_report(state))

    lines.append("")
    lines.append(format_quotas_report(state))

    if tokens:
        totals = tokens.get("totals") or {}
        days = tokens.get("days", 7)
        lines.append("")
        lines.append(
            f"**近 {days} 日 Token 消耗**：总计 {_fmt_int(totals.get('total'))}"
            f"（Hub {_fmt_int(totals.get('hub'))} / Executor {_fmt_int(totals.get('executor'))} / Advisor {_fmt_int(totals.get('advisor'))}）"
        )

    return "\n".join(lines)


def format_notes_list(notes: list[dict[str, Any]], scope_label: str = "当前会话") -> str:
    if not notes:
        return f"**{scope_label}待办清单**\n\n暂无未完成待办。发送 `/记一下 <内容>` 或直接说“帮我记一下……”即可添加。"

    lines = [f"**{scope_label}待办清单（{len(notes)} 项）**", ""]
    for item in notes:
        mark = "✅" if item.get("done") else "⬜"
        author = f"（{item['author']}）" if item.get("author") else ""
        lines.append(f"- {mark} `#{item['id']}` {item['content']}{author}")
    lines.append("\n发送 `/完成待办 <编号>` 可标记完成（例：`/完成待办 1`）。")
    return "\n".join(lines)


def format_event_notification(
    title: str,
    lines: list[str],
    footer: str | None = None,
) -> tuple[str, str]:
    body_lines = [line for line in lines if line is not None]
    if footer:
        body_lines.append("")
        body_lines.append(f"> {footer}")
    return title, "\n".join(body_lines)


def build_feishu_card(
    title: str,
    markdown_body: str,
    template: str = "blue",
    footer_note: str | None = None,
) -> dict[str, Any]:
    """构造飞书通用交互卡片 JSON（兼容 PC 与移动端飞书及原地 PATCH 刷新）。"""
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": markdown_body or "……",
        }
    ]
    if footer_note:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": footer_note,
                    }
                ],
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {
                "tag": "plain_text",
                "content": title,
            },
        },
        "elements": elements,
    }
