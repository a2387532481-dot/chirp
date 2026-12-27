"""官方 Gemini API 客户端封装（google-genai >= 3.8.0 Interactions API + 快速建连超时 + 专用代理）。"""

from __future__ import annotations

import base64
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .config import BotConfig

logger = logging.getLogger(__name__)

# Interactions API 单次内联请求上限为 20 MB，留出 2 MB 给提示词与元数据
MAX_INLINE_MEDIA_BYTES = 18 * 1024 * 1024

AUDIO_EXT_MIME: dict[str, str] = {
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".mp3": "audio/mp3",
    ".mpeg": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/m4a",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
}

IMAGE_EXT_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def is_audio_filename(file_name: str) -> bool:
    return Path(file_name).suffix.lower() in AUDIO_EXT_MIME


def is_image_filename(file_name: str) -> bool:
    return Path(file_name).suffix.lower() in IMAGE_EXT_MIME


def detect_image_mime(raw_bytes: bytes, file_name: str = "") -> str:
    """根据图片魔数精确识别 MIME 类型，避免飞书图片缺少扩展名导致 400 错误。"""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith(b"RIFF") and len(raw_bytes) >= 12 and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    ext = Path(file_name).suffix.lower()
    return IMAGE_EXT_MIME.get(ext, "image/jpeg")


def detect_audio_mime(raw_bytes: bytes, file_name: str = "") -> str:
    """根据音频文件头识别 Gemini Transcribe 1 支持的准确 MIME 类型。"""
    if raw_bytes.startswith(b"OggS"):
        return "audio/ogg"
    if raw_bytes.startswith(b"RIFF") and len(raw_bytes) >= 12 and raw_bytes[8:12] == b"WAVE":
        return "audio/wav"
    if raw_bytes.startswith(b"fLaC"):
        return "audio/flac"
    if raw_bytes.startswith(b"ID3") or (len(raw_bytes) >= 2 and raw_bytes[0] == 0xFF and (raw_bytes[1] & 0xE0) == 0xE0):
        return "audio/mp3"
    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp":
        return "audio/m4a"
    if raw_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if raw_bytes.startswith(b"FORM") and len(raw_bytes) >= 12 and raw_bytes[8:12] in (b"AIFF", b"AIFC"):
        return "audio/aiff"
    ext = Path(file_name).suffix.lower()
    return AUDIO_EXT_MIME.get(ext, "audio/ogg")


def _mime_to_suffix(mime_type: str) -> str:
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "application/pdf": ".pdf",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/mp3": ".mp3",
        "audio/mpeg": ".mp3",
        "audio/wav": ".wav",
        "audio/m4a": ".m4a",
        "audio/aac": ".aac",
        "audio/flac": ".flac",
        "audio/webm": ".webm",
        "audio/aiff": ".aiff",
    }
    return mapping.get(mime_type, ".bin")


