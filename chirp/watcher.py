"""TriBody 监工台状态监听、变更播报与定时日报引擎。"""

from __future__ import annotations

import datetime as dt
import logging
import threading
from typing import Any

from .channels.base import BaseChannel, OutboundMessage
from .config import BotConfig
from .formatter import (
    ROLE_LABELS,
    STATUS_LABELS,
    format_daily_report,
    format_event_notification,
)
from .rss_reader import build_rss_digest
from .storage import BotStorage
from .tribody_client import TriBodyClient, TriBodyUnavailableError

logger = logging.getLogger(__name__)


class TriBodyWatcher:
    """周期轮询本地 TriBody 监工台，捕获工作流成果与关键节点并广播至所有启用通道。"""

    def __init__(
        self,
        config: BotConfig,
        storage: BotStorage,
        tribody_client: TriBodyClient,
        channels: list[BaseChannel],
        brain: Any | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.tribody_client = tribody_client
        self.channels = channels
        self.brain = brain
        self._offline_logged = False

    def _seed_baseline(self, state: dict[str, Any]) -> None:
        """首次启动时静默记录历史存量事件，避免开机刷屏历史旧动态。"""
        for task in state.get("tasks") or []:
            task_id = task.get("task_id")
            status = task.get("status")
            verified = bool(task.get("receipt_verified"))
            if task_id and (status in ("review", "done") or verified):
                self.storage.mark_event(f"task:{task_id}:{status}:{int(verified)}", category="seed_task")

        for ev in state.get("dispatches") or []:
            ev_id = ev.get("event_id")
            if ev_id and ev.get("kind") == "receipt":
                self.storage.mark_event(f"dispatch:{ev_id}", category="seed_dispatch")

        for dec in state.get("decisions") or []:
            dec_id = dec.get("decision_id")
            if dec_id and dec.get("status") == "pending":
                self.storage.mark_event(f"decision:{dec_id}", category="seed_decision")

        self.storage.set_kv("watcher_seeded", "1")
        logger.info("TriBody 监听器首次冷启动基线已建立，后续新增成果将实时播报。")

    def _check_daily_report(
        self,
        state: dict[str, Any],
        now: dt.datetime,
    ) -> OutboundMessage | None:
        target_hhmm = self.config.daily_report_time.strip()
        if not target_hhmm or ":" not in target_hhmm:
            return None

        today_str = now.strftime("%Y-%m-%d")
        if self.storage.get_kv("daily_report_last_date") == today_str:
            return None

        current_hhmm = now.strftime("%H:%M")
        if current_hhmm < target_hhmm:
            return None

        try:
            tokens = self.tribody_client.get_tokens(days=7)
        except TriBodyUnavailableError:
            tokens = None

        body = format_daily_report(state, tokens=tokens, date_str=today_str)
        self.storage.set_kv("daily_report_last_date", today_str)
        return OutboundMessage(
            title=f"TriBody 每日成果汇报（{today_str}）",
            content=body,
            level="info",
            card_template="indigo",
        )

    def _check_morning_brief(self, now: dt.datetime) -> OutboundMessage | None:
        target_hhmm = self.config.morning_brief_time.strip()
        if not target_hhmm or ":" not in target_hhmm:
            return None

        today_str = now.strftime("%Y-%m-%d")
        if self.storage.get_kv("morning_brief_last_date") == today_str:
            return None
        if now.strftime("%H:%M") < target_hhmm:
            return None

        feeds = self.storage.list_rss_feeds()
        if not feeds:
            return None

        if self.brain is not None and hasattr(self.brain, "generate_ops_morning_brief"):
            body = self.brain.generate_ops_morning_brief()
        else:
            body = build_rss_digest(feeds, per_feed=3)
        self.storage.set_kv("morning_brief_last_date", today_str)
        return OutboundMessage(
            title=f"小鸡 · AI 运营情报早报（{today_str}）",
            content=body,
            level="info",
            card_template="blue",
        )

    def _check_weekly_report(self, now: dt.datetime) -> OutboundMessage | None:
        raw = self.config.weekly_report_time.strip()
        if not raw:
            return None
        parts = raw.split()
        if len(parts) != 2 or ":" not in parts[1]:
            return None
        day_map = {
            "mon": 0, "1": 0, "周一": 0,
            "tue": 1, "2": 1, "周二": 1,
            "wed": 2, "3": 2, "周三": 2,
            "thu": 3, "4": 3, "周四": 3,
            "fri": 4, "5": 4, "周五": 4,
            "sat": 5, "6": 5, "周六": 5,
            "sun": 6, "7": 6, "周日": 6,
        }
        target_wd = day_map.get(parts[0].lower())
        target_hhmm = parts[1]
        if target_wd is None or now.weekday() != target_wd:
            return None
        if now.strftime("%H:%M") < target_hhmm:
            return None

        week_key = now.strftime("%G-W%V")
        if self.storage.get_kv("weekly_report_last_week") == week_key:
            return None
        if self.brain is None or not hasattr(self.brain, "generate_weekly_report"):
            return None

        body = self.brain.generate_weekly_report(days=7)
        self.storage.set_kv("weekly_report_last_week", week_key)
        return OutboundMessage(
            title=f"小鸡 · 自动工作周报（{now.strftime('%Y-%m-%d')}）",
            content=body,
            level="info",
            card_template="indigo",
        )

    def poll_once(self, now: dt.datetime | None = None) -> list[OutboundMessage]:
        """执行单次状态拉取与事件检测，返回本轮应播报的消息列表。"""
        current_time = now or dt.datetime.now()
        messages: list[OutboundMessage] = []

        # 独立检查每日 AI 运营情报早报与每周自动周报（不依赖本地 TriBody 监工台是否在线）
        morning_msg = self._check_morning_brief(current_time)
        if morning_msg is not None:
            messages.append(morning_msg)
        weekly_msg = self._check_weekly_report(current_time)
        if weekly_msg is not None:
            messages.append(weekly_msg)

        try:
            state = self.tribody_client.get_state()
            if self._offline_logged:
                logger.info("已恢复连接到本地 TriBody 监工台。")
                self._offline_logged = False
        except TriBodyUnavailableError as exc:
            if not self._offline_logged:
                logger.warning("%s（机器人聊天、定时提醒、早报与记忆库查询仍正常可用）", exc)
                self._offline_logged = True
            return messages

        if self.storage.get_kv("watcher_seeded") != "1":
            self._seed_baseline(state)
            daily_msg = self._check_daily_report(state, current_time)
            if daily_msg is not None:
                messages.append(daily_msg)
            return messages

        # 1. 任务进入待验收 / 已完成 / 验收通过
        for task in state.get("tasks") or []:
            task_id = str(task.get("task_id") or "")
            status = str(task.get("status") or "")
            verified = bool(task.get("receipt_verified"))
            if not task_id or (status not in ("review", "done") and not verified):
                continue

            event_key = f"task:{task_id}:{status}:{int(verified)}"
            if self.storage.has_event(event_key):
                continue

            self.storage.mark_event(event_key, category="task")
            st_label = "已验收通过" if verified else STATUS_LABELS.get(status, status)
            owner = ROLE_LABELS.get(str(task.get("owner")), str(task.get("owner") or "未知"))
            lines = [
                f"- 任务：**{task.get('title', '未命名任务')}**（`{task_id}`）",
                f"- 项目：{task.get('project', 'default')}",
                f"- 负责角色：{owner}",
                f"- 当前状态：**{st_label}**（进度 {task.get('progress', 0)}%）",
            ]
            if task.get("notes"):
                lines.append(f"- 成果备注：{task.get('notes')}")
            title, body = format_event_notification(
                f"TriBody 成果进展：{st_label}",
                lines,
                footer="回复 `/状态` 查看完整看板",
            )
            messages.append(
                OutboundMessage(
                    title=title,
                    content=body,
                    level="success" if (status == "done" or verified) else "info",
                    card_template="green" if (status == "done" or verified) else "blue",
                )
            )

        # 2. 派单回执（receipt）
        for ev in state.get("dispatches") or []:
            ev_id = str(ev.get("event_id") or "")
            if not ev_id or ev.get("kind") != "receipt":
                continue
            event_key = f"dispatch:{ev_id}"
            if self.storage.has_event(event_key):
                continue

            self.storage.mark_event(event_key, category="dispatch")
            src = ROLE_LABELS.get(str(ev.get("source")), str(ev.get("source")))
            tgt = ROLE_LABELS.get(str(ev.get("target")), str(ev.get("target")))
            lines = [
                f"- 流向：{src} → {tgt}",
                f"- 摘要：{ev.get('summary', '')}",
            ]
            if ev.get("receipt_hash"):
                lines.append(f"- 回执校验：`{str(ev.get('receipt_hash'))[:16]}...`")
            title, body = format_event_notification("TriBody 收到协作回执", lines)
            messages.append(
                OutboundMessage(
                    title=title,
                    content=body,
                    level="info",
                    card_template="blue",
                )
            )

        # 3. 新的待人类拍板决策
        for dec in state.get("decisions") or []:
            dec_id = str(dec.get("decision_id") or "")
            if not dec_id or dec.get("status") != "pending":
                continue
            event_key = f"decision:{dec_id}"
            if self.storage.has_event(event_key):
                continue

            self.storage.mark_event(event_key, category="decision")
            options = dec.get("options") or []
            recommended = dec.get("recommended")
            lines = [
                f"- 决策 ID：`{dec_id}`",
                f"- 问题：**{dec.get('question', '')}**",
            ]
            if options:
                opt_lines = []
                for idx, opt in enumerate(options, start=1):
                    mark = "（推荐）" if recommended and opt == recommended else ""
                    opt_lines.append(f"  {idx}. {opt}{mark}")
                lines.append("- 候选项：\n" + "\n".join(opt_lines))
            title, body = format_event_notification(
                "TriBody 等待你拍板决策",
                lines,
                footer=f"在飞书回复 `/拍板 {dec_id} 1` 或直接告诉我你的选择",
            )
            messages.append(
                OutboundMessage(
                    title=title,
                    content=body,
                    level="warning",
                    card_template="orange",
                )
            )

        # 4. 额度低阈值预警（每个重置周期仅告警一次）
        quotas = state.get("quotas") or {}
        today_str = current_time.strftime("%Y-%m-%d")
        for role in ("hub", "executor", "advisor"):
            q = quotas.get(role) or {}
            rem = q.get("remaining_pct")
            if rem is None:
                continue
            try:
                rem_val = float(rem)
            except (TypeError, ValueError):
                continue
            if rem_val <= self.config.quota_alert_threshold:
                reset_tag = str(q.get("resets_at") or today_str)
                event_key = f"quota:{role}:{reset_tag}"
                if self.storage.has_event(event_key):
                    continue
                self.storage.mark_event(event_key, category="quota_alert")
                lines = [
                    f"- 角色：**{ROLE_LABELS[role]}**",
                    f"- 剩余额度：**{rem_val:.1f}%**（已低于阈值 {self.config.quota_alert_threshold:.0f}%）",
                ]
                if q.get("resets_at"):
                    lines.append(f"- 预计重置时间：{str(q.get('resets_at'))[:16].replace('T', ' ')}")
                title, body = format_event_notification(
                    f"TriBody 额度预警：{ROLE_LABELS[role]}",
                    lines,
                    footer="建议留意路由降级或暂停低优先级任务",
                )
                messages.append(
                    OutboundMessage(
                        title=title,
                        content=body,
                        level="alert",
                        card_template="red",
                    )
                )

        # 5. 每日定时成果日报
        daily_msg = self._check_daily_report(state, current_time)
        if daily_msg is not None:
            messages.append(daily_msg)

        return messages

    def broadcast(self, message: OutboundMessage) -> dict[str, bool]:
        """向所有已启用的通道发送消息。"""
        results: dict[str, bool] = {}
        for ch in self.channels:
            if not ch.enabled:
                continue
            try:
                results[ch.name] = ch.send_report(message)
            except Exception as exc:
                logger.warning("通道 %s 广播失败：%s", ch.name, exc)
                results[ch.name] = False
        return results

    def send_manual_report(self, dry_run: bool = False) -> OutboundMessage:
        """手动拉取实时状态并生成一份成果汇总（可选直接推送至所有已启用通道）。"""
        state = self.tribody_client.get_state()
        try:
            tokens = self.tribody_client.get_tokens(days=7)
        except TriBodyUnavailableError:
            tokens = None
        today_str = dt.datetime.now().strftime("%Y-%m-%d")
        body = format_daily_report(state, tokens=tokens, date_str=today_str)
        msg = OutboundMessage(
            title=f"TriBody 成果汇报（{today_str}）",
            content=body,
            level="info",
            card_template="indigo",
        )
        if not dry_run:
            self.broadcast(msg)
        return msg

    def run_forever(self, stop_event: threading.Event) -> None:
        """后台循环执行状态监听与播报。"""
        logger.info(
            "TriBody 监听引擎已启动（轮询间隔 %ds，额度阈值 %.0f%%，每日日报 %s）",
            self.config.poll_interval_seconds,
            self.config.quota_alert_threshold,
            self.config.daily_report_time or "已关闭",
        )
        while not stop_event.is_set():
            try:
                events = self.poll_once()
                for msg in events:
                    self.broadcast(msg)
            except Exception:
                logger.exception("TriBody 监听轮询发生未预期异常")
            stop_event.wait(self.config.poll_interval_seconds)
