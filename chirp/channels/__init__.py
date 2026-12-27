"""消息通道适配器包（飞书、微信推送及后续可扩展平台）。"""

from __future__ import annotations

from .base import BaseChannel, OutboundMessage
from .feishu import FeishuChannel
from .wechat_push import WeChatPushChannel

__all__ = ["BaseChannel", "OutboundMessage", "FeishuChannel", "WeChatPushChannel"]
