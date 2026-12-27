"""飞书官方 WebSocket 长连接双向通道适配器（免公网 IP / 精准 @ / 极简静默出卡 / 群发与精准 @群友 / 爬楼缓存）。"""

from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from ..config import BotConfig
from ..formatter import build_feishu_card
from ..gemini_client import is_audio_filename, is_image_filename
from ..storage import BotStorage
from .base import BaseChannel, IncomingMessage, MessageCallback, OutboundMessage, RouterReply

logger = logging.getLogger(__name__)

_MENTION_PATTERN = re.compile(r"@_user_\d+\s*")
_FEISHU_INTERNAL_LINK_RE = re.compile(
    r"https?://[^\s]*(?:feishu\.cn|larkoffice\.com)",
    flags=re.IGNORECASE,
)
_FORWARD_ACTION_HINTS = ("转发", "转到", "发到群", "发给群", "群里", "艾特", "@")


def is_feishu_share_text(text: str) -> bool:
    """判断纯文本消息是否包含飞书内部动态/文档/圈子分享链接。"""
    return bool(_FEISHU_INTERNAL_LINK_RE.search(text or ""))

MSG_TYPE_LABELS = {
    "text": "文本消息",
    "post": "富文本/动态帖子",
    "interactive": "卡片/动态分享",
    "image": "图片",
    "file": "文件",
    "media": "视频",
    "audio": "语音",
    "merge_forward": "合并转发记录",
    "share_chat": "群分享",
    "share_user": "名片分享",
}


def _extract_mention_fields(item: Any) -> tuple[str, str, str]:
    """从飞书 mention 对象或 dict 中提取 (key, open_id, name)。"""
    if isinstance(item, dict):
        key = str(item.get("key") or "")
        id_obj = item.get("id") or {}
        open_id = str(id_obj.get("open_id") or item.get("open_id") or "")
        name = str(item.get("name") or "")
        return key, open_id, name
    key = str(getattr(item, "key", "") or "")
    id_obj = getattr(item, "id", None)
    open_id = str(getattr(id_obj, "open_id", "") or "") if id_obj is not None else ""
    name = str(getattr(item, "name", "") or "")
    return key, open_id, name


def parse_feishu_text_and_mentions(
    raw_content: str,
    mentions: Any = None,
    bot_open_id: str | None = None,
) -> tuple[str, list[dict[str, str]]]:
    """解析飞书文本 JSON：移除对机器人的 @ 占位符，保留并提取对其他真人的 @姓名 与 open_id。"""
    try:
        parsed = json.loads(raw_content)
        text = str(parsed.get("text") or "")
    except (ValueError, TypeError, AttributeError):
        text = str(raw_content or "")

    mentioned_users: list[dict[str, str]] = []
    if mentions:
        for item in mentions:
            key, open_id, name = _extract_mention_fields(item)
            if bot_open_id and open_id == bot_open_id:
                if key:
                    text = text.replace(key, "")
                continue
            if open_id and name:
                mentioned_users.append({"open_id": open_id, "name": name})
                if key:
                    text = text.replace(key, f"@{name}")
            elif key:
                text = text.replace(key, "")

    cleaned = _MENTION_PATTERN.sub("", text).strip()
    return cleaned, mentioned_users


def clean_feishu_text(raw_content: str) -> str:
    """向后兼容的纯文本清洗函数。"""
    cleaned, _ = parse_feishu_text_and_mentions(raw_content)
    return cleaned


def parse_feishu_post_content(
    raw_content: str,
    *,
    bot_open_id: str | None = None,
) -> dict[str, Any]:
    """解析飞书 post 富文本消息，提取标题、纯文本、嵌入图片(img)与嵌入文件(file/media)。"""
    try:
        parsed = json.loads(raw_content)
    except (ValueError, TypeError):
        return {"title": "", "text": "", "files": [], "images": []}
    if not isinstance(parsed, dict):
        return {"title": "", "text": "", "files": [], "images": []}

    body: dict[str, Any] = parsed
    if "content" not in body:
        for val in parsed.values():
            if isinstance(val, dict) and "content" in val:
                body = val
                break

    title = str(body.get("title") or "").strip()
    blocks = body.get("content") or []
    lines: list[str] = []
    files: list[dict[str, str]] = []
    images: list[dict[str, str]] = []

    if isinstance(blocks, list):
        for para in blocks:
            if not isinstance(para, list):
                continue
            seg_texts: list[str] = []
            for elem in para:
                if not isinstance(elem, dict):
                    continue
                tag = str(elem.get("tag") or "").lower()
                if tag == "text":
                    t = str(elem.get("text") or "")
                    if t:
                        seg_texts.append(t)
                elif tag == "a":
                    t = str(elem.get("text") or elem.get("href") or "")
                    if t:
                        seg_texts.append(t)
                elif tag == "at":
                    uid = str(elem.get("user_id") or "")
                    if bot_open_id and uid == bot_open_id:
                        continue
                    uname = str(elem.get("user_name") or "").strip()
                    if uname:
                        seg_texts.append(f"@{uname}")
                elif tag == "img":
                    ikey = str(elem.get("image_key") or "").strip()
                    if ikey:
                        images.append({"image_key": ikey})
                elif tag in ("file", "media"):
                    fkey = str(elem.get("file_key") or "").strip()
                    if fkey:
                        fname = str(elem.get("file_name") or "").strip() or "附件文件"
                        files.append({"file_key": fkey, "file_name": fname, "resource_type": "file"})
            line = "".join(seg_texts).strip()
            if line:
                lines.append(line)

    combined = _MENTION_PATTERN.sub("", "\n".join(lines)).strip()
    return {"title": title, "text": combined, "files": files, "images": images}


