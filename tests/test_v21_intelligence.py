"""Chirp v2.1.0 智商与活人感全链路单测：双层去 AI 味 Skill、快慢双脑、动态工具裁剪、混合向量 RAG、群聊真名与原生文本回复。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from chirp.channels.base import IncomingMessage
from chirp.channels.feishu import FeishuChannel
from chirp.config import PROJECT_ROOT, BotConfig
from chirp.knowledge_rag import KnowledgeRAG
from chirp.llm_brain import LLMBrain, select_tools_for_turn, should_use_reasoning_model
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.skills_engine import SkillsEngine
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient


class FakeFeishuFileOnly:
    enabled = True

    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def download_message_file(self, message_id: str, file_key: str) -> bytes:
        return self.payload


class TestV21Intelligence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = BotStorage(Path(self.tmp.name) / "chirp.db")
        self.addCleanup(self.storage.close)
        self.config = BotConfig(
            primary_provider="deepseek",
            fallback_providers=["qwen", "gemini"],
            vision_provider="qwen",
            default_style="concise",
            deepseek_api_key="sk-ds-test",
            deepseek_api_base="https://api.deepseek.local/v1",
            deepseek_model="deepseek-chat",
            deepseek_reasoning_model="deepseek-reasoner",
            qwen_api_key="sk-qwen-test",
            qwen_api_base="https://dashscope.local/compatible-mode/v1",
            qwen_model="qwen-plus",
            qwen_reasoning_model="qwen-max",
            qwen_vl_model="qwen-vl-max",
            qwen_embedding_model="text-embedding-v3",
            qwen_enable_search=True,
            enable_smart_routing=True,
            auto_memory_extract=True,
            auto_rag_enabled=True,
            feishu_plain_text_chat=True,
            skills_dir=PROJECT_ROOT / "skills",
            data_dir=Path(self.tmp.name),
            memory_vault_dir=Path(self.tmp.name),
        )

    def test_always_on_natural_voice_skill_does_not_crowd_triggered_skills(self) -> None:
        engine = SkillsEngine(PROJECT_ROOT / "skills", self.storage)
        names = {s.name for s in engine.list_skills()}
        self.assertIn("natural-voice", names)
        self.assertIn("anti-cliche", names)

        # 普通聊天也会常驻注入 natural-voice
        casual = engine.match_for_input("今晚吃点什么好")
        self.assertEqual([s.name for s in casual], ["natural-voice"])

        # 触发词命中时，常驻技能不挤占按需技能名额
        combo = engine.match_for_input("帮我拆解一下这个竞品并去AI味精修文案")
        combo_names = [s.name for s in combo]
        self.assertIn("natural-voice", combo_names)
        self.assertIn("competitor-teardown", combo_names)
        self.assertIn("anti-cliche", combo_names)

    def test_dynamic_tool_pruning_and_smart_reasoning_routing(self) -> None:
        # 闲聊仅挂载 3 个核心工具，而不是 31 个
        casual_tools = select_tools_for_turn("周末去哪散步比较好？")
        self.assertEqual(len(casual_tools), 3)

        # 群发 + 暂存文件场景精准挂载对应分组
        group_file_tools = select_tools_for_turn(
            "把这个文件总结完发到群里", has_staged_media=True, chat_type="group"
        )
        tool_names = {t["name"] for t in group_file_tools}
        self.assertIn("read_last_uploaded_file", tool_names)
        self.assertIn("send_feishu_group_message", tool_names)
        self.assertNotIn("get_tribody_status", tool_names)
        self.assertLessEqual(len(group_file_tools), 14)

        # 复杂度分流判断
        self.assertFalse(should_use_reasoning_model("在吗"))
        self.assertFalse(should_use_reasoning_model("10分钟后提醒我喝水"))
        self.assertTrue(should_use_reasoning_model("帮我深度分析一下这两个运营方案的优缺点和风险"))

    def test_fast_slow_brain_routing_and_reasoning_fallback(self) -> None:
        requested_models: list[str] = []
        requested_tool_counts: list[int] = []

        def openai_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            model = str(body.get("model") or "")
            requested_models.append(model)
            requested_tool_counts.append(len(body.get("tools") or []))
            if model == "deepseek-reasoner" and "触发降级" in str(body["messages"][-1]["content"]):
                return httpx.Response(503, json={"error": "reasoner busy"})
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": f"由 {model} 回复完成。"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                },
            )

        oai_http = httpx.Client(transport=httpx.MockTransport(openai_handler))
        self.addCleanup(oai_http.close)
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            openai_http_client=oai_http,
        )

        # 1. 简单问题走快脑 deepseek-chat，仅挂 3 个核心工具
        r1 = brain.chat("s_route", "今天心情不错")
        self.assertIn("deepseek-chat", r1)
        self.assertEqual(requested_models[-1], "deepseek-chat")
        self.assertEqual(requested_tool_counts[-1], 3)

        # 2. 复杂分析问题自动切慢脑 deepseek-reasoner
        r2 = brain.chat("s_route", "帮我深度分析这两个增长策略的取舍与潜在风险")
        self.assertIn("deepseek-reasoner", r2)
        self.assertEqual(requested_models[-1], "deepseek-reasoner")

        # 3. 慢脑不可用时自动无缝降级回快脑
        r3 = brain.chat("s_route", "帮我深度分析一下触发降级场景的方案对比")
        self.assertIn("deepseek-chat", r3)
        self.assertEqual(requested_models[-2:], ["deepseek-reasoner", "deepseek-chat"])

    def test_hybrid_vector_rag_auto_retrieve_and_schema_migration(self) -> None:
        # 1. 验证老库缺失 embedding 列时自动无损迁移
        legacy_db = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.execute(
            """
            CREATE TABLE knowledge_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                source_id TEXT NOT NULL,
                title TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = BotStorage(legacy_db)
        self.addCleanup(migrated.close)
        cols = {
            r["name"]
            for r in migrated._conn.execute("PRAGMA table_info(knowledge_chunks)").fetchall()
        }
        self.assertIn("embedding", cols)

        # 2. 模拟语义向量（用不同字面词验证向量召回：文档写“下单漏斗”，提问用“转化率下滑”）
        def fake_embedder(texts: list[str]) -> list[list[float]]:
            vecs: list[list[float]] = []
            for t in texts:
                if any(k in t for k in ("转化率", "下单漏斗", "留存")):
                    vecs.append([0.95, 0.30, 0.05])
                else:
                    vecs.append([0.05, 0.10, 0.99])
            return vecs

        rag = KnowledgeRAG(self.storage, embedder=fake_embedder)
        rag.index_bookmark(1, "运营", "详情页首屏卖点不清晰会导致下单漏斗明显折损")
        rag.index_bookmark(2, "行政", "周五下午三点在三楼会议室领月饼")

        hits = rag.auto_retrieve("最近商品转化率下滑怎么排查？", top_k=2)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["mode"], "hybrid")
        self.assertIn("下单漏斗", hits[0]["content"])

    def test_feishu_plain_text_chat_group_real_name_and_context_injection(self) -> None:
        # 1. 路由层：日常聊天 as_card=False，结构化指令 as_card=True
        captured_system: list[str] = []

        def openai_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_system.append(str(body["messages"][0]["content"]))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "我觉得小王刚说的方案二更稳妥。"}}]},
            )

        oai_http = httpx.Client(transport=httpx.MockTransport(openai_handler))
        self.addCleanup(oai_http.close)

        # 写入真实群友姓名缓存与近期群聊记录
        self.storage.upsert_known_user("ou_wang_001", "王明")
        self.storage.append_group_message("oc_team_1", "王明", "我建议方案二，上线周期短一半")

        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            openai_http_client=oai_http,
        )
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
        )

        chat_reply = router.handle_incoming(
            IncomingMessage(
                session_id="feishu:oc_team_1",
                text="上面大家聊的你怎么看",
                sender_id="ou_wang_001",
                sender_name="王明",
                chat_id="oc_team_1",
                chat_type="group",
                channel="feishu",
            )
        )
        self.assertFalse(chat_reply.as_card)
        self.assertIn("王明", captured_system[-1])
        self.assertIn("上线周期短一半", captured_system[-1])
        self.assertIn("自然真人表达", captured_system[-1])

        help_reply = router.handle_incoming(IncomingMessage(session_id="feishu:oc_team_1", text="/帮助", channel="feishu"))
        self.assertTrue(help_reply.as_card)

        # 2. 飞书通道：as_card=False 走 _reply_text，真名解析替换 成员-xxxx
        fs = FeishuChannel(self.config, self.storage)
        self.addCleanup(fs.stop)
        self.assertEqual(fs._resolve_sender_name("oc_team_1", "ou_wang_001"), "王明")

        text_replies: list[tuple[str, str]] = []
        card_replies: list[tuple[str, str]] = []
        fs._reply_text = lambda mid, txt: text_replies.append((mid, txt))  # type: ignore
        fs._reply_card = lambda mid, title, *a, **kw: card_replies.append((mid, title))  # type: ignore
        fs._on_message = router.handle_incoming

        fs._process_incoming_async(
            "om_msg_1",
            IncomingMessage(session_id="feishu:ou_me", text="今天天气不错呀", channel="feishu"),
        )
        fs._process_incoming_async(
            "om_msg_2",
            IncomingMessage(session_id="feishu:ou_me", text="/帮助", channel="feishu"),
        )
        self.assertEqual(len(text_replies), 1)
        self.assertEqual(text_replies[0][0], "om_msg_1")
        self.assertEqual(len(card_replies), 1)
        self.assertEqual(card_replies[0][0], "om_msg_2")

    def test_doc_command_persists_context_and_qwen_search_priority(self) -> None:
        captured_urls: list[str] = []
        captured_payloads: list[dict[str, Any]] = []

        def openai_handler(request: httpx.Request) -> httpx.Response:
            captured_urls.append(str(request.url))
            body = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(body)
            if body.get("enable_search"):
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"role": "assistant", "content": "1. 最新快讯：百炼原生联网返回准确事实。"}}]},
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "文档核心结论：Q4 预算为 120 万，聚焦投放转化。"}}]},
            )

        oai_http = httpx.Client(transport=httpx.MockTransport(openai_handler))
        self.addCleanup(oai_http.close)
        fake_fs = FakeFeishuFileOnly(b"Q4 budget is 120w, focus on conversion.")
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=fake_fs,
            openai_http_client=oai_http,
        )
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
            feishu_channel=fake_fs,
        )

        self.storage.set_kv(
            "last_file_msg:feishu:ou_1",
            json.dumps({"message_id": "om_f1", "file_key": "fk_1", "file_name": "budget.txt"}),
        )
        router.handle_incoming(IncomingMessage(session_id="feishu:ou_1", text="/读文件", channel="feishu"))
        # 验证 /读文件 结果已写入会话历史，下一句追问不再失忆
        hist = self.storage.get_history("feishu:ou_1", limit=10)
        self.assertEqual(len(hist), 2)
        self.assertIn("120 万", hist[-1]["content"])

        # 验证联网搜索工具在配置千问时优先启用 enable_search=True
        out, had_err = brain._execute_tool_with_status("web_search", {"query": "2026 AI 行业动态"}, session_id="feishu:ou_1")
        self.assertFalse(had_err)
        self.assertIn("qwen_search", out)
        self.assertTrue(any(p.get("enable_search") is True for p in captured_payloads))


if __name__ == "__main__":
    unittest.main()
