"""配置加载与校验模块（v2.0 多模型自适应路由：DeepSeek + 通义千问 + 官方 Gemini）。"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def get_app_root() -> Path:
    """兼容源码运行与 PyInstaller .exe 冻结运行的应用根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


PROJECT_ROOT = get_app_root()

VALID_THINKING_LEVELS = {"", "minimal", "low", "medium", "high", "xhigh"}
VALID_PROVIDERS = {"auto", "deepseek", "qwen", "gemini"}
VALID_STYLES = {"concise", "workplace", "sharp", "friend"}
VALID_GROUP_CHAT_MODES = {"smart", "active", "mention_only"}


def _default_workspace_roots() -> list[Path]:
    roots: list[Path] = []
    home = Path.home()
    for p in (Path(r"D:\Projects"), Path(r"D:\AgentData"), home / "Desktop", home / "Documents"):
        if p.exists():
            roots.append(p)
    return roots


def _parse_path_list(raw: str | None) -> list[Path]:
    if not raw or not raw.strip():
        return _default_workspace_roots()
    sep = ";" if ";" in raw else ","
    paths: list[Path] = []
    for item in raw.split(sep):
        cleaned = item.strip().strip('"').strip("'")
        if cleaned:
            paths.append(Path(cleaned).expanduser())
    return paths or _default_workspace_roots()


def _parse_env_file_fallback(env_path: Path, *, override: bool = False) -> None:
    """在未安装 python-dotenv 时使用的轻量 .env 解析器。"""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and (override or key not in os.environ):
            os.environ[key] = value


