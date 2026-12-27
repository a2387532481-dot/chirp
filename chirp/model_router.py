"""多模型自适应路由网关与去 AI 味风格引擎（DeepSeek + 通义千问 DashScope + 官方 Gemini）。"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .channels.base import StreamUpdateCallback
from .config import BotConfig

logger = logging.getLogger(__name__)

# --- 去 AI 味风格护栏预设（彻底治理 DeepSeek / 通用模型口癖） ---

STYLE_LABELS: dict[str, str] = {
    "concise": "极简直给（去口癖默认）",
    "workplace": "职场专业（温和推进）",
    "sharp": "犀利务实（直击本质）",
    "friend": "轻松搭档（自然口语）",
}

STYLE_ALIASES: dict[str, str] = {
    "concise": "concise",
    "极简": "concise",
    "去口癖": "concise",
    "简洁": "concise",
    "workplace": "workplace",
    "职场": "workplace",
    "专业": "workplace",
    "商务": "workplace",
    "sharp": "sharp",
    "犀利": "sharp",
    "直接": "sharp",
    "毒舌": "sharp",
    "friend": "friend",
    "朋友": "friend",
    "轻松": "friend",
    "闲聊": "friend",
}

ANTI_CLICHE_GUARD = """【去 AI 味表达红线（必须严格遵守）】
- 严禁以“好的！”“没问题！”“当然可以！”“很高兴为你解答！”等客套废话开头，直接进入答案或结论。
- 严禁使用“值得注意的是”“需要指出的是”“综上所述”“总而言之”“总的来说”“不难看出”“希望以上建议对你有帮助”“如果还有其他问题随时告诉我”等 AI 套话与结尾客套。
- 严禁复述用户刚刚问过的问题，不要为了显得完整而硬凑 1/2/3/4/5 条空洞分点。
- 多用短句、具体动词和明确结论；不确定就直接说不确定，不要打圆场。"""

STYLE_PROMPTS: dict[str, str] = {
    "concise": f"{ANTI_CLICHE_GUARD}\n风格要求：结论先行、克制留白、能三行说完绝不写一段。",
    "workplace": f"{ANTI_CLICHE_GUARD}\n风格要求：职场专业沟通口吻，结构清晰、目标与行动项明确、语气礼貌克制，输出内容可直接发飞书给同事或领导。",
    "sharp": f"{ANTI_CLICHE_GUARD}\n风格要求：资深产品/架构师视角，先给明确判断，直指方案盲区与潜在风险，再给可执行替代路线，拒绝和稀泥。",
    "friend": f"{ANTI_CLICHE_GUARD}\n风格要求：像靠谱又幽默的老朋友聊天，自然短句、偶尔轻接梗，不端着、不说教。",
}


def resolve_style_key(raw: str) -> str | None:
    return STYLE_ALIASES.get(raw.strip().lower())


def build_style_instruction(style_key: str) -> str:
    key = style_key if style_key in STYLE_PROMPTS else "concise"
    return STYLE_PROMPTS[key]


def to_openai_tools(flat_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将统一的扁平函数声明转换为 DeepSeek / 通义千问 OpenAI 兼容 tools 格式。"""
    result: list[dict[str, Any]] = []
    for item in flat_tools:
        if item.get("type") != "function":
            continue
        result.append(
            {
                "type": "function",
                "function": {
                    "name": item["name"],
                    "description": item.get("description", ""),
                    "parameters": item.get("parameters") or {"type": "object", "properties": {}},
                },
            }
        )
    return result


@dataclass
class OpenAICallResult:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    provider: str = ""
    model: str = ""


