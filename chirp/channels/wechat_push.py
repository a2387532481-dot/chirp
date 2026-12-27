"""微信单向推送通道适配器（同时支持 PushPlus 与 Server酱，零公网配置）。"""

from __future__ import annotations

import logging

import httpx

from ..config import BotConfig
from .base import BaseChannel, OutboundMessage

logger = logging.getLogger(__name__)


class WeChatPushChannel(BaseChannel):
    """通过 PushPlus 或 Server酱 将成果汇报与告警推送至个人微信。"""

    name = "wechat_push"

    def __init__(
        self,
        config: BotConfig,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.config = config
        self._http_client = http_client

    @property
    def enabled(self) -> bool:
        return self.config.wechat_push_ready

    def send_report(self, message: OutboundMessage) -> bool:
        if not self.enabled:
            return False

        any_ok = False
        if self.config.pushplus_token:
            ok = self._send_pushplus(message)
            any_ok = any_ok or ok
        if self.config.serverchan_sendkey:
            ok = self._send_serverchan(message)
            any_ok = any_ok or ok
        return any_ok

    def _post(self, url: str, *, json_body: dict | None = None, data_body: dict | None = None) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.post(url, json=json_body, data=data_body, timeout=15.0)
        with httpx.Client(timeout=15.0) as client:
            return client.post(url, json=json_body, data=data_body)

    def _send_pushplus(self, message: OutboundMessage) -> bool:
        url = "https://www.pushplus.plus/send"
        payload = {
            "token": self.config.pushplus_token,
            "title": message.title[:100],
            "content": message.content,
            "template": "markdown",
        }
        try:
            resp = self._post(url, json_body=payload)
            resp.raise_for_status()
            body = resp.json()
            if body.get("code") == 200:
                logger.info("微信 PushPlus 推送成功：%s", message.title)
                return True
            logger.warning("微信 PushPlus 推送失败：%s", body)
            return False
        except Exception as exc:
            logger.warning("微信 PushPlus 推送异常：%s", exc)
            return False

    def _send_serverchan(self, message: OutboundMessage) -> bool:
        url = f"https://sctapi.ftqq.com/{self.config.serverchan_sendkey}.send"
        payload = {
            "title": message.title[:32],
            "desp": message.content,
        }
        try:
            resp = self._post(url, data_body=payload)
            resp.raise_for_status()
            body = resp.json()
            if body.get("code") == 0:
                logger.info("微信 Server酱 推送成功：%s", message.title)
                return True
            logger.warning("微信 Server酱 推送失败：%s", body)
            return False
        except Exception as exc:
            logger.warning("微信 Server酱 推送异常：%s", exc)
            return False