def _load_dotenv_if_present(env_path: Path, *, override: bool = False) -> None:
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(dotenv_path=env_path, override=override)
    except ImportError:
        _parse_env_file_fallback(env_path, override=override)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def _parse_csv_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class BotConfig:
    """小鸡 · CHIRP v2.0 全局运行配置。"""

    # TriBody 本地监工台与定时汇报
    tribody_base_url: str = "http://127.0.0.1:8765"
    poll_interval_seconds: int = 15
    quota_alert_threshold: float = 20.0
    daily_report_time: str = "21:30"
    morning_brief_time: str = ""
    weekly_report_time: str = ""

    # 多模型路由与风格（默认通义千问优先，更贴合中文群聊、本地生活与联网搜索）
    primary_provider: str = "auto"  # auto（qwen -> deepseek -> gemini）| qwen | deepseek | gemini
    fallback_providers: list[str] = field(default_factory=lambda: ["deepseek", "qwen", "gemini"])
    vision_provider: str = "auto"  # auto | qwen | gemini
    default_style: str = "concise"  # concise | workplace | sharp | friend
    llm_timeout_seconds: float = 45.0
    chat_max_history: int = 24
    enable_smart_routing: bool = True  # 快慢双脑复杂度自动分流
    auto_memory_extract: bool = True  # 后台无感长期记忆提炼
    auto_rag_enabled: bool = True  # 聊天自动静默 RAG 预检索
    feishu_plain_text_chat: bool = True  # 飞书日常聊天发原生纯文本（去卡片壳）
    group_chat_mode: str = "smart"  # smart | active | mention_only
    group_chat_cooldown_seconds: int = 90
    group_chat_active_cooldown_seconds: int = 15
    workspace_file_roots: list[Path] = field(default_factory=_default_workspace_roots)

    # DeepSeek 通道（国内直连主力：快脑 + 慢脑深度思考）
    deepseek_api_key: str = ""
    deepseek_api_base: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-chat"
    deepseek_reasoning_model: str = "deepseek-reasoner"

    # 通义千问 / 阿里云百炼 DashScope 通道（国内直连对话 + 慢脑 + 千问 VL 识图 + 联网 + 向量）
    qwen_api_key: str = ""
    qwen_api_base: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_model: str = "qwen-plus"
    qwen_reasoning_model: str = "qwen-max"
    qwen_vl_model: str = "qwen-vl-max"
    qwen_embedding_model: str = "text-embedding-v3"
    qwen_enable_search: bool = True

    # 专业 AI 联网搜索 API（博查 Bocha 国内免翻墙首选 + Tavily 备用，稳定返回真实可点 URL）
    bocha_api_key: str = ""
    bocha_api_base: str = "https://api.bochaai.com/v1/web-search"
    tavily_api_key: str = ""
    tavily_api_base: str = "https://api.tavily.com/search"

    # 官方 Gemini API（google-genai >= 3.8.0 Interactions API）
    gemini_api_key: str = ""
    gemini_model: str = "gemini-helium"
    gemini_thinking_level: str = "medium"
    gemini_transcribe_model: str = "gemini-transcribe-1"
    gemini_google_search: bool = True
    gemini_streaming: bool = True
    gemini_timeout_seconds: float = 45.0
    gemini_base_url: str = ""
    gemini_proxy: str = ""
    gemini_auto_transcribe_voice: bool = True
    gemini_auto_analyze_image: bool = True

    # 飞书双向长连接
    feishu_enabled: bool = True
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_report_target_ids: list[str] = field(default_factory=list)
    feishu_report_target_type: str = "open_id"
    feishu_allowed_open_ids: set[str] = field(default_factory=set)

    # 微信单向推送（PushPlus / Server酱）
    pushplus_token: str = ""
    serverchan_sendkey: str = ""

    # 技能目录、本地记忆库与数据目录
    skills_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "skills")
    memory_vault_dir: Path = field(default_factory=lambda: Path(r"D:\AgentData\memory"))
    data_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data")
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        target = self.data_dir / "chirp.db"
        legacy = self.data_dir / "tribody_bot.db"
        if not target.exists() and legacy.exists():
            try:
                legacy.rename(target)
            except OSError:
                return legacy
        return target

    @property
    def deliverables_dir(self) -> Path:
        return self.data_dir / "deliverables"

    @property
    def allowed_local_roots(self) -> list[Path]:
        roots = list(self.workspace_file_roots)
        if self.deliverables_dir not in roots:
            roots.append(self.deliverables_dir)
        return roots

    @property
    def feishu_ready(self) -> bool:
        return bool(self.feishu_enabled and self.feishu_app_id and self.feishu_app_secret)

    @property
    def wechat_push_ready(self) -> bool:
        return bool(self.pushplus_token or self.serverchan_sendkey)

    @property
    def deepseek_ready(self) -> bool:
        return bool(self.deepseek_api_key and self.deepseek_api_base and self.deepseek_model)

    @property
    def qwen_ready(self) -> bool:
        return bool(self.qwen_api_key and self.qwen_api_base and self.qwen_model)

    @property
    def qwen_vl_ready(self) -> bool:
        return bool(self.qwen_api_key and self.qwen_api_base and self.qwen_vl_model)

    @property
    def gemini_ready(self) -> bool:
        return bool(self.gemini_api_key and self.gemini_model)

    @property
    def bocha_ready(self) -> bool:
        return bool(self.bocha_api_key)

    @property
    def tavily_ready(self) -> bool:
        return bool(self.tavily_api_key)

    @property
    def any_llm_ready(self) -> bool:
        return self.deepseek_ready or self.qwen_ready or self.gemini_ready

    @property
    def llm_ready(self) -> bool:
        """向后兼容别名：任一文本模型通道就绪即可对话。"""
        return self.any_llm_ready

    @property
    def vision_ready(self) -> bool:
        return self.qwen_vl_ready or self.gemini_ready

    def is_provider_ready(self, provider: str, *, task: str = "chat") -> bool:
        p = provider.strip().lower()
        if p == "deepseek":
            return self.deepseek_ready if task == "chat" else False
        if p == "qwen":
            return self.qwen_vl_ready if task == "vision" else self.qwen_ready
        if p == "gemini":
            return self.gemini_ready
        return False

    def resolve_provider_chain(self, task: str = "chat") -> list[str]:
        """返回按优先级排列且当前已配置凭据的模型通道链。"""
        raw_order: list[str] = []
        if task == "vision":
            if self.vision_provider in ("qwen", "gemini"):
                raw_order.append(self.vision_provider)
            raw_order.extend(["qwen", "gemini"])
        elif task == "voice":
            raw_order.extend(["gemini", "qwen"])
        else:
            if self.primary_provider in ("deepseek", "qwen", "gemini"):
                raw_order.append(self.primary_provider)
            else:
                raw_order.extend(["qwen", "deepseek", "gemini"])
            raw_order.extend(p.lower() for p in self.fallback_providers)
            raw_order.extend(["qwen", "deepseek", "gemini"])

        chain: list[str] = []
        for p in raw_order:
            if p not in chain and self.is_provider_ready(p, task=task):
                chain.append(p)
        return chain

    @property
    def active_model_label(self) -> str:
        chain = self.resolve_provider_chain("chat")
        if not chain:
            return "未配置模型"
        first = chain[0]
        if first == "deepseek":
            return self.deepseek_model
        if first == "qwen":
            return self.qwen_model
        return self.gemini_model

    def safe_summary(self) -> dict[str, Any]:
        """返回脱敏后的运行配置摘要，严禁暴露任何密钥。"""
        return {
            "primary_provider": self.primary_provider,
            "active_chat_chain": self.resolve_provider_chain("chat"),
            "active_vision_chain": self.resolve_provider_chain("vision"),
            "default_style": self.default_style,
            "deepseek_configured": self.deepseek_ready,
            "deepseek_model": self.deepseek_model,
            "deepseek_reasoning_model": self.deepseek_reasoning_model,
            "qwen_configured": self.qwen_ready,
            "qwen_model": self.qwen_model,
            "qwen_reasoning_model": self.qwen_reasoning_model,
            "qwen_vl_model": self.qwen_vl_model,
            "qwen_embedding_model": self.qwen_embedding_model,
            "qwen_enable_search": self.qwen_enable_search,
            "bocha_search_configured": self.bocha_ready,
            "tavily_search_configured": self.tavily_ready,
            "enable_smart_routing": self.enable_smart_routing,
            "auto_memory_extract": self.auto_memory_extract,
            "auto_rag_enabled": self.auto_rag_enabled,
            "feishu_plain_text_chat": self.feishu_plain_text_chat,
            "group_chat_mode": self.group_chat_mode,
            "group_chat_cooldown_seconds": self.group_chat_cooldown_seconds,
            "workspace_file_roots": [str(p) for p in self.workspace_file_roots],
            "gemini_configured": self.gemini_ready,
            "gemini_model": self.gemini_model,
            "gemini_proxy_configured": bool(self.gemini_proxy),
            "daily_report_time": self.daily_report_time or "已关闭",
            "morning_brief_time": self.morning_brief_time or "已关闭",
            "weekly_report_time": self.weekly_report_time or "已关闭",
            "feishu_enabled": self.feishu_enabled,
            "feishu_configured": self.feishu_ready,
            "skills_dir": str(self.skills_dir),
            "memory_vault_dir": str(self.memory_vault_dir),
            "data_dir": str(self.data_dir),
        }


