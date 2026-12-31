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
    "concise": "自然直给（去 AI 味默认）",
    "workplace": "职场专业（温和推进）",
    "sharp": "犀利务实（直击本质）",
    "friend": "轻松搭档（自然口语）",
}

STYLE_ALIASES: dict[str, str] = {
    "concise": "concise",
    "极简": "concise",
    "自然": "concise",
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

ANTI_CLICHE_GUARD = """【去 AI 味表达红线（彻底反客服腔，必须严格遵守）】
- 你不是待命客服，是跟对方混熟了的聪明活人搭子：绝对禁止“好的！”“没问题！”“当然可以！”“很高兴为你解答！”等客服开头，也绝对禁止“今天想干点啥”“有什么要办的”“有什么要处理的直接说”“还有什么可以帮你”“还是就想聊两句”“随时告诉我”这类机械追问收尾！
- 禁用“值得注意的是”“需要指出的是”“不难发现”“综上所述”“总而言之”“赋能”“抓手”等高频 AI 习语，禁用“首先/其次/再次/最后”机械串联和“不是 X，而是 Y”假对比。
- 闲聊时直接接住情绪、聊人话、敢轻度调侃接梗，不要每句话都往“帮你办事”上硬拽；干正事时直接动手调工具交成品，少说废话、直接给判断和结果。
- 拒绝复述用户刚问过的问题，不要硬凑 1/2/3/4/5 空洞分点；不知道或没查到就直说，绝不装懂胡编。"""

STYLE_PROMPTS: dict[str, str] = {
    "concise": f"{ANTI_CLICHE_GUARD}\n风格要求：像聪明又松弛的熟人搭子，闲聊轻松自然会接梗、有自己态度，干正事利落高效先交成品再短句补充。",
    "workplace": f"{ANTI_CLICHE_GUARD}\n风格要求：职场专业沟通口吻，结构清晰、目标与行动项明确、语气克制利落，输出内容可直接发飞书给同事或领导。",
    "sharp": f"{ANTI_CLICHE_GUARD}\n风格要求：毒舌机智但靠谱的损友/资深搭子，先给鲜明判断，直指方案盲区与坑点；在群里被人开玩笑损时敢幽默回怼接梗，绝不委屈认怂，干正事依然稳准狠。",
    "friend": f"{ANTI_CLICHE_GUARD}\n风格要求：彻底松弛的熟人群友/老朋友口吻，短句、会接梗开玩笑、被损会机智打趣回去不卑不亢，绝不端着、不说教。",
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

    def _provider_endpoint(
        self,
        provider: str,
        *,
        vision: bool = False,
        reasoning: bool = False,
        model_override: str | None = None,
    ) -> tuple[str, str, str]:
        p = provider.strip().lower()
        if p == "deepseek":
            model = model_override or (
                self.config.deepseek_reasoning_model if reasoning else self.config.deepseek_model
            )
            return (self.config.deepseek_api_base, self.config.deepseek_api_key, model)
        if p == "qwen":
            if model_override:
                model = model_override
            elif vision:
                model = self.config.qwen_vl_model
            elif reasoning:
                model = self.config.qwen_reasoning_model
            else:
                model = self.config.qwen_model
            return (self.config.qwen_api_base, self.config.qwen_api_key, model)
        raise ValueError(f"不支持的 OpenAI 兼容通道：{provider}")

    def chat_once(
        self,
        provider: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        vision: bool = False,
        reasoning: bool = False,
        enable_search: bool = False,
        search_options: dict[str, Any] | None = None,
        model_override: str | None = None,
        temperature: float = 0.65,
        on_stream_update: StreamUpdateCallback | None = None,
    ) -> OpenAICallResult:
        base_url, api_key, model = self._provider_endpoint(
            provider,
            vision=vision,
            reasoning=reasoning,
            model_override=model_override,
        )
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
        }
        # deepseek-reasoner 忽略或拒绝 temperature 参数，其余模型正常透传
        if not (provider.strip().lower() == "deepseek" and "reasoner" in model.lower()):
            payload["temperature"] = temperature
        if provider.strip().lower() == "qwen" and enable_search:
            payload["enable_search"] = True
            if search_options:
                payload["search_options"] = search_options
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

    def embed_texts(self, texts: list[str], *, provider: str = "qwen") -> list[list[float]]:
        """调用阿里云百炼（DashScope）兼容 /embeddings 接口生成语义向量，失败返回空列表。"""
        clean = [str(t or "").strip()[:1800] for t in texts if str(t or "").strip()]
        if not clean:
            return []
        if provider.strip().lower() != "qwen" or not self.config.qwen_ready:
            return []
        url = f"{self.config.qwen_api_base.rstrip('/')}/embeddings"
        headers = {
            "Authorization": f"Bearer {self.config.qwen_api_key}",
            "Content-Type": "application/json",
        }
        # 百炼单批上限 10 条，分批请求确保稳定
        vectors: list[list[float]] = []
        client = self._get_client()
        try:
            for idx in range(0, len(clean), 10):
                batch = clean[idx : idx + 10]
                resp = client.post(
                    url,
                    headers=headers,
                    json={"model": self.config.qwen_embedding_model, "input": batch},
                    timeout=15.0,
                )
                resp.raise_for_status()
                data = resp.json().get("data") or []
                data_sorted = sorted(data, key=lambda item: int(item.get("index", 0)))
                for item in data_sorted:
                    emb = item.get("embedding")
                    if isinstance(emb, list) and emb:
                        vectors.append([float(x) for x in emb])
            return vectors if len(vectors) == len(clean) else []
        except Exception as exc:
            logger.debug("向量化请求失败，自动回退 BM25 检索：%s", exc)
            return []

    def search_via_qwen(self, query: str) -> str:
        """通过阿里云百炼原生 enable_search + forced_search 执行国内直连深度联网检索。"""
        if not self.config.qwen_ready or not self.config.qwen_enable_search:
            return ""
        messages = [
            {
                "role": "system",
                "content": (
                    "你是精准的中文实时联网检索助手。请基于最新网络搜索结果，用简洁客观的中文汇总核心事实：\n"
                    "- 查餐厅/门店时，给出真实所在城市/特色、具体必点招牌菜名、口碑评价与大概人均；\n"
                    "- 查商品/新闻/攻略/人物时，给出准确参数、价格、日期或观点并附参考来源；\n"
                    "- 严禁编造未搜到的信息；如果确实没搜到，如实说明。"
                ),
            },
            {"role": "user", "content": f"请务必联网搜索并汇总以下内容的准确信息：{query}"},
        ]
        try:
            res = self.chat_once(
                "qwen",
                messages,
                tools=None,
                stream=False,
                enable_search=True,
                search_options={
                    "forced_search": True,
                    "enable_source": True,
                    "search_strategy": "pro",
                },
                temperature=0.2,
            )
            return res.content.strip()
        except Exception as exc:
            # 兼容部分旧模型/中转网关不识别 search_options 的情况，自动回退基础 enable_search
            logger.debug("百炼 pro 强制深搜参数不兼容，回退基础 enable_search：%s", exc)
            res = self.chat_once(
                "qwen",
                messages,
                tools=None,
                stream=False,
                enable_search=True,
                temperature=0.2,
            )
            return res.content.strip()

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
