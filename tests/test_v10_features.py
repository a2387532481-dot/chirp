"""v1.0.0 正式封版新增功能全链路单测：文档速读、收藏夹、RSS 早报、天气、群投票与热重载。"""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from chirp.channels.base import IncomingMessage
from chirp.config import BotConfig
from chirp.doc_reader import extract_document_text
from chirp.gemini_client import GeminiClientWrapper
from chirp.llm_brain import LLMBrain
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.rss_reader import build_rss_digest, parse_feed_xml
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient
from chirp.web_tools import fetch_weather


def _make_sample_docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
        )
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


def _make_sample_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?><sst><si><t>项目名</t></si><si><t>TriBody</t></si></sst>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?><worksheet><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
            "</sheetData></worksheet>",
        )
    return buf.getvalue()


class FakeFeishuV10:
    enabled = True

    def __init__(self, file_bytes: bytes = b"") -> None:
        self.file_bytes = file_bytes
        self.polls: list[dict[str, Any]] = []

    def resolve_group(self, query: str) -> dict[str, str]:
        return {"chat_id": "oc_team_1", "name": "核心群"}

    def download_message_file(self, message_id: str, file_key: str) -> bytes:
        return self.file_bytes

    def send_poll_card(self, chat_id: str, topic: str, options: list[str], creator: str = "") -> dict[str, Any]:
        entry = {"chat_id": chat_id, "topic": topic, "options": options, "creator": creator}
        self.polls.append(entry)
        return {"ok": True, **entry}


class TestV10Features(unittest.TestCase):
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

    def test_document_extractors_docx_xlsx_txt(self) -> None:
        docx_bytes = _make_sample_docx_bytes("这是 v1.0 Word 会议纪要重点。")
        self.assertIn("会议纪要重点", extract_document_text("notes.docx", docx_bytes))

        xlsx_bytes = _make_sample_xlsx_bytes()
        xlsx_text = extract_document_text("plan.xlsx", xlsx_bytes)
        self.assertIn("项目名 | TriBody", xlsx_text)

        txt_text = extract_document_text("demo.csv", "名称,进度\n小鸡,100%".encode("utf-8"))
        self.assertIn("小鸡,100%", txt_text)

        with self.assertRaises(ValueError):
            extract_document_text("archive.exe", b"MZ")

    def test_bookmarks_rss_weather_poll_file_and_reload(self) -> None:
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>AI日报</title>
          <item><title>DeepSeek 新技巧</title><link>https://example.com/ds</link><description>提速指南</description></item>
        </channel></rss>"""
        parsed_rss = parse_feed_xml(rss_xml)
        self.assertEqual(parsed_rss[0]["title"], "DeepSeek 新技巧")

        def web_handler(request: httpx.Request) -> httpx.Response:
            if "wttr.in" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "current_condition": [
                            {"lang_zh": [{"value": "晴"}], "temp_C": "18", "FeelsLikeC": "17", "humidity": "45", "windspeedKmph": "10"}
                        ],
                        "weather": [{"date": "2026-12-25", "mintempC": "10", "maxtempC": "20", "hourly": [{"chanceofrain": "30"}]}],
                    },
                )
            return httpx.Response(200, text=rss_xml)

        class FakeInteractions:
            def create(self, **kwargs):
                prompt = str(kwargs.get("input", ""))
                if "行业资讯" in prompt:
                    return SimpleNamespace(id="inter_brief", output_text="今日热点：DeepSeek 新技巧与提速指南。", steps=[])
                return SimpleNamespace(id="inter_doc", output_text="文档核心要点：v1.0 封版通过。", steps=[])

        web_http = httpx.Client(transport=httpx.MockTransport(web_handler))
        self.addCleanup(web_http.close)

        self.assertIn("18°C", fetch_weather("杭州", http_client=web_http))

        fake_fs = FakeFeishuV10(file_bytes=_make_sample_docx_bytes("v1.0 封版验收单"))
        wrapper = GeminiClientWrapper(self.config, v1_client=SimpleNamespace(interactions=FakeInteractions()))
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=fake_fs,
            gemini_client=wrapper,
            web_http_client=web_http,
        )
        reloaded_flag = {"called": False}

        def fake_reload() -> BotConfig:
            reloaded_flag["called"] = True
            return self.config

        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
            feishu_channel=fake_fs,
            reload_callback=fake_reload,
        )

        # 收藏夹
        r_add = router.handle_message("s1", "/收藏 #灵感 用飞书卡片做周报模板")
        self.assertIn("已收藏", r_add)
        r_search = router.handle_message("s1", "/查收藏 周报")
        self.assertIn("周报模板", r_search)
        r_del = router.handle_message("s1", "/删收藏 1")
        self.assertIn("已删除", r_del)

        # RSS 订阅与早报
        r_sub = router.handle_message("s1", "/订阅 AI源 https://example.com/rss.xml")
        self.assertIn("已添加 RSS 源", r_sub)
        r_brief = router.handle_message("s1", "/早报")
        self.assertIn("DeepSeek 新技巧", r_brief)
        digest = build_rss_digest(self.storage.list_rss_feeds(), http_client=web_http, resolve_dns=False)
        self.assertIn("AI源", digest)

        # 天气、群投票、读文件、热重载
        self.assertIn("晴", router.handle_message("s1", "/天气 杭州"))
        r_poll = router.handle_message("s1", "/投票 周五聚餐 | 火锅 | 烧烤 | 日料")
        self.assertIn("周五聚餐", r_poll)
        self.assertEqual(len(fake_fs.polls), 1)

        self.storage.set_kv(
            "last_file_msg:feishu:ou_me",
            json.dumps({"message_id": "om_f1", "file_key": "fk_1", "file_name": "report.docx"}),
        )
        r_file = router.handle_incoming(IncomingMessage(session_id="feishu:ou_me", text="/读文件", channel="feishu"))
        self.assertIn("文档核心要点", r_file.content)

        r_reload = router.handle_message("s1", "/重载配置")
        self.assertTrue(reloaded_flag["called"])
        self.assertIn("gemini-helium", r_reload)


if __name__ == "__main__":
    unittest.main()
