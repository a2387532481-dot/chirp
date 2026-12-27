"""定时提醒与定时群发调度引擎（基于 SQLite 持久化，重启不丢失）。"""

from __future__ import annotations

import datetime as dt
import logging
import threading
from typing import Any

from .channels.base import OutboundMessage
from .storage import BotStorage

logger = logging.getLogger(__name__)


def parse_local_datetime(raw: str) -> dt.datetime | None:
    """解析常见本地时间字符串（YYYY-MM-DD HH:MM / YYYY-MM-DD HH:MM:SS / ISO 格式）。"""
    text = raw.strip().replace("T", " ").rstrip("Z")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def normalize_daily_rule(raw_hhmm: str) -> str:
    """规范化每日循环时间（如 '9:5' -> 'daily:09:05'）。"""
    cleaned = raw_hhmm.strip().lower().removeprefix("daily:").strip()
    parts = cleaned.split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        raise ValueError("每日循环时间格式应为 HH:MM（例如 09:00 或 21:30）。")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("小时需在 0-23 之间，分钟需在 0-59 之间。")
    return f"daily:{hour:02d}:{minute:02d}"


class ReminderScheduler:
    """后台定时检查到期提醒与每日定时群发任务。"""

    def __init__(
        self,
        storage: BotStorage,
        feishu_channel: Any | None = None,
        wechat_channel: Any | None = None,
    ) -> None:
        self.storage = storage
        self.feishu_channel = feishu_channel
        self.wechat_channel = wechat_channel

    def tick(self, now: dt.datetime | None = None) -> list[dict[str, Any]]:
        """执行单次到期扫描与触发，返回本轮触发的提醒记录列表。"""
        current = now or dt.datetime.now()
        today_str = current.strftime("%Y-%m-%d")
        now_hhmm = current.strftime("%H:%M")
        fired: list[dict[str, Any]] = []

        for item in self.storage.list_reminders(active_only=True, limit=100):
            rem_id = int(item["id"])
            repeat_rule = str(item.get("repeat_rule") or "")
            trigger_at = str(item.get("trigger_at") or "")
            last_fired = str(item.get("last_fired_at") or "")

            should_fire = False
            is_one_shot = False
            fired_marker = current.strftime("%Y-%m-%d %H:%M:%S")

            if repeat_rule.startswith("daily:"):
                target_hhmm = repeat_rule.split(":", 1)[1]
                if now_hhmm >= target_hhmm and last_fired != today_str:
                    should_fire = True
                    fired_marker = today_str
            elif trigger_at:
                dt_obj = parse_local_datetime(trigger_at)
                if dt_obj is not None and current >= dt_obj:
                    should_fire = True
                    is_one_shot = True

            if not should_fire:
                continue

            self._dispatch_reminder(item)
            self.storage.mark_reminder_fired(rem_id, fired_marker, deactivate=is_one_shot)
            fired.append(item)

        return fired

    def _dispatch_reminder(self, item: dict[str, Any]) -> None:
        target_type = str(item.get("target_type") or "open_id")
        target_id = str(item.get("target_id") or "")
        repeat_rule = str(item.get("repeat_rule") or "")
        content = str(item.get("content") or "")
        rem_id = item.get("id")

        kind_label = f"每日定时（{repeat_rule.removeprefix('daily:')}）" if repeat_rule else "定时提醒"
        body = f"⏰ **{kind_label}**\n\n{content}\n\n> 提醒编号：`#{rem_id}`"
        msg = OutboundMessage(
            title="小鸡 · 定时提醒",
            content=body,
            level="info",
            card_template="indigo" if repeat_rule else "orange",
        )

        if self.feishu_channel is not None and getattr(self.feishu_channel, "enabled", False) and target_id:
            try:
                self.feishu_channel.send_to_target(target_type, target_id, msg)
            except Exception as exc:
                logger.warning("飞书定时提醒推送失败（#%s）：%s", rem_id, exc)

        # 个人私聊提醒同时抄送微信（若已配置微信推送）
        if (
            target_type == "open_id"
            and self.wechat_channel is not None
            and getattr(self.wechat_channel, "enabled", False)
        ):
            try:
                self.wechat_channel.send_report(msg)
            except Exception as exc:
                logger.warning("微信定时提醒抄送失败（#%s）：%s", rem_id, exc)

    def run_forever(self, stop_event: threading.Event, interval_seconds: int = 10) -> None:
        logger.info("定时提醒与定时群发调度器已启动（检查间隔 %ds）", interval_seconds)
        while not stop_event.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("定时提醒调度检查异常")
            stop_event.wait(max(3, interval_seconds))
