"""v0.3.0 新功能全链路单测：私聊代发群消息、定时提醒/定时群发、联网与网页速读、群聊爬楼总结。"""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from chirp.channels.base import IncomingMessage, OutboundMessage
from chirp.channels.feishu import FeishuChannel, is_feishu_share_text, parse_feishu_text_and_mentions
from chirp.config import BotConfig
from chirp.gemini_client import GeminiClientWrapper
from chirp.llm_brain import LLMBrain
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.scheduler import ReminderScheduler, normalize_daily_rule
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient
from chirp.web_tools import (
    fetch_webpage,
    parse_bing_html,
    parse_duckduckgo_html,
    validate_public_http_url,
    web_search,
)


class FakeFeishuChannel:
    """模拟飞书通道用于验证群列表、私聊代发群消息与定向定时提醒。"""

    enabled = True

    def __init__(self, groups: list[dict[str, str]]) -> None:
        self._groups = groups
        self.sent_group_msgs: list[dict[str, Any]] = []
        self.sent_targets: list[tuple[str, str, OutboundMessage]] = []
        self.forwarded_msgs: list[tuple[str, str]] = []

    def list_groups(self) -> list[dict[str, str]]:
        return list(self._groups)

    def resolve_group(self, query: str) -> dict[str, str]:
        q = query.strip()
        if not q and len(self._groups) >= 1:
            return self._groups[0]
        if q.isdigit():
            return self._groups[int(q) - 1]
        for g in self._groups:
            if q.lower() in g["name"].lower() or g["chat_id"] == q:
                return g
        raise ValueError(f"未找到群：{q}")

    def send_group_message(
        self,
        chat_id: str,
        content: str,
        *,
        as_card: bool = False,
        title: str = "通知",
        card_template: str = "blue",
        at_all: bool = False,
        at_users: list[str] | None = None,
    ) -> dict[str, Any]:
        self.sent_group_msgs.append(
            {
                "chat_id": chat_id,
                "content": content,
                "as_card": as_card,
                "title": title,
                "at_all": at_all,
                "at_users": at_users or [],
            }
        )
        return {"ok": True}

    def forward_message(self, source_message_id: str, target_chat_id: str) -> dict[str, Any]:
        self.forwarded_msgs.append((source_message_id, target_chat_id))
        return {"ok": True}

    def send_to_target(self, target_type: str, target_id: str, message: OutboundMessage) -> bool:
        self.sent_targets.append((target_type, target_id, message))
        return True


