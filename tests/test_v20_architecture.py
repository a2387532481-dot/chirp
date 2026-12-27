"""Chirp v2.0.0 核心架构全链路单测：多模型路由与熔断降级（DeepSeek/千问/Gemini）、千问 VL 识图、Skills、长期记忆、RAG、周报与可观测性看板。"""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from chirp.channels.base import IncomingMessage
from chirp.config import PROJECT_ROOT, BotConfig, load_config
from chirp.knowledge_rag import KnowledgeRAG, chunk_text
from chirp.llm_brain import LLMBrain
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.skills_engine import SkillsEngine
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient
from chirp.watcher import TriBodyWatcher


class FakeFeishuV20:
    enabled = True

    def __init__(self, image_bytes: bytes = b"") -> None:
        self.image_bytes = image_bytes

    def download_message_resource(self, message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        return self.image_bytes

    def download_message_file(self, message_id: str, file_key: str) -> bytes:
        return self.image_bytes


class TestV20Architecture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = BotStorage(Path(self.tmp.name) / "chirp.db")
        self.addCleanup(self.storage.close)
        self.skills_dir = PROJECT_ROOT / "skills"
        self.config = BotConfig(
            primary_provider="deepseek",
            fallback_providers=["qwen", "gemini"],
            vision_provider="qwen",
            default_style="concise",
            deepseek_api_key="sk-ds-test",
            deepseek_api_base="https://api.deepseek.local/v1",
            deepseek_model="deepseek-chat",
            qwen_api_key="sk-qwen-test",
            qwen_api_base="https://dashscope.local/compatible-mode/v1",
            qwen_model="qwen-plus",
            qwen_vl_model="qwen-vl-max",
            skills_dir=self.skills_dir,
            data_dir=Path(self.tmp.name),
            memory_vault_dir=Path(self.tmp.name),
        )

    def test_multi_model_failover_deepseek_to_qwen_and_telemetry(self) -> None:
        called_hosts: list[str] = []
        captured_system: list[str] = []

        def openai_handler(request: httpx.Request) -> httpx.Response:
            called_hosts.append(request.url.host)
            body = json.loads(request.content.decode("utf-8"))
            captured_system.append(str(body["messages"][0]["content"]))
            if "deepseek" in request.url.host:
                return httpx.Response(429, json={"error": "rate limit"})
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "结论：已通过千问无缝兜底回复。"}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 35},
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
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
        )

        # 切换风格 + 写入长期记忆，验证自动注入 System Prompt
        r_style = router.handle_message("s1", "/风格 犀利")
        self.assertIn("犀利务实", r_style)
        r_mem = router.handle_message("s1", "/记住 #求职 我正在冲刺 AI 应用运营实习")
        self.assertIn("#1", r_mem)

        ans = router.handle_message("s1", "给我点评一下这个方案")
        self.assertIn("千问无缝兜底", ans)
        self.assertEqual(called_hosts, ["api.deepseek.local", "dashscope.local"])
        self.assertIn("去 AI 味表达红线", captured_system[-1])
        self.assertIn("AI 应用运营实习", captured_system[-1])

        # 验证可观测性看板准确记录降级、Token 与成功率
        stats_reply = router.handle_message("s1", "/统计")
        self.assertIn("qwen", stats_reply)
        self.assertIn("触发 `1` 次", stats_reply)
        self.assertIn("155", stats_reply)  # 120 + 35 tokens

    def test_qwen_vl_vision_domestic_direct(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nfake-screenshot"
        captured_payload: list[dict[str, Any]] = []

        def openai_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_payload.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "截图中报 401 未认证错误，建议核对 API Key。"}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 28},
                },
            )

        oai_http = httpx.Client(transport=httpx.MockTransport(openai_handler))
        self.addCleanup(oai_http.close)
        fake_fs = FakeFeishuV20(image_bytes=png_bytes)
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
            "last_image_msg:feishu:ou_1",
            json.dumps({"message_id": "om_1", "image_key": "ik_1", "resource_type": "image"}),
        )
        reply = router.handle_incoming(IncomingMessage(session_id="feishu:ou_1", text="/看图 解释报错", channel="feishu"))
        self.assertEqual(reply.title, "多模态识图分析")
        self.assertIn("401", reply.content)
        self.assertEqual(captured_payload[0]["model"], "qwen-vl-max")
        user_content = captured_payload[0]["messages"][1]["content"]
        self.assertEqual(user_content[0]["type"], "image_url")
        self.assertTrue(user_content[0]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_skills_engine_loading_toggling_and_matching(self) -> None:
        engine = SkillsEngine(self.skills_dir, self.storage)
        names = {s.name for s in engine.list_skills()}
        self.assertTrue({"anti-cliche", "workplace-comms", "weekly-report", "competitor-teardown", "meeting-minutes"}.issubset(names))

        # 触发词按需命中
        hits = engine.match_for_input("帮我拆解一下这个 AI 产品竞品")
        self.assertTrue(any(s.name == "competitor-teardown" for s in hits))

        # 动态关闭后不再命中且持久化到 SQLite
        engine.set_enabled("competitor-teardown", False)
        engine2 = SkillsEngine(self.skills_dir, self.storage)
        self.assertFalse(engine2.get_skill("competitor-teardown").enabled)  # type: ignore
        hits_after = engine2.match_for_input("帮我拆解一下这个 AI 产品竞品")
        self.assertFalse(any(s.name == "competitor-teardown" for s in hits_after))

    def test_rag_knowledge_base_and_weekly_ops_digest(self) -> None:
        self.assertGreaterEqual(len(chunk_text("段落一。\n\n" + "测试" * 260, chunk_size=200, overlap=30)), 2)

        def openai_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            user_prompt = str(body["messages"][-1]["content"])
            if "个人知识库" in user_prompt:
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"role": "assistant", "content": "根据 [收藏 #1]，转化率提升核心是首屏 3 秒价值主张。"}}]},
                )
            if "行业资讯" in user_prompt:
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"role": "assistant", "content": "**今日核心热点**：AI Agent 技能插件化加速。\n**选题建议**：实测企业内网多模型路由。"}}]},
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "**一、本周核心产出**\n- 完成 CHIRP v2.0 多模型路由上线。"}}]},
            )

        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>AI前线</title>
          <item><title>Agent Skills 成为新范式</title><link>https://example.com/a1</link><description>标准化插件架构</description></item>
          <item><title>Agent Skills 成为新范式</title><link>https://example.com/a1</link><description>重复条目应去重</description></item>
        </channel></rss>"""

        oai_http = httpx.Client(transport=httpx.MockTransport(openai_handler))
        web_http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=rss_xml)))
        self.addCleanup(oai_http.close)
        self.addCleanup(web_http.close)

        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            openai_http_client=oai_http,
            web_http_client=web_http,
        )
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
        )

        # 收藏自动入库 RAG 并通过 /问知识库 召回回答
        router.handle_message("s1", "/收藏 #增长 落地页转化率提升核心在于首屏 3 秒价值主张与社会证明")
        router.handle_message("s1", "/记一下 完成 CHIRP v2.0 多模型路由与千问接入")
        rag_ans = router.handle_message("s1", "/问知识库 怎么提升落地页转化率？")
        self.assertIn("首屏 3 秒价值主张", rag_ans)

        # AI 运营情报早报
        router.handle_message("s1", "/订阅 AI前线 https://example.com/rss.xml")
        brief = router.handle_message("s1", "/早报")
        self.assertIn("选题建议", brief)

        # 一键结构化周报 + 定时周报调度验证
        weekly = router.handle_message("s1", "/周报")
        self.assertIn("本周核心产出", weekly)

        self.config.weekly_report_time = "FRI 18:00"
        watcher = TriBodyWatcher(self.config, self.storage, TriBodyClient(), channels=[], brain=brain)
        fri_evening = dt.datetime(2026, 12, 25, 18, 5)  # 2026-12-25 is Friday
        msg1 = watcher._check_weekly_report(fri_evening)
        self.assertIsNotNone(msg1)
        self.assertIn("本周核心产出", msg1.content)  # type: ignore
        # 同一周不重复发送
        self.assertIsNone(watcher._check_weekly_report(fri_evening))

    def test_config_loads_qwen_and_deepseek_env(self) -> None:
        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text(
            "DEEPSEEK_API_KEY=sk-ds\nQWEN_API_KEY=sk-qw\nGEMINI_PROXY=http://127.0.0.1:7890\n",
            encoding="utf-8",
        )
        cfg = load_config(env_file=env_file, override_env=True)
        self.assertTrue(cfg.deepseek_ready)
        self.assertTrue(cfg.qwen_ready)
        self.assertTrue(cfg.qwen_vl_ready)
        self.assertEqual(cfg.gemini_proxy, "http://127.0.0.1:7890")
        self.assertEqual(cfg.resolve_provider_chain("chat")[:2], ["deepseek", "qwen"])
        self.assertEqual(cfg.resolve_provider_chain("vision")[0], "qwen")


if __name__ == "__main__":
    unittest.main()
