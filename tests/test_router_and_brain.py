"""MessageRouter 快捷指令、群播报绑定、待办、流式 LLMBrain 与飞书/微信通道单测。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from chirp.channels.base import IncomingMessage, OutboundMessage
from chirp.channels.feishu import FeishuChannel, clean_feishu_text, is_bot_mentioned
from chirp.channels.wechat_push import WeChatPushChannel
from chirp.config import BotConfig
from chirp.gemini_client import GeminiClientWrapper
from chirp.llm_brain import LLMBrain
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient


class TestRouterAndBrain(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name) / "memory"
        (self.vault / "projects").mkdir(parents=True)
        (self.vault / "INDEX.md").write_text("# 索引\n- TriBody 监工台\n", encoding="utf-8")

        self.storage = BotStorage(Path(self.tmp.name) / "bot.db")
        self.addCleanup(self.storage.close)
        self.config = BotConfig(
            gemini_api_key="test-gemini-key",
            gemini_model="gemini-helium",
            gemini_thinking_level="medium",
            gemini_streaming=True,
            pushplus_token="pp-token",
            serverchan_sendkey="sc-key",
            memory_vault_dir=self.vault,
            data_dir=Path(self.tmp.name),
        )

        def tribody_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/state":
                return httpx.Response(
                    200,
                    json={
                        "is_demo": False,
                        "quotas": {
                            "hub": {"remaining_pct": 90.0},
                            "executor": {"remaining_pct": 75.0},
                            "advisor": {"remaining_pct": 88.0},
                        },
                        "routing": {"track": "track1", "reason": "额度充足"},
                        "tasks": [
                            {
                                "task_id": "T-01",
                                "title": "开发 TriBody-Bot",
                                "project": "TriBody-Bot",
                                "owner": "hub",
                                "status": "in_progress",
                                "progress": 80,
                            }
                        ],
                        "decisions": [
                            {
                                "decision_id": "D-01",
                                "question": "开启每日 21:30 日报？",
                                "options": ["开启", "关闭"],
                                "recommended": "开启",
                                "status": "pending",
                            }
                        ],
                        "dispatches": [],
                    },
                )
            if request.url.path == "/api/tokens":
                return httpx.Response(
                    200,
                    json={"days": 7, "totals": {"hub": 500, "executor": 1200, "advisor": 300, "total": 2000}},
                )
            if request.url.path == "/api/decisions/resolve":
                body = json.loads(request.content.decode("utf-8"))
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "decision": {
                            "decision_id": body["decision_id"],
                            "question": "开启每日 21:30 日报？",
                            "chosen": body["chosen"],
                            "status": "resolved",
                        },
                    },
                )
            return httpx.Response(404)

        tb_http = httpx.Client(transport=httpx.MockTransport(tribody_handler))
        self.addCleanup(tb_http.close)
        self.tribody = TriBodyClient(http_client=tb_http)
        self.memory = MemoryVaultReader(self.vault)

    def test_shortcuts_notes_and_feishu_mention_filter(self) -> None:
        brain = LLMBrain(self.config, self.storage, self.tribody, self.memory)
        router = MessageRouter(self.config, self.storage, self.tribody, self.memory, brain)

        status_reply = router.handle_message("s1", "/状态")
        self.assertIn("TriBody 监工台概览", status_reply)
        self.assertIn("开发 TriBody-Bot", status_reply)

        dec_reply = router.handle_message("s1", "/拍板 D-01 1")
        self.assertIn("已完成远程决策拍板", dec_reply)
        self.assertIn("开启", dec_reply)

        proj_reply = router.handle_message("s1", "/项目")
        self.assertIn("TriBody 监工台", proj_reply)

        # 待办全流程
        add_reply = router.handle_message("s1", "/记一下 明天下午测试传感器")
        self.assertIn("#1", add_reply)
        list_reply = router.handle_message("s1", "/待办")
        self.assertIn("明天下午测试传感器", list_reply)
        done_reply = router.handle_message("s1", "/完成待办 1")
        self.assertIn("标记为完成", done_reply)

        # 飞书群 @ 精准过滤
        self.assertEqual(clean_feishu_text('{"text": "@_user_1   /状态"}'), "/状态")
        other_mention = [SimpleNamespace(id=SimpleNamespace(open_id="ou_other"))]
        bot_mention = [SimpleNamespace(id=SimpleNamespace(open_id="ou_bot_123"))]
        self.assertFalse(is_bot_mentioned(other_mention, "ou_bot_123"))
        self.assertTrue(is_bot_mentioned(bot_mention, "ou_bot_123"))

    def test_group_report_binding_and_admin_guard(self) -> None:
        self.config.feishu_allowed_open_ids = {"ou_owner"}
        brain = LLMBrain(self.config, self.storage, self.tribody, self.memory)
        router = MessageRouter(self.config, self.storage, self.tribody, self.memory, brain)
        feishu = FeishuChannel(self.config, self.storage)

        # 非管理员无权绑定播报群
        denied = router.handle_incoming(
            IncomingMessage(
                session_id="feishu:oc_group_1",
                text="/绑定播报群",
                sender_id="ou_guest",
                chat_id="oc_group_1",
                chat_type="group",
                channel="feishu",
            )
        )
        self.assertIn("管理员白名单", denied.content)

        # 管理员成功绑定播报群
        ok_bind = router.handle_incoming(
            IncomingMessage(
                session_id="feishu:oc_group_1",
                text="/绑定播报群",
                sender_id="ou_owner",
                chat_id="oc_group_1",
                chat_type="group",
                channel="feishu",
            )
        )
        self.assertIn("播报群绑定成功", ok_bind.title)
        self.assertEqual(feishu._resolve_report_targets(), [("chat_id", "oc_group_1")])

        # 解绑后清空
        ok_unbind = router.handle_incoming(
            IncomingMessage(
                session_id="feishu:oc_group_1",
                text="/解绑播报群",
                sender_id="ou_owner",
                chat_id="oc_group_1",
                chat_type="group",
                channel="feishu",
            )
        )
        self.assertIn("已取消播报", ok_unbind.title)
        self.assertEqual(feishu._resolve_report_targets(), [])

    def test_llm_brain_streaming_and_tool_calling_loop(self) -> None:
        calls: list[dict[str, object]] = []
        stream_events: list[tuple[str, str | None]] = []

        class FakeInteractionsAPI:
            def create(self, **kwargs):
                calls.append(kwargs)
                self_assert_model = kwargs.get("model")
                assert self_assert_model == "gemini-helium"
                assert kwargs.get("generation_config") == {"thinking_level": "medium"}
                assert kwargs.get("stream") is True

                if len(calls) == 1:
                    fc_step = SimpleNamespace(
                        type="function_call",
                        id="call_1",
                        name="get_tribody_status",
                        arguments={},
                    )
                    done_interaction = SimpleNamespace(
                        id="inter_1",
                        output_text="",
                        steps=[fc_step],
                    )
                    return iter(
                        [
                            SimpleNamespace(event_type="interaction.completed", interaction=done_interaction),
                        ]
                    )

                assert kwargs.get("previous_interaction_id") == "inter_1"
                fn_inputs = kwargs.get("input") or []
                assert len(fn_inputs) == 1
                assert fn_inputs[0]["type"] == "function_result"
                assert fn_inputs[0]["call_id"] == "call_1"
                assert "开发 TriBody-Bot" in fn_inputs[0]["result"][0]["text"]
                done_interaction2 = SimpleNamespace(
                    id="inter_2",
                    output_text="目前正在推进「开发 TriBody-Bot」，进度 80%。",
                    steps=[],
                )
                return iter(
                    [
                        SimpleNamespace(
                            event_type="step.delta",
                            delta=SimpleNamespace(type="text", text="目前正在推进"),
                        ),
                        SimpleNamespace(
                            event_type="step.delta",
                            delta=SimpleNamespace(type="text", text="「开发 TriBody-Bot」，进度 80%。"),
                        ),
                        SimpleNamespace(event_type="interaction.completed", interaction=done_interaction2),
                    ]
                )

        fake_v1 = SimpleNamespace(interactions=FakeInteractionsAPI())
        wrapper = GeminiClientWrapper(self.config, v1_client=fake_v1)
        brain = LLMBrain(self.config, self.storage, self.tribody, self.memory, gemini_client=wrapper)
        router = MessageRouter(self.config, self.storage, self.tribody, self.memory, brain)

        reply = router.handle_incoming(
            IncomingMessage(
                session_id="chat-1",
                text="现在三体跑得怎么样？",
                sender_id="ou_owner",
                sender_name="成员-0001",
                chat_type="group",
                channel="feishu",
                on_stream_update=lambda text, hint: stream_events.append((text, hint)),
            )
        )
        self.assertIn("80%", reply.content)
        self.assertTrue(any(hint and "TriBody" in hint for _, hint in stream_events))
        self.assertTrue(any("目前正在推进" in text for text, _ in stream_events))
        self.assertEqual(len(self.storage.get_history("chat-1")), 2)
        self.assertEqual(self.storage.get_kv("gemini_last_interaction_id:chat-1"), "inter_2")

        clear_reply = router.handle_message("chat-1", "/清空")
        self.assertIn("2 条", clear_reply)
        self.assertEqual(self.storage.get_history("chat-1"), [])
        self.assertEqual(self.storage.get_kv("gemini_last_interaction_id:chat-1"), "")

    def test_wechat_push_channel(self) -> None:
        called_urls: list[str] = []

        def push_handler(request: httpx.Request) -> httpx.Response:
            called_urls.append(str(request.url))
            if "pushplus" in str(request.url):
                return httpx.Response(200, json={"code": 200, "msg": "ok"})
            return httpx.Response(200, json={"code": 0, "message": "ok"})

        http = httpx.Client(transport=httpx.MockTransport(push_handler))
        self.addCleanup(http.close)
        ch = WeChatPushChannel(self.config, http_client=http)
        ok = ch.send_report(OutboundMessage(title="成果播报", content="测试内容"))
        self.assertTrue(ok)
        self.assertEqual(len(called_urls), 2)


if __name__ == "__main__":
    unittest.main()