def load_config(env_file: Path | None = None, *, override_env: bool = False) -> BotConfig:
    """从 .env 及系统环境变量加载配置（override_env=True 用于在线热重载）。"""
    target_env = env_file if env_file is not None else (PROJECT_ROOT / ".env")
    _load_dotenv_if_present(target_env, override=override_env)

    base_dir = target_env.parent if env_file is not None else PROJECT_ROOT

    raw_data_dir = os.environ.get("BOT_DATA_DIR", "data").strip() or "data"
    data_path = Path(raw_data_dir)
    if not data_path.is_absolute():
        data_path = (base_dir / data_path).resolve()

    raw_skills_dir = os.environ.get("SKILLS_DIR", "skills").strip() or "skills"
    skills_path = Path(raw_skills_dir)
    if not skills_path.is_absolute():
        skills_path = (base_dir / skills_path).resolve()

    raw_vault = os.environ.get("MEMORY_VAULT_DIR", r"D:\AgentData\memory").strip()
    vault_path = Path(raw_vault) if raw_vault else Path(r"D:\AgentData\memory")

    def _safe_int(key: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(os.environ.get(key, str(default)))))
        except ValueError:
            return default

    def _safe_float(key: str, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(os.environ.get(key, str(default)))))
        except ValueError:
            return default

    primary = os.environ.get("PRIMARY_PROVIDER", "auto").strip().lower() or "auto"
    if primary not in VALID_PROVIDERS:
        primary = "auto"

    vision_prov = os.environ.get("VISION_PROVIDER", "auto").strip().lower() or "auto"
    if vision_prov not in ("auto", "qwen", "gemini"):
        vision_prov = "auto"

    style = os.environ.get("DEFAULT_STYLE", "concise").strip().lower() or "concise"
    if style not in VALID_STYLES:
        style = "concise"

    group_mode = os.environ.get("GROUP_CHAT_MODE", "smart").strip().lower() or "smart"
    if group_mode not in VALID_GROUP_CHAT_MODES:
        group_mode = "smart"

    fallbacks = [p.lower() for p in _parse_csv_list(os.environ.get("FALLBACK_PROVIDERS", "deepseek,qwen,gemini"))]
    if not fallbacks:
        fallbacks = ["deepseek", "qwen", "gemini"]

    thinking_level = os.environ.get("GEMINI_THINKING_LEVEL", "medium").strip().lower()
    if thinking_level not in VALID_THINKING_LEVELS:
        thinking_level = "medium"

    target_type = os.environ.get("FEISHU_REPORT_TARGET_TYPE", "open_id").strip() or "open_id"
    if target_type not in ("open_id", "chat_id", "user_id"):
        target_type = "open_id"

    # 兼容老 .env 中仍使用 LLM_API_KEY / LLM_API_BASE 配 DeepSeek 或千问的场景
    legacy_key = os.environ.get("LLM_API_KEY", "").strip()
    legacy_base = os.environ.get("LLM_API_BASE", "").strip().rstrip("/")
    legacy_model = os.environ.get("LLM_MODEL", "").strip()

    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    deepseek_base = os.environ.get("DEEPSEEK_API_BASE", "https://api.deepseek.com/v1").strip().rstrip("/")
    deepseek_model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    deepseek_reasoning_model = os.environ.get("DEEPSEEK_REASONING_MODEL", "deepseek-reasoner").strip() or "deepseek-reasoner"
    if not deepseek_key and legacy_key and ("deepseek" in legacy_base.lower() or not legacy_base):
        deepseek_key = legacy_key
        if legacy_base:
            deepseek_base = legacy_base
        if legacy_model:
            deepseek_model = legacy_model

    qwen_key = (os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    qwen_base = (
        os.environ.get("QWEN_API_BASE", "https://dashscope.aliyuncs.com/compatible-mode/v1").strip().rstrip("/")
    )
    qwen_model = os.environ.get("QWEN_MODEL", "qwen-plus").strip() or "qwen-plus"
    qwen_reasoning_model = os.environ.get("QWEN_REASONING_MODEL", "qwen-max").strip() or "qwen-max"
    qwen_vl_model = os.environ.get("QWEN_VL_MODEL", "qwen-vl-max").strip() or "qwen-vl-max"
    qwen_embedding_model = os.environ.get("QWEN_EMBEDDING_MODEL", "text-embedding-v3").strip() or "text-embedding-v3"
    if not qwen_key and legacy_key and "dashscope" in legacy_base.lower():
        qwen_key = legacy_key
        qwen_base = legacy_base

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    raw_auto_img = os.environ.get("AUTO_ANALYZE_IMAGE")
    if raw_auto_img is None:
        raw_auto_img = os.environ.get("GEMINI_AUTO_ANALYZE_IMAGE")

    return BotConfig(
        tribody_base_url=os.environ.get("TRIBODY_BASE_URL", "http://127.0.0.1:8765").strip().rstrip("/"),
        poll_interval_seconds=_safe_int("TRIBODY_POLL_INTERVAL_SECONDS", 15, 5, 3600),
        quota_alert_threshold=_safe_float("TRIBODY_QUOTA_ALERT_THRESHOLD", 20.0, 0.0, 100.0),
        daily_report_time=os.environ.get("DAILY_REPORT_TIME", "21:30").strip(),
        morning_brief_time=os.environ.get("MORNING_BRIEF_TIME", "").strip(),
        weekly_report_time=os.environ.get("WEEKLY_REPORT_TIME", "").strip(),
        primary_provider=primary,
        fallback_providers=fallbacks,
        vision_provider=vision_prov,
        default_style=style,
        llm_timeout_seconds=_safe_float("LLM_TIMEOUT_SECONDS", 45.0, 5.0, 300.0),
        chat_max_history=_safe_int("CHAT_MAX_HISTORY", 24, 2, 100),
        enable_smart_routing=_parse_bool(os.environ.get("ENABLE_SMART_ROUTING"), default=True),
        auto_memory_extract=_parse_bool(os.environ.get("AUTO_MEMORY_EXTRACT"), default=True),
        auto_rag_enabled=_parse_bool(os.environ.get("AUTO_RAG_ENABLED"), default=True),
        feishu_plain_text_chat=_parse_bool(os.environ.get("FEISHU_PLAIN_TEXT_CHAT"), default=True),
        group_chat_mode=group_mode,
        group_chat_cooldown_seconds=_safe_int("GROUP_CHAT_COOLDOWN_SECONDS", 90, 5, 1800),
        group_chat_active_cooldown_seconds=_safe_int("GROUP_CHAT_ACTIVE_COOLDOWN_SECONDS", 15, 3, 600),
        workspace_file_roots=_parse_path_list(os.environ.get("WORKSPACE_FILE_ROOTS")),
        deepseek_api_key=deepseek_key,
        deepseek_api_base=deepseek_base,
        deepseek_model=deepseek_model,
        deepseek_reasoning_model=deepseek_reasoning_model,
        qwen_api_key=qwen_key,
        qwen_api_base=qwen_base,
        qwen_model=qwen_model,
        qwen_reasoning_model=qwen_reasoning_model,
        qwen_vl_model=qwen_vl_model,
        qwen_embedding_model=qwen_embedding_model,
        qwen_enable_search=_parse_bool(os.environ.get("QWEN_ENABLE_SEARCH"), default=True),
        bocha_api_key=os.environ.get("BOCHA_API_KEY", "").strip(),
        bocha_api_base=os.environ.get("BOCHA_API_BASE", "https://api.bochaai.com/v1/web-search").strip(),
        tavily_api_key=os.environ.get("TAVILY_API_KEY", "").strip(),
        tavily_api_base=os.environ.get("TAVILY_API_BASE", "https://api.tavily.com/search").strip(),
        gemini_api_key=gemini_key,
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-helium").strip() or "gemini-helium",
        gemini_thinking_level=thinking_level,
        gemini_transcribe_model=(
            os.environ.get("GEMINI_TRANSCRIBE_MODEL", "gemini-transcribe-1").strip() or "gemini-transcribe-1"
        ),
        gemini_google_search=_parse_bool(os.environ.get("GEMINI_GOOGLE_SEARCH"), default=True),
        gemini_streaming=_parse_bool(os.environ.get("GEMINI_STREAMING"), default=True),
        gemini_timeout_seconds=_safe_float("GEMINI_TIMEOUT_SECONDS", 45.0, 5.0, 300.0),
        gemini_base_url=os.environ.get("GEMINI_BASE_URL", "").strip().rstrip("/"),
        gemini_proxy=os.environ.get("GEMINI_PROXY", "").strip(),
        gemini_auto_transcribe_voice=_parse_bool(os.environ.get("GEMINI_AUTO_TRANSCRIBE_VOICE"), default=True),
        gemini_auto_analyze_image=_parse_bool(raw_auto_img, default=True),
        feishu_enabled=_parse_bool(os.environ.get("FEISHU_ENABLED"), default=True),
        feishu_app_id=os.environ.get("FEISHU_APP_ID", "").strip(),
        feishu_app_secret=os.environ.get("FEISHU_APP_SECRET", "").strip(),
        feishu_report_target_ids=_parse_csv_list(os.environ.get("FEISHU_REPORT_TARGET_IDS")),
        feishu_report_target_type=target_type,
        feishu_allowed_open_ids=set(_parse_csv_list(os.environ.get("FEISHU_ALLOWED_OPEN_IDS"))),
        pushplus_token=os.environ.get("PUSHPLUS_TOKEN", "").strip(),
        serverchan_sendkey=os.environ.get("SERVERCHAN_SENDKEY", "").strip(),
        skills_dir=skills_path,
        memory_vault_dir=vault_path,
        data_dir=data_path,
        log_level=(os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
    )
