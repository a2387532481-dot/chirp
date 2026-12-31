"""群聊免 @ 智能插话决策器（三档模式 + 防刷屏冷却 + 连续对话追踪 + 极速快脑判别）。"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

VALID_GROUP_MODES = {"smart", "active", "mention_only"}

GROUP_MODE_LABELS: dict[str, str] = {
    "smart": "智能群友（默认 · 免 @ 懂分寸自然插话）",
    "active": "活跃陪聊（免 @ 高频接茬）",
    "mention_only": "仅艾特响应（安静潜水）",
}

GROUP_MODE_ALIASES: dict[str, str] = {
    "smart": "smart",
    "智能": "smart",
    "适度": "smart",
    "正常": "smart",
    "默认": "smart",
    "群友": "smart",
    "active": "active",
    "活跃": "active",
    "自由": "active",
    "陪聊": "active",
    "话痨": "active",
    "mention_only": "mention_only",
    "mention": "mention_only",
    "仅艾特": "mention_only",
    "只艾特": "mention_only",
    "安静": "mention_only",
    "闭嘴": "mention_only",
    "静音": "mention_only",
}

# 纯敷衍/水词集合：没人点名时一律不主动打断
_FILLER_TEXTS = {
    "1",
    "+1",
    "ok",
    "okay",
    "收到",
    "好的",
    "好",
    "好滴",
    "好哒",
    "嗯",
    "嗯嗯",
    "哦",
    "哦哦",
    "行",
    "行吧",
    "可以",
    "明白",
    "了解",
    "知道了",
    "谢谢",
    "感谢",
    "辛苦",
    "辛苦了",
    "哈哈",
    "哈哈哈",
    "哈哈哈哈",
    "233",
    "666",
    "牛",
    "赞",
    "棒",
    "👍",
    "👌",
}

# 无模型或降级时的本地启发式触发线索（求助、提问、讨论、求助推荐、明显吐槽）
_ENGAGE_HINTS = (
    "?",
    "？",
    "怎么",
    "为啥",
    "为什么",
    "有没有",
    "谁知道",
    "推荐",
    "吃什么",
    "吃啥",
    "帮我",
    "求",
    "怎么办",
    "怎么看",
    "觉得呢",
    "靠谱吗",
    "咋办",
    "离谱",
    "崩溃",
    "救命",
    "太难了",
    "笑死",
    "真的假的",
)

# 口语切模式快速识别（需点名小鸡）
_QUIET_PHRASES = ("安静点", "先闭嘴", "别说话", "先别插话", "潜水吧", "安静一会")
_ACTIVE_PHRASES = ("活跃点", "多聊点", "随便插话", "出来聊天", "多说点")
_SMART_PHRASES = ("恢复正常", "智能模式", "适度插话")

# 飞书内置常用表情 emoji_type（用于静默点赞/吃瓜/笑哭）
VALID_FEISHU_EMOJIS = {
    "THUMBSUP",
    "OK",
    "LAUGH",
    "CHUCKLE",
    "JIAYI",
    "APPLAUSE",
    "SMILE",
    "MUSCLE",
    "HEART",
    "SLIGHTSMILE",
    "FACEPALM",
    "AWESOME",
}


def resolve_group_mode(raw: str) -> str | None:
    return GROUP_MODE_ALIASES.get((raw or "").strip().lower())


def detect_natural_mode_switch(text: str, bot_name: str = "小鸡") -> str | None:
    """识别群友直接对小鸡说的口语切档指令（如“小鸡先闭嘴” / “小鸡活跃点”）。"""
    clean = (text or "").strip()
    if not clean or len(clean) > 30:
        return None
    low = clean.lower()
    called = (bot_name and bot_name.lower() in low) or ("小鸡" in low) or ("chirp" in low)
    if not called:
        return None
    if any(p in clean for p in _QUIET_PHRASES):
        return "mention_only"
    if any(p in clean for p in _ACTIVE_PHRASES):
        return "active"
    if any(p in clean for p in _SMART_PHRASES):
        return "smart"
    return None


@dataclass
class GroupDecision:
    action: str  # "reply" | "react" | "ignore"
    reason: str = ""
    emoji: str = ""
    proactive: bool = False  # True 表示非显式点名/艾特的主动插话


class GroupChatDecider:
    """群聊免 @ 参与决策引擎（防刷屏 + 上下文感知 + 轻量快脑判别）。"""

    def __init__(
        self,
        *,
        default_mode: str = "smart",
        smart_cooldown_seconds: int = 90,
        active_cooldown_seconds: int = 15,
        followup_window_seconds: int = 75,
        llm_judge: Callable[[str, str, list[dict[str, Any]], str], dict[str, Any] | None] | None = None,
    ) -> None:
        self.default_mode = default_mode if default_mode in VALID_GROUP_MODES else "smart"
        self.smart_cooldown_seconds = max(5, int(smart_cooldown_seconds))
        self.active_cooldown_seconds = max(3, int(active_cooldown_seconds))
        self.followup_window_seconds = max(10, int(followup_window_seconds))
        self._llm_judge = llm_judge
        self._lock = threading.Lock()
        self._last_bot_reply_ts: dict[str, float] = {}
        self._last_proactive_ts: dict[str, float] = {}
        self._consecutive_proactive: dict[str, int] = {}

    def record_bot_reply(self, chat_id: str, *, proactive: bool = False, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._last_bot_reply_ts[chat_id] = ts
            if proactive:
                self._last_proactive_ts[chat_id] = ts
                self._consecutive_proactive[chat_id] = self._consecutive_proactive.get(chat_id, 0) + 1
            else:
                self._consecutive_proactive[chat_id] = 0

    def _is_called_by_name(self, text: str, bot_name: str) -> bool:
        low = (text or "").lower()
        candidates = ["小鸡", "chirp"]
        bn = (bot_name or "").strip().lower()
        if bn and bn not in candidates:
            candidates.append(bn)
        return any(c in low for c in candidates)

    def _heuristic_decide(self, text: str, *, mode: str, in_followup: bool) -> GroupDecision:
        clean = (text or "").strip()
        if mode == "active":
            if len(clean) >= 2:
                return GroupDecision(action="reply", reason="active_mode", proactive=True)
            return GroupDecision(action="ignore", reason="too_short")

        if in_followup and len(clean) >= 2:
            return GroupDecision(action="reply", reason="followup_window", proactive=True)

        if any(h in clean for h in _ENGAGE_HINTS) and len(clean) >= 4:
            return GroupDecision(action="reply", reason="heuristic_engage", proactive=True)

        if any(k in clean for k in ("搞定了", "上线了", "中奖", "太牛", "完美", "拿下了", "通过了")):
            return GroupDecision(action="react", reason="celebrate_react", emoji="THUMBSUP", proactive=True)

        return GroupDecision(action="ignore", reason="heuristic_quiet")

    def decide(
        self,
        *,
        chat_id: str,
        text: str,
        sender_name: str = "",
        mode: str | None = None,
        bot_name: str = "小鸡",
        is_mentioned: bool = False,
        is_reply_to_bot: bool = False,
        mentioned_others_only: bool = False,
        recent_messages: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> GroupDecision:
        clean = (text or "").strip()
        effective_mode = mode if mode in VALID_GROUP_MODES else self.default_mode
        ts = time.monotonic() if now is None else now

        # 1. 显式点名必回通道（不受冷却限制）
        if is_mentioned:
            return GroupDecision(action="reply", reason="mentioned", proactive=False)
        if is_reply_to_bot:
            return GroupDecision(action="reply", reason="reply_to_bot", proactive=False)

        if effective_mode == "mention_only":
            return GroupDecision(action="ignore", reason="mention_only")

        if not clean:
            return GroupDecision(action="ignore", reason="empty")

        # 叫名字直接必回（无需 @）
        if self._is_called_by_name(clean, bot_name):
            return GroupDecision(action="reply", reason="called_by_name", proactive=False)

        # 未点名时，@了别的真人的私事不抢话
        if mentioned_others_only:
            return GroupDecision(action="ignore", reason="mentioned_other_human")

        # 过滤纯水词 / 单字敷衍
        low_clean = clean.lower().strip("！!。.～~ ")
        if len(low_clean) < 2 or low_clean in _FILLER_TEXTS:
            return GroupDecision(action="ignore", reason="filler")

        with self._lock:
            last_reply = self._last_bot_reply_ts.get(chat_id, 0.0)
            last_proactive = self._last_proactive_ts.get(chat_id, 0.0)
            consec_proactive = self._consecutive_proactive.get(chat_id, 0)

        in_followup = bool(last_reply > 0 and (ts - last_reply) <= self.followup_window_seconds)

        # 2. 防刷屏冷却保护（连续对话窗口内若刚直接聊过可放宽，否则按模式冷却）
        cooldown = self.active_cooldown_seconds if effective_mode == "active" else self.smart_cooldown_seconds
        if effective_mode == "smart" and consec_proactive >= 2:
            # 连续主动插嘴 2 次后没人点名小鸡，自动拉长冷却 2 倍避免惹人烦
            cooldown = max(cooldown * 2, 180)
            in_followup = False

        if not in_followup and last_proactive > 0 and (ts - last_proactive) < cooldown:
            return GroupDecision(action="ignore", reason="cooldown")

        # 3. 优先走超轻量快脑判别器（仅消耗极少 Token，判断是否值得自然搭话）
        if self._llm_judge is not None:
            try:
                verdict = self._llm_judge(
                    clean,
                    sender_name,
                    recent_messages or [],
                    effective_mode,
                )
                if isinstance(verdict, dict):
                    act = str(verdict.get("action") or "ignore").strip().lower()
                    emoji = str(verdict.get("emoji") or "").strip().upper()
                    reason = str(verdict.get("reason") or "llm_judge").strip()
                    if act == "reply":
                        return GroupDecision(action="reply", reason=reason, proactive=True)
                    if act == "react":
                        if emoji not in VALID_FEISHU_EMOJIS:
                            emoji = "THUMBSUP"
                        return GroupDecision(action="react", reason=reason, emoji=emoji, proactive=True)
                    return GroupDecision(action="ignore", reason=reason)
            except Exception as exc:
                logger.debug("群聊快脑判别异常，回退本地启发式：%s", exc)

        # 4. 启发式兜底
        return self._heuristic_decide(clean, mode=effective_mode, in_followup=in_followup)


def parse_judge_json(raw_text: str) -> dict[str, Any] | None:
    """稳健提取快脑判别器返回的 JSON（兼容 markdown 代码块包裹）。"""
    text = (raw_text or "").strip()
    if not text:
        return None
    if "```" in text:
        parts = text.split("```")
        for p in parts:
            s = p.strip()
            if s.startswith("json"):
                s = s[4:].strip()
            if s.startswith("{") and s.endswith("}"):
                text = s
                break
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None