def is_bot_mentioned(mentions: Any, bot_open_id: str | None) -> bool:
    """判断群聊消息是否真正 @ 了本机器人（防群友互相 @ 误触）。"""
    if not mentions:
        return False
    if not bot_open_id:
        return True
    for item in mentions:
        _, open_id, _ = _extract_mention_fields(item)
        if open_id == bot_open_id:
            return True
    return False


class FeishuChannel(BaseChannel):
    """基于 lark-oapi 官方长连接模式的飞书双向机器人通道。"""

    name = "feishu"

    def __init__(self, config: BotConfig, storage: BotStorage) -> None:
        self.config = config
        self.storage = storage
        self._api_client: Any = None
        self._ws_client: Any = None
        self._bot_open_id: str | None = None
        self._bot_name: str = "小鸡"
        self._tenant_token: str = ""
        self._tenant_token_expire_at: float = 0.0
        self.connected: bool = False
        self._http = httpx.Client(
            timeout=httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0),
            limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
        )
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="feishu-worker")
        self._on_message: MessageCallback | None = None

    @property
    def enabled(self) -> bool:
        return self.config.feishu_ready

    def _ensure_api_client(self) -> Any:
        if self._api_client is not None:
            return self._api_client
        import lark_oapi as lark  # type: ignore

        self._api_client = (
            lark.Client.builder()
            .app_id(self.config.feishu_app_id)
            .app_secret(self.config.feishu_app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        return self._api_client

    def _get_tenant_access_token(self) -> str:
        now = time.monotonic()
        if self._tenant_token and now < self._tenant_token_expire_at:
            return self._tenant_token
        resp = self._http.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={
                "app_id": self.config.feishu_app_id,
                "app_secret": self.config.feishu_app_secret,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        token = str(data.get("tenant_access_token") or "")
        expire = int(data.get("expire") or 7200)
        if token:
            self._tenant_token = token
            self._tenant_token_expire_at = now + max(60, expire - 300)
        return token

    def _fetch_bot_identity(self) -> None:
        """启动时获取机器人自身的 open_id 与名称，用于群聊精准识别 @。"""
        try:
            token = self._get_tenant_access_token()
            if not token:
                return
            info_resp = self._http.get(
                "https://open.feishu.cn/open-apis/bot/v3/info",
                headers={"Authorization": f"Bearer {token}"},
            )
            info_resp.raise_for_status()
            bot = info_resp.json().get("bot") or {}
            if bot.get("open_id"):
                self._bot_open_id = str(bot["open_id"])
            if bot.get("app_name"):
                self._bot_name = str(bot["app_name"])
            logger.info("已识别飞书机器人身份：%s（open_id=%s）", self._bot_name, self._bot_open_id)
        except Exception as exc:
            logger.warning("获取机器人自身 open_id 失败（群聊将退化为任意 @ 触发）：%s", exc)

    # --- 群列表、群成员与精准 @指定群友 ---

    def list_groups(self) -> list[dict[str, str]]:
        """拉取机器人所在的全部飞书群（实时 API + 本地缓存双保险）。"""
        merged: dict[str, dict[str, str]] = {}

        if self.enabled:
            try:
                token = self._get_tenant_access_token()
                if token:
                    resp = self._http.get(
                        "https://open.feishu.cn/open-apis/im/v1/chats",
                        params={"page_size": 50},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if resp.status_code == 200:
                        body = resp.json()
                        if body.get("code") == 0:
                            items = (body.get("data") or {}).get("items") or []
                            for item in items:
                                cid = str(item.get("chat_id") or "").strip()
                                name = str(item.get("name") or "").strip() or cid
                                if cid:
                                    self.storage.upsert_known_group(cid, name)
                                    merged[cid] = {"chat_id": cid, "name": name}
            except Exception as exc:
                logger.debug("拉取飞书群列表 API 失败，回退本地缓存：%s", exc)

        for row in self.storage.list_known_groups():
            cid = row["chat_id"]
            if cid not in merged:
                merged[cid] = {"chat_id": cid, "name": row["name"] or cid}

        return list(merged.values())

    def resolve_group(self, query: str) -> dict[str, str]:
        """按序号、chat_id 或群名关键词解析目标群。"""
        q = query.strip()
        groups = self.list_groups()
        if not q:
            if len(groups) == 1:
                return groups[0]
            raise ValueError("请指定目标群名称、序号或 chat_id（可先发 `/群列表` 查看）。")

        if q.isdigit():
            idx = int(q) - 1
            if 0 <= idx < len(groups):
                return groups[idx]
            raise ValueError(f"群序号 `{q}` 超出范围（当前共有 {len(groups)} 个已知群，发送 `/群列表` 查看）。")

        q_lower = q.lower()
        for g in groups:
            if g["chat_id"] == q or g["name"].lower() == q_lower:
                return g

        matched = [g for g in groups if q_lower in g["name"].lower()]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            names = "、".join(f"{g['name']}({g['chat_id']})" for g in matched[:5])
            raise ValueError(f"匹配到多个包含「{q}」的群：{names}，请提供更精确的群名或序号。")

        if q.startswith("oc_"):
            return {"chat_id": q, "name": q}

        # 如果只加入了一个群，且用户泛称“群里”/“群”，智能匹配该唯一群
        if len(groups) == 1 and q_lower in ("群", "群里", "那个群", "当前群", "默认群"):
            return groups[0]

        available = "、".join(g["name"] for g in groups[:8]) if groups else "暂无（请先把机器人拉进群）"
        raise ValueError(f"未找到名为「{q}」的飞书群。当前已知群：{available}")

    def list_group_members(self, chat_id: str) -> list[dict[str, str]]:
        """获取群成员列表（优先飞书 API，若缺权限自动回退本地 known_users 缓存）。"""
        merged: dict[str, dict[str, str]] = {}
        if self.enabled and chat_id:
            try:
                token = self._get_tenant_access_token()
                if token:
                    resp = self._http.get(
                        f"https://open.feishu.cn/open-apis/im/v1/chats/{chat_id}/members",
                        params={"member_id_type": "open_id", "page_size": 50},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if resp.status_code == 200:
                        body = resp.json()
                        if body.get("code") == 0:
                            for m in (body.get("data") or {}).get("items") or []:
                                oid = str(m.get("member_id") or "").strip()
                                name = str(m.get("name") or "").strip()
                                if oid and name:
                                    self.storage.upsert_known_user(oid, name)
                                    merged[oid] = {"open_id": oid, "name": name}
            except Exception as exc:
                logger.debug("拉取群成员列表失败，回退本地用户缓存：%s", exc)

        for row in self.storage.list_known_users():
            oid = row["open_id"]
            if oid not in merged:
                merged[oid] = {"open_id": oid, "name": row["name"]}

        return list(merged.values())

    def resolve_users(self, chat_id: str, queries: list[str]) -> tuple[list[dict[str, str]], list[str]]:
        """按姓名关键词或 open_id 解析要 @ 的群成员，返回 (已匹配列表, 未匹配列表)。"""
        candidates = self.list_group_members(chat_id)
        resolved: list[dict[str, str]] = []
        missing: list[str] = []
        seen: set[str] = set()

        for raw in queries:
            q = str(raw).lstrip("@").strip()
            if not q:
                continue
            q_lower = q.lower()
            hit: dict[str, str] | None = None
            for u in candidates:
                if u["open_id"] == q or u["name"].lower() == q_lower:
                    hit = u
                    break
            if hit is None:
                for u in candidates:
                    if q_lower in u["name"].lower() or u["name"].lower() in q_lower:
                        hit = u
                        break
            if hit is None and q.startswith("ou_"):
                hit = {"open_id": q, "name": q}

            if hit is not None:
                if hit["open_id"] not in seen:
                    seen.add(hit["open_id"])
                    resolved.append(hit)
            else:
                missing.append(q)

        return resolved, missing

    # --- 主动推送与私聊代发群消息 ---

    def _resolve_report_targets(self) -> list[tuple[str, str]]:
        targets: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        for row in self.storage.list_report_targets("feishu"):
            pair = (row["target_type"], row["target_id"])
            if pair not in seen:
                seen.add(pair)
                targets.append(pair)

        for target_id in self.config.feishu_report_target_ids:
            pair = (self.config.feishu_report_target_type, target_id)
            if pair not in seen:
                seen.add(pair)
                targets.append(pair)

        if not targets:
            last_open_id = self.storage.get_kv("last_feishu_open_id")
            if last_open_id:
                targets.append(("open_id", last_open_id))

        return targets

    def send_to_target(self, target_type: str, target_id: str, message: OutboundMessage) -> bool:
        if not self.enabled:
            return False
        try:
            from lark_oapi.api.im.v1 import (  # type: ignore
                CreateMessageRequest,
                CreateMessageRequestBody,
            )

            client = self._ensure_api_client()
            card_json = json.dumps(
                build_feishu_card(message.title, message.content, template=message.card_template),
                ensure_ascii=False,
            )
            req = (
                CreateMessageRequest.builder()
                .receive_id_type(target_type)
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(target_id)
                    .msg_type("interactive")
                    .content(card_json)
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message.create(req)
            if resp.success():
                logger.info("飞书卡片推送成功（%s=%s）：%s", target_type, target_id, message.title)
                return True
            logger.warning(
                "飞书卡片推送失败（%s=%s）：code=%s msg=%s",
                target_type,
                target_id,
                resp.code,
                resp.msg,
            )
            return False
        except Exception as exc:
            logger.warning("飞书定向推送异常：%s", exc)
            return False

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
        """向指定飞书群发送文本或公告卡片（支持 @所有人 与按姓名/open_id 精准 @群友）。"""
        if not self.enabled:
            return {"ok": False, "error": "飞书通道未启用"}
        clean = content.strip()
        if not clean:
            raise ValueError("发送内容不能为空。")

        resolved_users: list[dict[str, str]] = []
        missing_users: list[str] = []
        if at_users:
            resolved_users, missing_users = self.resolve_users(chat_id, at_users)

        if as_card:
            prefix_parts: list[str] = []
            if at_all:
                prefix_parts.append("<at id=all></at>")
            for u in resolved_users:
                prefix_parts.append(f"<at id={u['open_id']}></at>")
            body = (" ".join(prefix_parts) + "\n\n" + clean) if prefix_parts else clean
            ok = self.send_to_target(
                "chat_id",
                chat_id,
                OutboundMessage(title=title or f"{self._bot_name} · 群通知", content=body, card_template=card_template),
            )
            return {"ok": ok, "mentioned": resolved_users, "missing_users": missing_users}

        try:
            from lark_oapi.api.im.v1 import (  # type: ignore
                CreateMessageRequest,
                CreateMessageRequestBody,
            )

            client = self._ensure_api_client()
            prefix_parts = []
            if at_all:
                prefix_parts.append('<at user_id="all">所有人</at>')
            for u in resolved_users:
                prefix_parts.append(f'<at user_id="{u["open_id"]}">{u["name"]}</at>')
            final_text = (" ".join(prefix_parts) + " " + clean) if prefix_parts else clean

            req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("text")
                    .content(json.dumps({"text": final_text}, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message.create(req)
            if resp.success():
                logger.info("飞书群消息发送成功（chat_id=%s, mentioned=%s）", chat_id, [u["name"] for u in resolved_users])
                return {"ok": True, "mentioned": resolved_users, "missing_users": missing_users}
            logger.warning("飞书群消息发送失败（chat_id=%s）：code=%s msg=%s", chat_id, resp.code, resp.msg)
            return {"ok": False, "error": f"飞书接口报错：{resp.code} {resp.msg}"}
        except Exception as exc:
            logger.warning("飞书群消息发送异常：%s", exc)
            return {"ok": False, "error": str(exc)}

    def forward_message(self, source_message_id: str, target_chat_id: str) -> dict[str, Any]:
        """调用飞书官方 im.v1.message.forward 将已收到的动态/卡片/图片/帖子原样转发到指定群。"""
        if not self.enabled:
            return {"ok": False, "error": "飞书通道未启用"}
        src_id = source_message_id.strip()
        cid = target_chat_id.strip()
        if not src_id or not cid:
            return {"ok": False, "error": "缺少源消息 ID 或目标群 ID"}
        try:
            from lark_oapi.api.im.v1 import (  # type: ignore
                ForwardMessageRequest,
                ForwardMessageRequestBody,
            )

            client = self._ensure_api_client()
            req = (
                ForwardMessageRequest.builder()
                .message_id(src_id)
                .receive_id_type("chat_id")
                .request_body(
                    ForwardMessageRequestBody.builder()
                    .receive_id(cid)
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message.forward(req)
            if resp.success():
                logger.info("飞书原样转发成功（%s -> chat_id=%s）", src_id, cid)
                return {"ok": True}
            logger.warning("飞书原样转发失败（%s -> %s）：code=%s msg=%s", src_id, cid, resp.code, resp.msg)
            return {"ok": False, "error": f"飞书转发接口返回错误：{resp.code} {resp.msg}"}
        except Exception as exc:
            logger.warning("飞书原样转发异常：%s", exc)
            return {"ok": False, "error": str(exc)}

    def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "file",
    ) -> bytes:
        """下载飞书消息中的图片/语音/文件资源字节流（resource_type 为 'image' 或 'file'）。"""
        if not self.enabled:
            raise ValueError("飞书通道未启用，无法下载资源。")
        if not message_id or not file_key:
            raise ValueError("缺少消息 ID 或资源 file_key。")
        token = self._get_tenant_access_token()
        if not token:
            raise ValueError("获取飞书访问凭证失败。")
        url = f"https://open.feishu.cn/open-apis/im/v1/messages/{message_id}/resources/{file_key}"
        resp = self._http.get(
            url,
            params={"type": resource_type},
            headers={"Authorization": f"Bearer {token}"},
            timeout=45.0,
        )
        if resp.status_code != 200:
            raise ValueError(f"下载飞书资源失败（HTTP {resp.status_code}）：{resp.text[:200]}")
        return resp.content

    def download_message_file(self, message_id: str, file_key: str) -> bytes:
        """下载飞书消息中的文件资源字节流（向后兼容入口）。"""
        return self.download_message_resource(message_id, file_key, resource_type="file")

    def send_poll_card(
        self,
        chat_id: str,
        topic: str,
        options: list[str],
        creator: str = "",
    ) -> dict[str, Any]:
        """向目标飞书群发送一张结构化群投票卡片。"""
        clean_opts = [str(o).strip() for o in options if str(o).strip()]
        if not topic.strip() or len(clean_opts) < 2:
            raise ValueError("发起投票需要提供主题和至少 2 个选项。")
        lines = [f"**主题：{topic.strip()}**", ""]
        for idx, opt in enumerate(clean_opts, start=1):
            lines.append(f"**{idx}.** {opt}")
        lines.append("")
        who = f"发起人：{creator} · " if creator else ""
        lines.append(f"> {who}大家直接在群里回复对应序号即可表态！")
        ok = self.send_to_target(
            "chat_id",
            chat_id,
            OutboundMessage(
                title="群投票 · 请大家表态",
                content="\n".join(lines),
                card_template="indigo",
            ),
        )
        return {"ok": ok, "topic": topic.strip(), "options": clean_opts}

    def send_report(self, message: OutboundMessage) -> bool:
        if not self.enabled:
            return False

        targets = self._resolve_report_targets()
        if not targets:
            logger.info(
                "飞书尚无主动播报目标：请在群里发 `@%s /绑定播报群`，或先私聊机器人发一条消息。",
                self._bot_name,
            )
            return False

        any_ok = False
        for target_type, target_id in targets:
            ok = self.send_to_target(target_type, target_id, message)
            any_ok = any_ok or ok
        return any_ok

    # --- 极简卡片回复（无“思考中…”占位刷屏，处理完直接出最终结果） ---

    def _reply_card(
        self,
        message_id: str,
        title: str,
        markdown_body: str,
        template: str = "blue",
        footer_note: str | None = None,
    ) -> str | None:
        from lark_oapi.api.im.v1 import (  # type: ignore
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        client = self._ensure_api_client()
        card_json = json.dumps(
            build_feishu_card(title, markdown_body, template=template, footer_note=footer_note),
            ensure_ascii=False,
        )
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(card_json)
                .build()
            )
            .build()
        )
        resp = client.im.v1.message.reply(req)
        if resp.success():
            data = getattr(resp, "data", None)
            return str(getattr(data, "message_id", "") or "") or None
        logger.warning("飞书回复卡片失败：code=%s msg=%s", resp.code, resp.msg)
        return None

    def _process_incoming_async(
        self,
        message_id: str,
        incoming: IncomingMessage,
    ) -> None:
        try:
            if self._on_message is None:
                return
            stripped = incoming.text.lstrip("\ufeff").strip()
            reply: RouterReply = self._on_message(incoming)
            final_title = self._bot_name if reply.title == "小鸡" else reply.title
            footer = (
                f"{self._bot_name} · {self.config.active_model_label} · 发 /帮助 看全部功能"
                if not stripped.startswith(("/", "／"))
                else None
            )
            self._reply_card(
                message_id,
                title=final_title,
                markdown_body=reply.content,
                template=reply.card_template,
                footer_note=footer,
            )
        except Exception as exc:
            logger.exception("处理飞书消息异常：%s", exc)
            try:
                self._reply_card(
                    message_id,
                    title="处理异常",
                    markdown_body=f"处理消息时发生异常：{exc}",
                    template="red",
                )
            except Exception:
                pass

    def _record_staged_attachment_turn(self, session_id: str, kind: str, name: str) -> None:
        """将已收到附件的事实轻量写入对话历史，避免多轮对话上下文滞后误导模型。"""
        try:
            self.storage.append_message(
                session_id,
                "user",
                f"[已发送{kind}：{name}]",
                max_history=self.config.chat_max_history,
            )
            self.storage.append_message(
                session_id,
                "assistant",
                f"已收到并暂存{kind}《{name}》，可直接让我读取、分析或总结。",
                max_history=self.config.chat_max_history,
            )
        except Exception as exc:
            logger.debug("写入附件暂存历史记录失败（忽略）：%s", exc)

    def _handle_message_event(self, data: Any) -> None:
        """接收飞书 im.message.receive_v1 事件（自动记住被 @ 群友 + 群聊爬楼缓存 + 精准 @ 响应）。"""
        try:
            event = data.event
            message = event.message
            sender = event.sender

            message_id = str(getattr(message, "message_id", "") or "")
            chat_id = str(getattr(message, "chat_id", "") or "")
            chat_type = str(getattr(message, "chat_type", "") or "")
            msg_type = str(getattr(message, "message_type", "") or "")
            sender_id_obj = getattr(sender, "sender_id", None)
            open_id = str(getattr(sender_id_obj, "open_id", "") or "")

            if not message_id:
                return

            dedup_key = f"feishu_msg:{message_id}"
            if self.storage.has_event(dedup_key):
                return
            self.storage.mark_event(dedup_key, category="feishu_incoming")

            mentions = getattr(message, "mentions", None) or []
            sender_label = f"成员-{open_id[-4:]}" if len(open_id) >= 4 else "群成员"
            cleaned_text = ""
            mentioned_users: list[dict[str, str]] = []
            if msg_type == "text":
                cleaned_text, mentioned_users = parse_feishu_text_and_mentions(
                    str(getattr(message, "content", "") or ""),
                    mentions=mentions,
                    bot_open_id=self._bot_open_id,
                )
                # 自动缓存消息里提及过的任何群友，后续无需额外权限也能精准高亮 @他们
                for u in mentioned_users:
                    self.storage.upsert_known_user(u["open_id"], u["name"])

            if chat_type == "group":
                if chat_id:
                    self.storage.upsert_known_group(chat_id)
                if msg_type == "text" and cleaned_text and not cleaned_text.startswith(("/总结", "／总结")):
                    self.storage.append_group_message(chat_id, sender_label, cleaned_text)

                if not is_bot_mentioned(mentions, self._bot_open_id):
                    return
            else:
                if self.config.feishu_allowed_open_ids and open_id not in self.config.feishu_allowed_open_ids:
                    logger.warning("拦截非白名单私聊用户 open_id=%s", open_id)
                    self._executor.submit(
                        self._reply_card,
                        message_id,
                        "访问提示",
                        f"当前私聊已开启白名单保护，你的 `open_id` 为 `{open_id}`，请联系管理员放行。",
                        "orange",
                    )
                    return
                if open_id:
                    self.storage.set_kv("last_feishu_open_id", open_id)

            session_id = f"feishu:{chat_id or open_id}"

            if msg_type == "text" and chat_type != "group" and is_feishu_share_text(cleaned_text):
                self.storage.set_kv(
                    f"last_forwardable_msg:{session_id}",
                    json.dumps({"message_id": message_id, "msg_type": "feishu_share"}, ensure_ascii=False),
                )
                # 若消息本身只是分享了一条飞书动态/圈子链接（不含转发指令），直接暂存提示，避免模型去硬爬登录页
                if not cleaned_text.startswith(("/", "／")) and not any(h in cleaned_text for h in _FORWARD_ACTION_HINTS):
                    self._executor.submit(
                        self._reply_card,
                        message_id,
                        "已暂存这条飞书动态",
                        (
                            "已记住你分享的这条 **飞书动态链接**。\n\n"
                            "- 直接发送 **`/转发`**（或 `/转发 <群名>`）即可原样转发到群里；\n"
                            "- 或直接跟我说 *“转到群里，顺便 `@某人` 看看”*。"
                        ),
                        "green",
                    )
                    return

            if msg_type != "text":
                # 私聊收到动态/卡片/图片/文件/富文本/合并转发等消息时自动暂存
                if chat_type != "group":
                    self.storage.set_kv(
                        f"last_forwardable_msg:{session_id}",
                        json.dumps({"message_id": message_id, "msg_type": msg_type}, ensure_ascii=False),
                    )
                    received_at = time.strftime("%Y-%m-%d %H:%M:%S")
                    if msg_type == "post":
                        post_info = parse_feishu_post_content(
                            str(getattr(message, "content", "") or ""),
                            bot_open_id=self._bot_open_id,
                        )
                        post_text = str(post_info.get("text") or "").strip()
                        post_title = str(post_info.get("title") or "").strip()
                        post_files = post_info.get("files") or []
                        post_images = post_info.get("images") or []

                        if post_files:
                            pf = post_files[-1]
                            fname = str(pf.get("file_name") or "附件文件")
                            fkey = str(pf.get("file_key") or "")
                            payload_json = json.dumps(
                                {
                                    "message_id": message_id,
                                    "file_key": fkey,
                                    "file_name": fname,
                                    "resource_type": "file",
                                    "received_at": received_at,
                                },
                                ensure_ascii=False,
                            )
                            self.storage.set_kv(f"last_file_msg:{session_id}", payload_json)
                            if is_audio_filename(fname):
                                self.storage.set_kv(f"last_audio_msg:{session_id}", payload_json)
                            elif is_image_filename(fname):
                                self.storage.set_kv(f"last_image_msg:{session_id}", payload_json)
                            self._record_staged_attachment_turn(session_id, "文件", fname)
                            if post_text and self._on_message is not None:
                                auto_msg = IncomingMessage(
                                    session_id=session_id,
                                    text=f"/读文件 {post_text}",
                                    sender_id=open_id,
                                    chat_id=chat_id,
                                    chat_type=chat_type or "p2p",
                                    channel="feishu",
                                )
                                self._executor.submit(self._process_incoming_async, message_id, auto_msg)
                                return
                            self._executor.submit(
                                self._reply_card,
                                message_id,
                                f"已收到文件：{fname}",
                                (
                                    f"已暂存文件 **`{fname}`**（支持 PDF / Word / Excel / TXT / MD / CSV）：\n\n"
                                    "- 发送 **`/读文件 [提问]`** 或直接说 *“帮我总结这个文件”* → 提炼核心要点、图表与行动项；\n"
                                    "- 发送 **`/转发`** 或说 *“转到群里”* → 原样转发到群。"
                                ),
                                "green",
                            )
                            return

                        if post_images:
                            pimg = post_images[-1]
                            ikey = str(pimg.get("image_key") or "")
                            self.storage.set_kv(
                                f"last_image_msg:{session_id}",
                                json.dumps(
                                    {
                                        "message_id": message_id,
                                        "image_key": ikey,
                                        "file_key": ikey,
                                        "resource_type": "image",
                                        "received_at": received_at,
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                            self._record_staged_attachment_turn(session_id, "图片", "图片/截图")
                            if (
                                self.config.vision_ready
                                and self._on_message is not None
                                and (post_text or self.config.gemini_auto_analyze_image)
                            ):
                                cmd_text = f"/看图 {post_text}".strip()
                                auto_msg = IncomingMessage(
                                    session_id=session_id,
                                    text=cmd_text,
                                    sender_id=open_id,
                                    chat_id=chat_id,
                                    chat_type=chat_type or "p2p",
                                    channel="feishu",
                                )
                                self._executor.submit(self._process_incoming_async, message_id, auto_msg)
                                return
                            self._executor.submit(
                                self._reply_card,
                                message_id,
                                "已收到图片",
                                (
                                    "已暂存这张 **图片**：\n\n"
                                    "- 发送 **`/看图 [提问]`** 或直接问我（如 *“提取图里文字”* / *“解释报错”*）→ 多模态识图；\n"
                                    "- 发送 **`/转发 [群名]`** 或说 *“转到群里”* → 原样转发图片到群。"
                                ),
                                "green",
                            )
                            return

                        # 无附件、无标题且不含飞书动态链接的纯富文本消息，直接按正常文字对话处理
                        if not post_title and post_text and not is_feishu_share_text(post_text) and self._on_message is not None:
                            incoming_post = IncomingMessage(
                                session_id=session_id,
                                text=post_text,
                                sender_id=open_id,
                                chat_id=chat_id,
                                chat_type=chat_type or "p2p",
                                channel="feishu",
                            )
                            self._executor.submit(self._process_incoming_async, message_id, incoming_post)
                            return

                    if msg_type == "image":
                        try:
                            img_meta = json.loads(str(getattr(message, "content", "") or "{}"))
                        except ValueError:
                            img_meta = {}
                        image_key = str(img_meta.get("image_key") or "")
                        if image_key:
                            self.storage.set_kv(
                                f"last_image_msg:{session_id}",
                                json.dumps(
                                    {
                                        "message_id": message_id,
                                        "image_key": image_key,
                                        "file_key": image_key,
                                        "resource_type": "image",
                                        "received_at": received_at,
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                            self._record_staged_attachment_turn(session_id, "图片", "图片/截图")
                            if (
                                self.config.vision_ready
                                and self.config.gemini_auto_analyze_image
                                and self._on_message is not None
                            ):
                                auto_msg = IncomingMessage(
                                    session_id=session_id,
                                    text="/看图",
                                    sender_id=open_id,
                                    chat_id=chat_id,
                                    chat_type=chat_type or "p2p",
                                    channel="feishu",
                                )
                                self._executor.submit(self._process_incoming_async, message_id, auto_msg)
                                return
                        self._executor.submit(
                            self._reply_card,
                            message_id,
                            "已收到图片",
                            (
                                "已暂存这张 **图片**：\n\n"
                                "- 发送 **`/看图 [提问]`** 或直接问我（如 *“提取图里文字”* / *“解释报错”*）→ 千问 VL / Gemini 多模态识图；\n"
                                "- 发送 **`/转发 [群名]`** 或说 *“转到群里”* → 原样转发图片到群。"
                            ),
                            "green",
                        )
                        return

                    if msg_type == "audio":
                        try:
                            audio_meta = json.loads(str(getattr(message, "content", "") or "{}"))
                        except ValueError:
                            audio_meta = {}
                        file_key = str(audio_meta.get("file_key") or "")
                        if file_key:
                            self.storage.set_kv(
                                f"last_audio_msg:{session_id}",
                                json.dumps(
                                    {
                                        "message_id": message_id,
                                        "file_key": file_key,
                                        "file_name": "feishu_voice.ogg",
                                        "resource_type": "file",
                                        "received_at": received_at,
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                            self._record_staged_attachment_turn(session_id, "语音", "feishu_voice.ogg")
                            if (
                                self.config.gemini_ready
                                and self.config.gemini_auto_transcribe_voice
                                and self._on_message is not None
                            ):
                                auto_msg = IncomingMessage(
                                    session_id=session_id,
                                    text="/转文字",
                                    sender_id=open_id,
                                    chat_id=chat_id,
                                    chat_type=chat_type or "p2p",
                                    channel="feishu",
                                )
                                self._executor.submit(self._process_incoming_async, message_id, auto_msg)
                                return
                        self._executor.submit(
                            self._reply_card,
                            message_id,
                            "已收到语音",
                            (
                                "已暂存这条 **语音消息**：\n\n"
                                "- 发送 **`/转文字 [整理要求]`** → Gemini Transcribe 1 高精度转写并提炼要点；\n"
                                "- 发送 **`/转发 [群名]`** → 原样转发到群。"
                            ),
                            "green",
                        )
                        return

                    if msg_type == "file":
                        try:
                            file_meta = json.loads(str(getattr(message, "content", "") or "{}"))
                        except ValueError:
                            file_meta = {}
                        file_key = str(file_meta.get("file_key") or "")
                        file_name = str(file_meta.get("file_name") or "未命名文件")
                        if file_key:
                            payload_json = json.dumps(
                                {
                                    "message_id": message_id,
                                    "file_key": file_key,
                                    "file_name": file_name,
                                    "resource_type": "file",
                                    "received_at": received_at,
                                },
                                ensure_ascii=False,
                            )
                            self.storage.set_kv(f"last_file_msg:{session_id}", payload_json)
                            self._record_staged_attachment_turn(session_id, "文件", file_name)
                            if is_audio_filename(file_name):
                                self.storage.set_kv(f"last_audio_msg:{session_id}", payload_json)
                                self._executor.submit(
                                    self._reply_card,
                                    message_id,
                                    f"已收到音频：{file_name}",
                                    (
                                        f"已暂存音频文件 **`{file_name}`**：\n\n"
                                        "- 发送 **`/转文字 [整理要求]`** 或说 *“帮我转写并整理成会议纪要”* → Gemini Transcribe 1 精准转文字；\n"
                                        "- 发送 **`/转发`** → 原样转发到群。"
                                    ),
                                    "green",
                                )
                                return
                            if is_image_filename(file_name):
                                self.storage.set_kv(f"last_image_msg:{session_id}", payload_json)
                                self._executor.submit(
                                    self._reply_card,
                                    message_id,
                                    f"已收到图片文件：{file_name}",
                                    (
                                        f"已暂存图片 **`{file_name}`**：\n\n"
                                        "- 发送 **`/看图 [提问]`** 或直接提问 → Gemini 多模态识图；\n"
                                        "- 发送 **`/转发`** → 原样转发到群。"
                                    ),
                                    "green",
                                )
                                return
                        self._executor.submit(
                            self._reply_card,
                            message_id,
                            f"已收到文件：{file_name}",
                            (
                                f"已暂存文件 **`{file_name}`**（PDF 支持 Gemini 原图/扫描件直读，另支持 Word / Excel / TXT / MD / CSV）：\n\n"
                                "- 发送 **`/读文件 [提问]`** 或说 *“帮我总结这个文件”* → 提炼核心要点、图表与行动项；\n"
                                "- 发送 **`/转发`** 或说 *“转到群里”* → 原样转发该文件到群。"
                            ),
                            "green",
                        )
                        return

                    label = MSG_TYPE_LABELS.get(msg_type, f"消息({msg_type})")
                    self._executor.submit(
                        self._reply_card,
                        message_id,
                        f"已暂存这条{label}",
                        (
                            f"已记住你发来的这条 **{label}**。\n\n"
                            "- 直接发送 **`/转发`**（或 `/转发 <群名>`）即可原样转发到群里；\n"
                            "- 也可以直接跟我说 *“把刚才那条转到群里，顺便 `@某人` 看看”*。"
                        ),
                        "green",
                    )
                    return

                self._executor.submit(
                    self._reply_card,
                    message_id,
                    self._bot_name,
                    "群内当前仅支持文本消息与快捷指令；如需原样转发动态/图片到群，请先在私聊发给我再说“转到群里”。",
                    "orange",
                )
                return

            incoming = IncomingMessage(
                session_id=session_id,
                text=cleaned_text,
                sender_id=open_id,
                sender_name=sender_label if chat_type == "group" else "",
                chat_id=chat_id,
                chat_type=chat_type or "p2p",
                channel="feishu",
            )
            logger.info("收到飞书消息（open_id=%s, chat_type=%s）：%s", open_id, chat_type, cleaned_text[:80])
            self._executor.submit(self._process_incoming_async, message_id, incoming)
        except Exception:
            logger.exception("解析飞书消息事件失败")

    def start(self, on_message: MessageCallback) -> None:
        if not self.enabled:
            logger.info("飞书通道未启用或未配置凭据，跳过长连接启动。")
            return

        import lark_oapi as lark  # type: ignore

        self._on_message = on_message
        self._ensure_api_client()
        self._fetch_bot_identity()
        self.list_groups()

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._handle_message_event)
            .build()
        )
        self._ws_client = lark.ws.Client(
            self.config.feishu_app_id,
            self.config.feishu_app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )
        self.connected = True
        logger.info("正在建立飞书官方 WebSocket 长连接（免公网服务器）...")
        try:
            self._ws_client.start()
        finally:
            self.connected = False

    def stop(self) -> None:
        self.connected = False
        self._executor.shutdown(wait=False)
        try:
            self._http.close()
        except Exception:
            pass