class GeminiClientWrapper:
    """管理官方 google-genai 客户端（v1 主对话/多模态 + v1beta 语音转写，禁用冗余内部重试防卡死）。"""

    def __init__(
        self,
        config: BotConfig,
        *,
        v1_client: Any | None = None,
        v1beta_client: Any | None = None,
    ) -> None:
        self.config = config
        self._injected_v1 = v1_client
        self._injected_v1beta = v1beta_client
        self._lock = threading.Lock()
        self._v1_client: Any | None = None
        self._v1beta_client: Any | None = None
        self._owned_httpx: list[httpx.Client] = []

    @property
    def ready(self) -> bool:
        return self.config.gemini_ready

    def reload_config(self, new_config: BotConfig) -> None:
        self.config = new_config
        with self._lock:
            self._v1_client = None
            self._v1beta_client = None
            for hc in self._owned_httpx:
                try:
                    hc.close()
                except Exception:
                    pass
            self._owned_httpx.clear()

    def _build_sdk_client(self, *, api_version: str | None = None) -> Any:
        try:
            from google import genai  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "未安装官方 `google-genai` SDK（需 >= 3.8.0）。请先运行 `pip install -U google-genai`。"
            ) from exc

        read_timeout = max(10.0, float(self.config.gemini_timeout_seconds))
        connect_timeout = min(10.0, read_timeout)
        httpx_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(
                connect=connect_timeout,
                read=read_timeout,
                write=20.0,
                pool=10.0,
            ),
            "limits": httpx.Limits(max_keepalive_connections=6, max_connections=12),
        }
        if self.config.gemini_proxy:
            httpx_kwargs["proxy"] = self.config.gemini_proxy
            httpx_kwargs["trust_env"] = False
        hc = httpx.Client(**httpx_kwargs)
        self._owned_httpx.append(hc)

        http_options: dict[str, Any] = {
            "timeout": int(read_timeout * 1000),
            # 关闭 SDK 内部默认 5 次重试，避免无代理/断网场景放大成数分钟卡死
            "retry_options": {"attempts": 1},
            "httpx_client": hc,
        }
        if api_version:
            http_options["api_version"] = api_version
        if self.config.gemini_base_url:
            http_options["base_url"] = self.config.gemini_base_url

        return genai.Client(
            api_key=self.config.gemini_api_key,
            http_options=http_options,
        )

    def get_v1_client(self) -> Any:
        if self._injected_v1 is not None:
            return self._injected_v1
        with self._lock:
            if self._v1_client is None:
                self._v1_client = self._build_sdk_client(api_version=None)
            return self._v1_client

    def get_v1beta_client(self) -> Any:
        if self._injected_v1beta is not None:
            return self._injected_v1beta
        with self._lock:
            if self._v1beta_client is None:
                self._v1beta_client = self._build_sdk_client(api_version="v1beta")
            return self._v1beta_client

    def build_media_input(
        self,
        media_type: str,
        raw_bytes: bytes,
        mime_type: str,
        *,
        use_beta: bool = False,
    ) -> tuple[dict[str, Any], Any | None]:
        """构造 Interactions API 多模态输入块；小于 18 MB 走内联 base64，大于则走 Files API 上传。"""
        if len(raw_bytes) <= MAX_INLINE_MEDIA_BYTES:
            return (
                {
                    "type": media_type,
                    "data": base64.b64encode(raw_bytes).decode("utf-8"),
                    "mime_type": mime_type,
                },
                None,
            )

        client = self.get_v1beta_client() if use_beta else self.get_v1_client()
        suffix = _mime_to_suffix(mime_type)
        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as fp:
                fp.write(raw_bytes)
                tmp_path = fp.name
            uploaded = client.files.upload(file=tmp_path, config={"mime_type": mime_type})
            uri = getattr(uploaded, "uri", None) or (uploaded.get("uri") if isinstance(uploaded, dict) else None)
            up_mime = (
                getattr(uploaded, "mime_type", None)
                or (uploaded.get("mime_type") if isinstance(uploaded, dict) else None)
                or mime_type
            )
            if not uri:
                raise RuntimeError("Gemini Files API 上传未返回有效 URI。")
            return (
                {
                    "type": media_type,
                    "uri": str(uri),
                    "mime_type": str(up_mime),
                },
                uploaded,
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def cleanup_uploaded_file(self, uploaded: Any | None, *, use_beta: bool = False) -> None:
        if uploaded is None:
            return
        name = getattr(uploaded, "name", None) or (uploaded.get("name") if isinstance(uploaded, dict) else None)
        if not name:
            return
        try:
            client = self.get_v1beta_client() if use_beta else self.get_v1_client()
            client.files.delete(name=str(name))
        except Exception as exc:
            logger.debug("清理 Gemini 远端临时文件 %s 失败（可忽略）：%s", name, exc)

    def create_interaction(
        self,
        *,
        use_beta: bool = False,
        retries: int = 1,
        **kwargs: Any,
    ) -> Any:
        """调用 client.interactions.create，最多轻量重试 1 次（快速失败供路由层熔断降级）。"""
        client = self.get_v1beta_client() if use_beta else self.get_v1_client()
        last_exc: Exception | None = None
        max_attempts = 1 if kwargs.get("stream") else (retries + 1)

        for attempt in range(max_attempts):
            try:
                return client.interactions.create(**kwargs)
            except Exception as exc:
                last_exc = exc
                err_text = str(exc).lower()
                is_transient = any(
                    kw in err_text
                    for kw in ("timeout", "timed out", "connection", "503", "502", "504", "reset", "temporarily")
                )
                if not is_transient or attempt + 1 >= max_attempts:
                    raise
                logger.warning("Gemini API 网络波动（第 %d/%d 次）：%s", attempt + 1, max_attempts, exc)
                time.sleep(0.6)

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Gemini API 调用失败。")

    def transcribe_audio(
        self,
        raw_bytes: bytes,
        *,
        file_name: str = "",
        language_codes: list[str] | None = None,
    ) -> str:
        """使用 Gemini Transcribe 1（v1beta + smart 模式）高精度转写语音/音频文件。"""
        if not self.ready:
            raise ValueError("尚未配置 `GEMINI_API_KEY`，无法执行语音转写。")
        if not raw_bytes:
            raise ValueError("音频内容为空，无法转写。")

        mime_type = detect_audio_mime(raw_bytes, file_name=file_name)
        media_part, uploaded = self.build_media_input("audio", raw_bytes, mime_type, use_beta=True)
        try:
            transcription_cfg: dict[str, Any] = {"mode": "smart"}
            if language_codes:
                transcription_cfg["language_codes"] = list(language_codes)

            interaction = self.create_interaction(
                use_beta=True,
                model=self.config.gemini_transcribe_model,
                input=[media_part],
                generation_config={"transcription_config": transcription_cfg},
                store=False,
            )
            return str(getattr(interaction, "output_text", "") or "").strip()
        finally:
            self.cleanup_uploaded_file(uploaded, use_beta=True)
