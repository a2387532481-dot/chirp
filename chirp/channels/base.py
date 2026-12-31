"""通道抽象基类与统一入站/出站消息模型。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable

StreamUpdateCallback = Callable[[str, str | None], None]


@dataclass
class IncomingMessage:
    """跨平台统一的入站消息上下文。"""

    session_id: str
    text: str
    sender_id: str = ""
    sender_name: str = ""
    chat_id: str = ""
    chat_type: str = "p2p"  # p2p / group / cli
    channel: str = "local"
    proactive: bool = False  # 群聊免 @ 主动插话标记
    on_stream_update: StreamUpdateCallback | None = None


@dataclass
class RouterReply:
    """路由器返回的结构化回复（as_card=False 时飞书采用原生纯文本回复，像真人聊天）。"""

    content: str
    title: str = "小鸡"
    card_template: str = "blue"
    as_card: bool = True


@dataclass
class OutboundMessage:
    """跨平台统一的主动播报消息结构。"""

    title: str
    content: str
    level: str = "info"  # info / success / warning / alert
    card_template: str = "blue"  # 飞书卡片色板：blue / green / orange / red / indigo / wathet


MessageCallback = Callable[[IncomingMessage], RouterReply]


class BaseChannel(ABC):
    """所有聊天/推送平台通道适配器需实现的统一接口。"""

    name: str = "base"

    @property
    @abstractmethod
    def enabled(self) -> bool:
        """当前通道是否已配置并启用。"""

    @abstractmethod
    def send_report(self, message: OutboundMessage) -> bool:
        """主动发送一条成果汇报或告警消息。"""

    def start(self, on_message: MessageCallback) -> None:
        """启动双向消息监听（单向推送通道无需重写）。"""

    def stop(self) -> None:
        """优雅释放通道资源。"""
