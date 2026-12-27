"""纯 Gemini API 全链路多模态单测（识图、语音转写 v1beta、原图 PDF 直读、大文件上传与会话续接）。"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from chirp.channels.base import IncomingMessage
from chirp.channels.feishu import FeishuChannel
from chirp.config import BotConfig, load_config
from chirp.gemini_client import (
    MAX_INLINE_MEDIA_BYTES,
    GeminiClientWrapper,
    detect_audio_mime,
    detect_image_mime,
    is_audio_filename,
    is_image_filename,
)
from chirp.llm_brain import LLMBrain, _normalize_thinking_level
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient


class FakeMultimodalFeishu:
    enabled = True

    def __init__(self, resources: dict[tuple[str, str], bytes]) -> None:
        self.resources = resources
        self.downloads: list[tuple[str, str, str]] = []

    def download_message_resource(self, message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        self.downloads.append((message_id, file_key, resource_type))
        return self.resources[(file_key, resource_type)]

    def download_message_file(self, message_id: str, file_key: str) -> bytes:
        return self.download_message_resource(message_id, file_key, resource_type="file")


class TestGeminiMultimodal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = BotStorage(Path(self.tmp.name) / "bot.db")
        self.addCleanup(self.storage.close)
        self.config = BotConfig(
            gemini_api_key="AIza-mock-key",
            gemini_model="gemini-helium",
            gemini_thinking_level="medium",
            gemini_transcribe_model="gemini-transcribe-1",
            gemini_google_search=True,
            gemini_streaming=False,
            data_dir=Path(self.tmp.name),
            memory_vault_dir=Path(self.tmp.name),
        )

    def test_default_config_and_mime_detection(self) -> None:
        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text("GEMINI_API_KEY=AIza-env-test\n", encoding="utf-8")
        cfg = load_config(env_file=env_file, override_env=True)
        self.assertEqual(cfg.gemini_model, "gemini-helium")
        self.assertEqual(cfg.gemini_transcribe_model, "gemini-transcribe-1")
        self.assertEqual(cfg.gemini_thinking_level, "medium")
        self.assertTrue(cfg.gemini_google_search)
        self.assertTrue(cfg.gemini_auto_transcribe_voice)
        self.assertFalse(cfg.gemini_auto_analyze_image)
        self.assertTrue(cfg.gemini_ready)

        # 图片魔数识别
        self.assertEqual(detect_image_mime(b"\x89PNG\r\n\x1a\nrest"), "image/png")
        self.assertEqual(detect_image_mime(b"\xff\xd8\xff\xe0jpg"), "image/jpeg")
        self.assertEqual(detect_image_mime(b"RIFF1234WEBPdata"), "image/webp")
        self.assertEqual(detect_image_mime(b"GIF89adata"), "image/gif")
        self.assertTrue(is_image_filename("shot.PNG"))

        # 音频魔数识别
        self.assertEqual(detect_audio_mime(b"OggS\x00\x02opus"), "audio/ogg")
        self.assertEqual(detect_audio_mime(b"RIFF\x24\x00\x00\x00WAVEfmt "), "audio/wav")
        self.assertEqual(detect_audio_mime(b"ID3\x03\x00mp3"), "audio/mp3")
        self.assertEqual(detect_audio_mime(b"fLaC\x00\x00"), "audio/flac")
        self.assertEqual(detect_audio_mime(b"\x00\x00\x00\x20ftypM4A "), "audio/m4a")
        self.assertEqual(detect_audio_mime(b"unknown", "meeting.opus"), "audio/opus")
        self.assertTrue(is_audio_filename("meeting.m4a"))

        # thinking_level 跨模型兼容规整
        self.assertEqual(_normalize_thinking_level("gemini-helium", "minimal"), "minimal")
        self.assertEqual(_normalize_thinking_level("gemini-4-neon", "minimal"), "low")
        self.assertEqual(_normalize_thinking_level("gemini-4-carbon", "xhigh"), "high")

    def test_vision_command_and_followup_context_chain(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-content"
        v1_calls: list[dict[str, Any]] = []

        class FakeV1Interactions:
            def create(self, **kwargs):
                v1_calls.append(kwargs)
                if len(v1_calls) == 1:
                    return SimpleNamespace(id="inter_img_1", output_text="这是一张 STM32 接线图，VCC 接 5V。", steps=[])
                return SimpleNamespace(id="inter_img_2", output_text="是的，刚才图里用的是 12V 转 5V 降压模块。", steps=[])

        fake_fs = FakeMultimodalFeishu({("img_k1", "image"): png_bytes})
        wrapper = GeminiClientWrapper(self.config, v1_client=SimpleNamespace(interactions=FakeV1Interactions()))
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=fake_fs,
            gemini_client=wrapper,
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
            json.dumps({"message_id": "om_img_1", "image_key": "img_k1", "resource_type": "image"}),
        )
        r1 = router.handle_incoming(
            IncomingMessage(session_id="feishu:ou_1", text="/看图 帮我核对电源引脚", channel="feishu")
        )
        self.assertEqual(r1.title, "多模态识图分析")
        self.assertIn("STM32", r1.content)
        self.assertEqual(fake_fs.downloads[-1], ("om_img_1", "img_k1", "image"))
        first_input = v1_calls[0]["input"]
        self.assertEqual(first_input[0]["type"], "image")
        self.assertEqual(first_input[0]["mime_type"], "image/png")
        self.assertEqual(base64.b64decode(first_input[0]["data"]), png_bytes)

        # 紧接着自然语言追问，自动续接 previous_interaction_id="inter_img_1"
        r2 = router.handle_incoming(
            IncomingMessage(session_id="feishu:ou_1", text="那它是怎么供电的？", channel="feishu")
        )
        self.assertIn("降压模块", r2.content)
        self.assertEqual(v1_calls[1]["previous_interaction_id"], "inter_img_1")
        # 确认默认开启了原生 Google Search 接地
        self.assertTrue(any(t.get("type") == "google_search" for t in v1_calls[1]["tools"]))

    def test_voice_transcribe_v1beta_and_long_summary(self) -> None:
        ogg_bytes = b"OggS\x00\x02mock-feishu-voice"
        beta_calls: list[dict[str, Any]] = []
        v1_calls: list[dict[str, Any]] = []
        long_transcript = "今天下午三点我们开了产品评审会，确认把 TriBody 机器人全面迁移到纯 Gemini Helium 架构，新增看图、语音转写和扫描版 PDF 直读功能，明天上线灰度测试。" * 2

        class FakeBetaInteractions:
            def create(self, **kwargs):
                beta_calls.append(kwargs)
                return SimpleNamespace(id="inter_asr_1", output_text=long_transcript, steps=[])

        class FakeV1Interactions:
            def create(self, **kwargs):
                v1_calls.append(kwargs)
                return SimpleNamespace(id="inter_sum_1", output_text="- 结论：全面切换纯 Gemini\n- 行动项：明天灰度测试", steps=[])

        fake_fs = FakeMultimodalFeishu({("aud_k1", "file"): ogg_bytes})
        wrapper = GeminiClientWrapper(
            self.config,
            v1_client=SimpleNamespace(interactions=FakeV1Interactions()),
            v1beta_client=SimpleNamespace(interactions=FakeBetaInteractions()),
        )
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=fake_fs,
            gemini_client=wrapper,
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
            "last_audio_msg:feishu:ou_1",
            json.dumps({"message_id": "om_aud_1", "file_key": "aud_k1", "file_name": "voice.ogg", "resource_type": "file"}),
        )
        reply = router.handle_incoming(
            IncomingMessage(session_id="feishu:ou_1", text="/转文字", channel="feishu")
        )
        self.assertEqual(reply.title, "Gemini 语音转写")
        self.assertIn("整理与要点", reply.content)
        self.assertIn("转写原文", reply.content)
        self.assertEqual(beta_calls[0]["model"], "gemini-transcribe-1")
        self.assertEqual(beta_calls[0]["generation_config"], {"transcription_config": {"mode": "smart"}})
        self.assertEqual(beta_calls[0]["input"][0]["mime_type"], "audio/ogg")
        self.assertEqual(len(v1_calls), 1)

    def test_native_pdf_reading_and_large_file_upload_cleanup(self) -> None:
        pdf_bytes = b"%PDF-1.7\nmock scanned chart pdf bytes"
        v1_calls: list[dict[str, Any]] = []

        class FakeV1Interactions:
            def create(self, **kwargs):
                v1_calls.append(kwargs)
                return SimpleNamespace(id="inter_pdf_1", output_text="扫描版 PDF 第 2 页折线图显示 Q4 营收增长 42%。", steps=[])

        fake_fs = FakeMultimodalFeishu({("pdf_k1", "file"): pdf_bytes})
        wrapper = GeminiClientWrapper(self.config, v1_client=SimpleNamespace(interactions=FakeV1Interactions()))
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=fake_fs,
            gemini_client=wrapper,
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
            json.dumps({"message_id": "om_pdf_1", "file_key": "pdf_k1", "file_name": "q4_report.pdf"}),
        )
        r_pdf = router.handle_incoming(
            IncomingMessage(session_id="feishu:ou_1", text="/读文件 提取营收增长数据", channel="feishu")
        )
        self.assertIn("PDF 原图速读", r_pdf.title)
        self.assertIn("42%", r_pdf.content)
        self.assertEqual(v1_calls[0]["input"][0]["type"], "document")
        self.assertEqual(v1_calls[0]["input"][0]["mime_type"], "application/pdf")

        # 验证 >18 MB 大媒体自动走 Files API 上传并在完成后清理
        deleted_names: list[str] = []

        class FakeFilesAPI:
            def upload(self, *, file, config):
                assert Path(file).is_file()
                return SimpleNamespace(name="files/temp_big_1", uri="https://files.google/temp_big_1", mime_type=config["mime_type"])

            def delete(self, *, name):
                deleted_names.append(name)

        big_wrapper = GeminiClientWrapper(
            self.config,
            v1_client=SimpleNamespace(interactions=FakeV1Interactions(), files=FakeFilesAPI()),
        )
        part, uploaded = big_wrapper.build_media_input("document", b"0" * (MAX_INLINE_MEDIA_BYTES + 64), "application/pdf")
        self.assertEqual(part["uri"], "https://files.google/temp_big_1")
        big_wrapper.cleanup_uploaded_file(uploaded)
        self.assertEqual(deleted_names, ["files/temp_big_1"])

    def test_feishu_event_auto_triggers_voice_and_caches_image(self) -> None:
        self.config.feishu_app_id = "cli_test"
        self.config.feishu_app_secret = "sec_test"
        feishu = FeishuChannel(self.config, self.storage)
        self.addCleanup(feishu.stop)

        dispatched_msgs: list[IncomingMessage] = []
        card_replies: list[tuple[str, str]] = []

        feishu._on_message = lambda inc: (dispatched_msgs.append(inc) or SimpleNamespace(title="ok", content="ok", card_template="blue"))  # type: ignore
        feishu._reply_card = lambda mid, title="", markdown_body="", template="blue", footer_note=None: card_replies.append((title, markdown_body))  # type: ignore
        feishu._executor.submit = lambda fn, *a, **kw: fn(*a, **kw)  # type: ignore

        # 私聊发语音条：默认自动触发 /转文字
        voice_event = SimpleNamespace(
            event=SimpleNamespace(
                message=SimpleNamespace(
                    message_id="om_v1",
                    chat_id="oc_p2p",
                    chat_type="p2p",
                    message_type="audio",
                    content=json.dumps({"file_key": "fk_v1"}),
                    mentions=[],
                ),
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_me")),
            )
        )
        feishu._handle_message_event(voice_event)
        self.assertEqual(len(dispatched_msgs), 1)
        self.assertEqual(dispatched_msgs[0].text, "/转文字")
        self.assertIsNotNone(self.storage.get_kv("last_audio_msg:feishu:oc_p2p"))

        # 私聊发图片：默认仅暂存并给出 /看图 引导，不打扰纯转发
        img_event = SimpleNamespace(
            event=SimpleNamespace(
                message=SimpleNamespace(
                    message_id="om_i1",
                    chat_id="oc_p2p",
                    chat_type="p2p",
                    message_type="image",
                    content=json.dumps({"image_key": "ik_1"}),
                    mentions=[],
                ),
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_me")),
            )
        )
        feishu._handle_message_event(img_event)
        self.assertIsNotNone(self.storage.get_kv("last_image_msg:feishu:oc_p2p"))
        self.assertTrue(any("/看图" in body for _, body in card_replies))


if __name__ == "__main__":
    unittest.main()