class OpenAICompatClient:
    """服务 DeepSeek 与通义千问（阿里云百炼 DashScope）的 Keep-Alive 高速客户端。"""

    def __init__(self, config: BotConfig, *, http_client: httpx.Client | None = None) -> None:
        self.config = config
        self._injected_http = http_client
        self._lock = threading.Lock()
        self._pooled_http: httpx.Client | None = None

    def reload_config(self, new_config: BotConfig) -> None:
        self.config = new_config
        if self._injected_http is not None:
            return
        with self._lock:
            if self._pooled_http is not None:
                try:
                    self._pooled_http.close()
                except Exception:
                    pass
                self._pooled_http = None

    def _get_client(self) -> httpx.Client:
        if self._injected_http is not None:
            return self._injected_http
        with self._lock:
            if self._pooled_http is None or self._pooled_http.is_closed:
                read_sec = max(10.0, float(self.config.llm_timeout_seconds))
                self._pooled_http = httpx.Client(
                    timeout=httpx.Timeout(connect=10.0, read=read_sec, write=20.0, pool=10.0),
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
                )
            return self._pooled_http

    def _provider_endpoint(self, provider: str, *, vision: bool = False) -> tuple[str, str, str]:
        p = provider.strip().lower()
        if p == "deepseek":
            return (
                self.config.deepseek_api_base,
                self.config.deepseek_api_key,
                self.config.deepseek_model,
            )
        if p == "qwen":
            return (
                self.config.qwen_api_base,
                self.config.qwen_api_key,
                self.config.qwen_vl_model if vision else self.config.qwen_model,
            )
        raise ValueError(f"不支持的 OpenAI 兼容通道：{provider}")

    def chat_once(
        self,
        provider: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        vision: bool = False,
        temperature: float = 0.5,
        on_stream_update: StreamUpdateCallback | None = None,
    ) -> OpenAICallResult:
        base_url, api_key, model = self._provider_endpoint(provider, vision=vision)
        if not api_key:
            raise ValueError(f"{provider} 尚未配置 API Key。")

        url = f"{base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if stream:
            payload["stream"] = True

        last_exc: Exception | None = None
        max_attempts = 1 if stream else 2
        for attempt in range(max_attempts):
            client = self._get_client()
            try:
                if not stream:
                    resp = client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                    choices = data.get("choices") or []
                    usage = data.get("usage") or {}
                    msg = (choices[0].get("message") or {}) if choices else {}
                    return OpenAICallResult(
                        content=str(msg.get("content") or ""),
                        tool_calls=list(msg.get("tool_calls") or []),
                        prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        completion_tokens=int(usage.get("completion_tokens") or 0),
                        provider=provider,
                        model=model,
                    )

                chunks: list[str] = []
                tc_map: dict[int, dict[str, Any]] = {}
                p_tok, c_tok = 0, 0
                with client.stream("POST", url, headers=headers, json=payload) as resp:
                    resp.raise_for_status()
                    for raw_line in resp.iter_lines():
                        if not raw_line:
                            continue
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(data_str)
                        except ValueError:
                            continue
                        if isinstance(chunk.get("usage"), dict):
                            p_tok = int(chunk["usage"].get("prompt_tokens") or p_tok)
                            c_tok = int(chunk["usage"].get("completion_tokens") or c_tok)
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        piece = delta.get("content")
                        if piece:
                            chunks.append(str(piece))
                            if on_stream_update is not None:
                                on_stream_update("".join(chunks), None)
                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            entry = tc_map.setdefault(
                                idx,
                                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            if tc_delta.get("id"):
                                entry["id"] = str(tc_delta["id"])
                            func_delta = tc_delta.get("function") or {}
                            if func_delta.get("name"):
                                entry["function"]["name"] += str(func_delta["name"])
                            if func_delta.get("arguments"):
                                entry["function"]["arguments"] += str(func_delta["arguments"])

                ordered_tcs = [tc_map[idx] for idx in sorted(tc_map.keys())]
                return OpenAICallResult(
                    content="".join(chunks),
                    tool_calls=ordered_tcs,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    provider=provider,
                    model=model,
                )
            except (httpx.TransportError, TimeoutError, OSError) as exc:
                last_exc = exc
                logger.warning("%s 网络波动（第 %d/%d 次）：%s", provider, attempt + 1, max_attempts, exc)
                if attempt + 1 < max_attempts:
                    time.sleep(0.5)
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        return OpenAICallResult(provider=provider, model=model)

    def analyze_image(
        self,
        provider: str,
        raw_bytes: bytes,
        mime_type: str,
        prompt: str,
        system_prompt: str,
    ) -> OpenAICallResult:
        """调用通义千问 VL（qwen-vl-max / qwen-vl-plus）国内直连免翻墙识图。"""
        b64 = base64.b64encode(raw_bytes).decode("utf-8")
        data_uri = f"data:{mime_type};base64,{b64}"
        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": prompt},
                ],
            },
        ]
        return self.chat_once(provider, messages, tools=None, stream=False, vision=True, temperature=0.3)