class TestV03Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = BotStorage(Path(self.tmp.name) / "bot.db")
        self.addCleanup(self.storage.close)
        self.config = BotConfig(
            gemini_api_key="test-gemini-key",
            gemini_model="gemini-helium",
            gemini_streaming=False,
            data_dir=Path(self.tmp.name),
            memory_vault_dir=Path(self.tmp.name),
        )
        self.feishu = FakeFeishuChannel(
            [
                {"chat_id": "oc_dev_001", "name": "研发协作群"},
                {"chat_id": "oc_prod_002", "name": "产品讨论群"},
            ]
        )

    def test_private_chat_send_to_group_and_list(self) -> None:
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=self.feishu,
        )
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
            feishu_channel=self.feishu,
        )

        list_reply = router.handle_message("feishu:ou_me", "/群列表")
        self.assertIn("研发协作群", list_reply)
        self.assertIn("产品讨论群", list_reply)

        send_reply = router.handle_message("feishu:ou_me", "/发群 研发 今晚 9 点同步进度")
        self.assertIn("研发协作群", send_reply)
        self.assertEqual(len(self.feishu.sent_group_msgs), 1)
        self.assertEqual(self.feishu.sent_group_msgs[0]["chat_id"], "oc_dev_001")
        self.assertIn("今晚 9 点同步进度", self.feishu.sent_group_msgs[0]["content"])

    def test_reminder_scheduler_one_shot_and_daily(self) -> None:
        self.assertEqual(normalize_daily_rule("9:5"), "daily:09:05")

        r1 = self.storage.add_reminder(
            target_type="open_id",
            target_id="ou_me",
            target_label="私聊提醒",
            content="喝水休息",
            trigger_at="2026-12-24 23:00",
        )
        r2 = self.storage.add_reminder(
            target_type="chat_id",
            target_id="oc_dev_001",
            target_label="群：研发协作群",
            content="早上站会",
            repeat_rule="daily:09:00",
        )

        sched = ReminderScheduler(self.storage, feishu_channel=self.feishu)

        # 未到点不触发
        self.assertEqual(sched.tick(now=dt.datetime(2026, 12, 24, 8, 30)), [])

        # 9:05 触发每日站会
        fired_morning = sched.tick(now=dt.datetime(2026, 12, 24, 9, 5))
        self.assertEqual([f["id"] for f in fired_morning], [r2["id"]])
        # 当天再次 tick 不重复
        self.assertEqual(sched.tick(now=dt.datetime(2026, 12, 24, 9, 30)), [])

        # 23:01 触发一次性喝水提醒并自动停用
        fired_night = sched.tick(now=dt.datetime(2026, 12, 24, 23, 1))
        self.assertEqual([f["id"] for f in fired_night], [r1["id"]])
        active_ids = [r["id"] for r in self.storage.list_reminders(active_only=True)]
        self.assertEqual(active_ids, [r2["id"]])

        # 第二天 9:00 每日循环再次触发
        fired_next_day = sched.tick(now=dt.datetime(2026, 12, 25, 9, 0))
        self.assertEqual([f["id"] for f in fired_next_day], [r2["id"]])

    def test_web_search_parsing_and_ssrf_guard(self) -> None:
        ddg_html = (
            '<div class="result">'
            '<a class="result__a" href="https://example.com/stm32">STM32 DMA 教程</a>'
            '<a class="result__snippet">详细讲解串口 DMA 收发配置。</a>'
            "</div>"
        )
        items = parse_duckduckgo_html(ddg_html, max_results=3)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "STM32 DMA 教程")

        bing_html = (
            '<li class="b_algo"><h2><a href="https://example.org/a">测试标题</a></h2>'
            "<p>测试摘要内容</p></li>"
        )
        bing_items = parse_bing_html(bing_html, max_results=3)
        self.assertEqual(bing_items[0]["url"], "https://example.org/a")

        # SSRF 拦截内网与非法协议
        for bad in ("file:///C:/Windows/win.ini", "http://127.0.0.1:8765/api/state", "http://192.168.1.1/admin"):
            with self.assertRaises(ValueError):
                validate_public_http_url(bad, resolve_dns=False)

        # Mock 网页正文抓取
        def web_handler(request: httpx.Request) -> httpx.Response:
            if "duckduckgo" in str(request.url):
                return httpx.Response(200, text=ddg_html)
            return httpx.Response(
                200,
                text="<html><head><title>示例文章</title></head><body><script>bad()</script><p>核心结论一：自动化测试通过。</p></body></html>",
                headers={"content-type": "text/html; charset=utf-8"},
            )

        client = httpx.Client(transport=httpx.MockTransport(web_handler))
        self.addCleanup(client.close)
        searched = web_search("STM32", http_client=client)
        self.assertEqual(searched[0]["title"], "STM32 DMA 教程")
        page = fetch_webpage("https://example.com/post", http_client=client, resolve_dns=False)
        self.assertEqual(page["title"], "示例文章")
        self.assertIn("核心结论一", page["content"])
        self.assertNotIn("bad()", page["content"])

    def test_group_summary_command_uses_cached_messages(self) -> None:
        self.storage.append_group_message("oc_dev_001", "成员-1001", "大家看下今晚 9 点能不能发 v0.3.0")
        self.storage.append_group_message("oc_dev_001", "成员-2002", "没问题，托盘和定时提醒都测完了")

        class FakeInteractions:
            def create(self, **kwargs):
                assert "v0.3.0" in str(kwargs.get("input", ""))
                return SimpleNamespace(
                    id="inter_sum",
                    output_text="**核心议题**：v0.3.0 发布确认\n**结论**：今晚 9 点发布",
                    steps=[],
                )

        wrapper = GeminiClientWrapper(self.config, v1_client=SimpleNamespace(interactions=FakeInteractions()))
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=self.feishu,
            gemini_client=wrapper,
        )
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
            feishu_channel=self.feishu,
        )

        reply = router.handle_incoming(
            IncomingMessage(
                session_id="feishu:oc_dev_001",
                text="/总结 20",
                sender_id="ou_me",
                chat_id="oc_dev_001",
                chat_type="group",
                channel="feishu",
            )
        )
        self.assertIn("群聊总结", reply.title)
        self.assertIn("今晚 9 点发布", reply.content)

    def test_mention_extraction_known_users_and_llm_retry(self) -> None:
        raw = json.dumps({"text": "@_user_1 帮我发给 @_user_2 快起床"}, ensure_ascii=False)
        mentions = [
            {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "小鸡"},
            {"key": "@_user_2", "id": {"open_id": "ou_lin_123"}, "name": "林晓（晓晓）"},
        ]
        cleaned, users = parse_feishu_text_and_mentions(raw, mentions=mentions, bot_open_id="ou_bot")
        self.assertEqual(cleaned, "帮我发给 @林晓（晓晓） 快起床")
        self.assertEqual(users, [{"open_id": "ou_lin_123", "name": "林晓（晓晓）"}])

        # 存入本地缓存后可直接按模糊姓名解析
        self.storage.upsert_known_user("ou_lin_123", "林晓（晓晓）")
        real_fs = FeishuChannel(self.config, self.storage)
        self.addCleanup(real_fs.stop)
        resolved, missing = real_fs.resolve_users("oc_dev_001", ["林晓", "不存在的人"])
        self.assertEqual(resolved, [{"open_id": "ou_lin_123", "name": "林晓（晓晓）"}])
        self.assertEqual(missing, ["不存在的人"])

        # 模拟首次网络超时，第二次自动重试成功
        attempts = {"n": 0}

        class FlakyInteractions:
            def create(self, **kwargs):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise TimeoutError("The handshake operation timed out")
                return SimpleNamespace(id="inter_retry", output_text="重试后秒回成功", steps=[])

        wrapper = GeminiClientWrapper(self.config, v1_client=SimpleNamespace(interactions=FlakyInteractions()))
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            gemini_client=wrapper,
        )
        ans = brain.chat("retry-test", "hi")
        self.assertEqual(attempts["n"], 2)
        self.assertIn("重试后秒回成功", ans)

    def test_forward_saved_dynamic_to_group(self) -> None:
        self.storage.set_kv(
            "last_forwardable_msg:feishu:ou_me",
            json.dumps({"message_id": "om_dynamic_999", "msg_type": "interactive"}),
        )
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=self.feishu,
        )
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
            feishu_channel=self.feishu,
        )

        # 快捷指令 /转发
        reply = router.handle_incoming(
            IncomingMessage(
                session_id="feishu:ou_me",
                text="/转发 研发",
                sender_id="ou_me",
                channel="feishu",
            )
        )
        self.assertIn("动态转发成功", reply.title)
        self.assertEqual(self.feishu.forwarded_msgs, [("om_dynamic_999", "oc_dev_001")])

        # AI 工具原样转发 + 附言 @指定群友
        tool_out = json.loads(
            brain._execute_tool(
                "forward_last_message_to_group",
                json.dumps({"group_query": "产品", "comment": "大家看下这条动态", "at_users": ["林晓"]}),
                session_id="feishu:ou_me",
                sender_id="ou_me",
            )
        )
        self.assertTrue(tool_out["forward"]["ok"])
        self.assertEqual(self.feishu.forwarded_msgs[-1], ("om_dynamic_999", "oc_prod_002"))
        self.assertEqual(self.feishu.sent_group_msgs[-1]["at_users"], ["林晓"])

        # 校验飞书内部动态/圈子文本分享识别
        self.assertTrue(is_feishu_share_text("陈明(明)的飞书动态 https://applink.feishu.cn/client/moments/detail?id=123"))
        self.assertFalse(is_feishu_share_text("帮我查一下今天的新闻 https://example.com"))


if __name__ == "__main__":
    unittest.main()
