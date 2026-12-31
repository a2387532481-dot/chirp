"""统一消息路由器（零延迟快捷指令 + 群发 + 定时提醒 + 联网/速读 + 群爬楼总结 + 流式大模型分发）。"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from .channels.base import IncomingMessage, RouterReply
from .config import BotConfig
from .doc_reader import extract_document_full_text, extract_document_text
from .gemini_client import is_audio_filename, is_image_filename
from .group_decider import GROUP_MODE_LABELS, resolve_group_mode
from .model_router import STYLE_LABELS, resolve_style_key
from .formatter import (
    format_daily_report,
    format_decisions_report,
    format_notes_list,
    format_quotas_report,
    format_status_report,
)
from .llm_brain import LLMBrain
from .memory_reader import MemoryVaultReader
from .rss_reader import build_rss_digest
from .storage import BotStorage
from .tribody_client import TriBodyClient, TriBodyUnavailableError
from .web_tools import fetch_weather, fetch_webpage, format_search_results, smart_web_search, web_search

logger = logging.getLogger(__name__)

HELP_TEXT = """**小鸡 · CHIRP（v2.2.2 · 通义千问主力 + 博查/Tavily 专业联网 + 免 @ 群聊识图读表）**

**真正动手干实事（直接用自然语言说即可）**
- **建多维表格 / Excel**：直接说*“帮我建一个竞品对比多维表格”* → 优先建飞书多维表，无权限自动生成标准 `.xlsx` 发回聊天框（点「导入为多维表格」3 秒上云）
- **写文档 / Word**：直接说*“把这套方案做成 Word 文档发我”* → 自动生成排版好的 `.docx`（或飞书云文档）
- **画中文数据图表**：直接说*“把这几个渠道成交额画成排行图/折线图”* → 直接渲染高清 `.png` 发图
- **表格精准统计**：发一个 `.xlsx`/`.csv` 后说*“按类目求和并导出前 10”* → 100% 精确计算并回传新表
- **远程从电脑取文件**：直接说*“把我电脑里的简历 PDF 发过来”* → 白名单安全检索并直发飞书

**群聊免 @ 模式与权限体检**
- `/群聊模式 [智能|活跃|仅艾特]` — 按群切换免 @ 参与活跃度（群里直接说“小鸡安静点 / 活跃点”也能切）
- `/体检` — 一键探测当前飞书应用实际具备哪些 API 权限（免 @ 群消息、发文件、群列表等）

**快慢双脑、模型切换、人设风格与 Skills**
- `/模型 [auto|qwen|deepseek|gemini]` — 一键热切换主力大脑（日常聊吃喝玩乐与中文联网推荐 `qwen`）
- `/风格 [自然|职场|犀利|朋友]` · `/统计 [天数]`
- `/技能列表` · `/技能 <名> <内容>` · `/开启技能 <名>` · `/关闭技能 <名>`

**长期记忆、个人知识库 RAG 与多模态**
- `/记住 [#分类] <内容>` · `/记忆` · `/忘掉 <编号>` · `/问知识库 <问题>`
- `/看图 [提问]` · `/转文字 [要求]` · `/读文件 [提问]`

**情报早报、周报、群聊遥控与待办**
- `/早报` · `/周报 [天数]` · `/订阅 <名称> <RSS链接>` · `/订阅列表` · `/取消订阅 <编号>`
- `/群列表` · `/发群 <群名或序号> <内容>` · `/转发 [群名]` · `/投票 <主题> | <选项1> | <选项2>` · `/总结 [条数]`
- `/收藏 [#标签] <内容>` · `/查收藏 [关键词]` · `/删收藏 <编号>` · `/记一下` · `/待办` · `/完成待办 <编号>`
- `/提醒` · `/取消提醒 <编号>` · `/天气 [城市]` · `/搜 <关键词>` · `/读网页 <URL>` · `/翻译` · `/润色`
- `/状态` · `/额度` · `/日报` · `/决策` · `/拍板 <ID> <序号>` · `/项目 [关键词]` · `/清空` · `/重载配置`"""


class MessageRouter:
    """将用户输入分发给快捷指令处理器或流式大模型大脑。"""

    def __init__(
        self,
        config: BotConfig,
        storage: BotStorage,
        tribody_client: TriBodyClient,
        memory_reader: MemoryVaultReader,
        brain: LLMBrain,
        feishu_channel: Any | None = None,
        reload_callback: Callable[[], BotConfig] | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.tribody_client = tribody_client
        self.memory_reader = memory_reader
        self.brain = brain
        self.feishu_channel = feishu_channel
        self._reload_callback = reload_callback

    def _is_admin(self, sender_id: str) -> bool:
        if not self.config.feishu_allowed_open_ids:
            return True
        if not sender_id or sender_id == "local_user":
            return True
        return sender_id in self.config.feishu_allowed_open_ids

    def handle_message(
        self,
        session_id: str,
        user_text: str,
        sender_id: str | None = None,
    ) -> str:
        """向后兼容的纯文本入口（供本地 CLI 和单测调用）。"""
        reply = self.handle_incoming(
            IncomingMessage(
                session_id=session_id,
                text=user_text,
                sender_id=sender_id or "",
                channel="cli",
                chat_type="cli",
            )
        )
        return reply.content

    def handle_incoming(self, msg: IncomingMessage) -> RouterReply:
        text = msg.text.lstrip("\ufeff").strip()
        if not text:
            return RouterReply(
                title="小鸡",
                content="在呢，直接说事就行，或者发 `/帮助` 看我都会干啥。",
                card_template="blue",
                as_card=False,
            )

        normalized = "/" + text[1:] if text.startswith("／") else text
        if normalized.startswith("/"):
            return self._handle_command(msg, normalized)

        reply_text = self.brain.chat(
            msg.session_id,
            text,
            sender_id=msg.sender_id,
            sender_name=msg.sender_name,
            chat_id=msg.chat_id,
            chat_type=msg.chat_type,
            is_group=(msg.chat_type == "group"),
            allow_admin_write=self._is_admin(msg.sender_id),
            on_stream_update=msg.on_stream_update,
            proactive_group=bool(msg.proactive),
        )
        return RouterReply(title="小鸡", content=reply_text, card_template="blue", as_card=False)

    def _handle_command(self, msg: IncomingMessage, text: str) -> RouterReply:
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/帮助", "/help"):
            return RouterReply(title="小鸡 · 功能菜单", content=HELP_TEXT, card_template="indigo")

        if cmd in ("/清空", "/clear"):
            count = self.brain.clear_session(msg.session_id)
            return RouterReply(
                title="会话已重置",
                content=f"已清空当前窗口的 {count} 条历史对话记录与 Gemini 上下文链，我们可以开启新话题啦。",
                card_template="blue",
            )

        # --- 去 AI 味表达风格切换（支持按群/私聊独立设置） ---
        if cmd in ("/风格", "/style"):
            cur = self.brain.get_active_style(msg.session_id)
            scope_label = "本群当前风格" if msg.chat_type == "group" else "当前对话风格"
            if not arg:
                lines = [f"**{scope_label}**：{STYLE_LABELS.get(cur, cur)}（{cur}）", "", "**可选风格**"]
                for k, desc in STYLE_LABELS.items():
                    mark = "（当前）" if k == cur else ""
                    lines.append(f"- `{k}`：{desc}{mark}")
                lines.append("\n发送 `/风格 自然` · `/风格 职场` · `/风格 犀利` · `/风格 朋友` 即可为本会话单独切换（工作群与朋友群互不干扰）。")
                return RouterReply(title="表达风格与去口癖设置", content="\n".join(lines), card_template="indigo")
            resolved = resolve_style_key(arg)
            if not resolved:
                return RouterReply(
                    title="未识别风格",
                    content="可选风格：`自然`（concise） / `职场`（workplace） / `犀利`（sharp） / `朋友`（friend）",
                    card_template="orange",
                )
            self.brain.set_active_style(resolved, session_id=msg.session_id)
            where = "本群" if msg.chat_type == "group" else "当前窗口"
            return RouterReply(
                title="风格已切换",
                content=f"{where}已切换为 **{STYLE_LABELS[resolved]}**（{resolved}），不影响其他群聊。",
                card_template="green",
            )

        # --- 群聊免 @ 参与模式切换 ---
        if cmd in ("/群聊模式", "/群模式", "/groupmode"):
            target_chat_id = msg.chat_id if msg.chat_type == "group" else ""
            if not arg:
                cur_mode = (
                    self.storage.get_group_mode(target_chat_id, default=self.config.group_chat_mode)
                    if target_chat_id
                    else self.config.group_chat_mode
                )
                scope_name = "本群当前模式" if target_chat_id else "全局默认群聊模式"
                lines = [f"**{scope_name}**：`{cur_mode}` — {GROUP_MODE_LABELS.get(cur_mode, cur_mode)}", "", "**可选模式**"]
                for k, desc in GROUP_MODE_LABELS.items():
                    mark = "（当前）" if k == cur_mode else ""
                    lines.append(f"- `{k}`：{desc}{mark}")
                lines.append("\n发送 `/群聊模式 智能` · `/群聊模式 活跃` · `/群聊模式 仅艾特` 即可一键切换（群里直接说“小鸡安静点 / 活跃点”也能切）。")
                return RouterReply(title="群聊免 @ 参与模式", content="\n".join(lines), card_template="indigo")

            resolved_mode = resolve_group_mode(arg)
            if not resolved_mode:
                return RouterReply(
                    title="未识别群聊模式",
                    content="可选模式：`智能`（smart） / `活跃`（active） / `仅艾特`（mention_only）",
                    card_template="orange",
                )
            if target_chat_id:
                self.storage.set_group_mode(target_chat_id, resolved_mode)
                return RouterReply(
                    title="群聊模式已更新",
                    content=f"本群已切换为 **{GROUP_MODE_LABELS[resolved_mode]}**（{resolved_mode}）。",
                    card_template="green",
                )
            self.config.group_chat_mode = resolved_mode
            if self.feishu_channel is not None and hasattr(self.feishu_channel, "group_decider"):
                self.feishu_channel.group_decider.default_mode = resolved_mode
            return RouterReply(
                title="默认群聊模式已更新",
                content=f"已将默认群聊模式切换为 **{GROUP_MODE_LABELS[resolved_mode]}**（{resolved_mode}）。在任意群里发送 `/群聊模式` 可单独覆写该群。",
                card_template="green",
            )

        # --- 主力模型在线热切换 ---
        if cmd in ("/模型", "/model", "/provider"):
            alias_map = {
                "auto": "auto",
                "自动": "auto",
                "qwen": "qwen",
                "千问": "qwen",
                "通义": "qwen",
                "通义千问": "qwen",
                "百炼": "qwen",
                "deepseek": "deepseek",
                "ds": "deepseek",
                "深度求索": "deepseek",
                "gemini": "gemini",
                "谷歌": "gemini",
            }
            cur_pref = self.brain.get_active_provider()
            eff_chain = self.brain.resolve_effective_chat_chain()
            if not arg:
                lines = [
                    f"**当前主力偏好**：`{cur_pref}`",
                    f"**当前生效通道链**：`{' -> '.join(eff_chain) or '未配置'}`",
                    f"- DeepSeek：`{'已配置 (' + self.config.deepseek_model + ')' if self.config.deepseek_ready else '未配置'}`",
                    f"- 通义千问：`{'已配置 (' + self.config.qwen_model + '，支持强制深度联网)' if self.config.qwen_ready else '未配置'}`",
                    f"- Gemini：`{'已配置 (' + self.config.gemini_model + ')' if self.config.gemini_ready else '未配置'}`",
                    "",
                    "发送 `/模型 千问` · `/模型 deepseek` · `/模型 gemini` · `/模型 auto` 即可一键切换（无需改 `.env`）。",
                ]
                return RouterReply(title="主力模型与通道切换", content="\n".join(lines), card_template="indigo")

            target = alias_map.get(arg.strip().lower())
            if not target:
                return RouterReply(
                    title="未识别模型通道",
                    content="可选通道：`千问`（qwen） / `deepseek` / `gemini` / `auto`（自动）",
                    card_template="orange",
                )
            if target != "auto" and not self.config.is_provider_ready(target, task="chat"):
                return RouterReply(
                    title="通道未配置 Key",
                    content=f"当前 `.env` 尚未配置 `{target}` 的 API Key，无法切换。请先在 `.env` 填入对应 Key 后发 `/重载配置`。",
                    card_template="orange",
                )
            self.brain.set_active_provider(target)
            new_chain = self.brain.resolve_effective_chat_chain()
            return RouterReply(
                title="主力模型已切换",
                content=f"已将主力偏好切换为 **`{target}`**，当前生效通道链：`{' -> '.join(new_chain) or '未配置'}`。",
                card_template="green",
            )

        # --- 飞书权限与模型/联网全链路一键体检 ---
        if cmd in ("/体检", "/自检", "/doctor", "/probe"):
            eff_chain = self.brain.resolve_effective_chat_chain()
            search_parts: list[str] = []
            if self.config.bocha_ready:
                search_parts.append("博查 API（主）")
            if self.config.tavily_ready:
                search_parts.append("Tavily API")
            if self.config.qwen_ready and self.config.qwen_enable_search:
                search_parts.append("千问百炼深搜")
            search_parts.append("百度/搜狗/Bing 兜底")
            lines = [
                f"**小鸡 · CHIRP v2.2.2 全链路能力体检**",
                f"- 当前生效对话链：`{' -> '.join(eff_chain) or '未配置'}`（偏好 {self.brain.get_active_provider()}）",
                f"- 联网搜索优先级：{' -> '.join(search_parts)}",
                f"- 识图模型链：`{' -> '.join(self.config.resolve_provider_chain('vision')) or '未配置'}`",
                f"- 当前会话风格：{self.brain.get_active_style(msg.session_id)} · 默认群聊模式：{self.config.group_chat_mode}",
                "",
                "**模型与专业联网 API 实测**",
            ]
            # 单测 MockTransport 或无 Key 时也能安全跑完实测
            for label, ok, detail in self.brain.probe_models_and_search():
                icon = "✅" if ok else "⚠️"
                lines.append(f"- {icon} **{label}**：{detail}")

            lines.append("")
            lines.append("**飞书权限实测**")
            if self.feishu_channel is not None and hasattr(self.feishu_channel, "probe_capabilities"):
                probe = self.feishu_channel.probe_capabilities()
                for label, ok, detail in probe.get("checks") or []:
                    icon = "✅" if ok else "⚠️"
                    lines.append(f"- {icon} **{label}**：{detail}")
            else:
                lines.append("- ⚠️ 当前未挂载飞书通道（离线/CLI 模式）")
            return RouterReply(title="小鸡全链路体检", content="\n".join(lines), card_template="indigo")

        # --- 可插拔 Skills 技能引擎 ---
        if cmd in ("/技能列表", "/skills"):
            return RouterReply(title="小鸡 · CHIRP 技能库", content=self.brain.skills.format_catalog(), card_template="indigo")

        if cmd in ("/开启技能", "/enableskill"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/开启技能 <技能名>`，发 `/技能列表` 查看名称。", card_template="orange")
            spec = self.brain.skills.set_enabled(arg, True)
            if spec is None:
                return RouterReply(title="未找到技能", content=f"未找到名为 `{arg}` 的技能，发 `/技能列表` 查看。", card_template="orange")
            return RouterReply(title="技能已开启", content=f"已启用技能 **`{spec.title}`**（`{spec.name}`）。", card_template="green")

        if cmd in ("/关闭技能", "/disableskill"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/关闭技能 <技能名>`，发 `/技能列表` 查看名称。", card_template="orange")
            spec = self.brain.skills.set_enabled(arg, False)
            if spec is None:
                return RouterReply(title="未找到技能", content=f"未找到名为 `{arg}` 的技能，发 `/技能列表` 查看。", card_template="orange")
            return RouterReply(title="技能已关闭", content=f"已关闭技能 **`{spec.title}`**（`{spec.name}`）。", card_template="blue")

        if cmd in ("/技能", "/skill"):
            sub = arg.split(maxsplit=1)
            if len(sub) < 2:
                return RouterReply(
                    title="用法提示",
                    content="用法：`/技能 <技能名> <待处理内容>`\n例：`/技能 anti-cliche 值得注意的是，综上所述这个方案具有显著抓手效应`",
                    card_template="orange",
                )
            spec = self.brain.skills.get_skill(sub[0])
            if spec is None:
                return RouterReply(title="未找到技能", content=f"未找到技能 `{sub[0]}`，发 `/技能列表` 查看全部可用技能。", card_template="orange")
            prompt = f"请严格按照【{spec.title}】技能规范处理以下内容：\n{spec.instructions}\n\n待处理内容：\n{sub[1]}"
            res = self.brain.chat(msg.session_id, prompt, persist_history=False, enable_tools=False, task_type=f"skill:{spec.name}")
            self.brain.record_context_turn(msg.session_id, f"[技能:{spec.title}] {sub[1][:240]}", res)
            return RouterReply(title=f"技能 · {spec.title}", content=res, card_template="indigo")

        # --- 长期用户记忆（Long-term Memory） ---
        if cmd in ("/记住", "/remember"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/记住 [#分类] <偏好或背景>`，例：`/记住 #工作 我正在求职 AI 产品/运营实习，偏好结论先行`", card_template="orange")
            cat = "偏好"
            body = arg
            if arg.startswith("#"):
                sp = arg.split(maxsplit=1)
                if len(sp) < 2:
                    return RouterReply(title="用法提示", content="请在分类标签后填写要记住的内容。", card_template="orange")
                cat, body = sp[0].lstrip("#"), sp[1]
            mem = self.storage.add_user_memory(body, category=cat)
            return RouterReply(
                title="已写入长期记忆",
                content=f"已记住 `#{mem['id']}` [`{mem['category']}`]：{mem['content']}\n\n后续跨对话将默认遵循，发 `/记忆` 查看或 `/忘掉 {mem['id']}` 删除。",
                card_template="green",
            )

        if cmd in ("/记忆", "/memories"):
            rows = self.storage.list_user_memories(limit=30)
            if not rows:
                return RouterReply(title="长期记忆库", content="暂无长期记忆。发送 `/记住 [#分类] <偏好或工作背景>` 让小鸡越聊越懂你。", card_template="indigo")
            lines = [f"**长期用户记忆（{len(rows)} 条）**", ""]
            for m in rows:
                lines.append(f"- `#{m['id']}` [`{m['category']}`] {m['content']}")
            lines.append("\n发送 `/忘掉 <编号>` 可移除指定记忆。")
            return RouterReply(title="长期记忆库", content="\n".join(lines), card_template="indigo")

        if cmd in ("/忘掉", "/forget"):
            mid = arg.lstrip("#").strip()
            if not mid.isdigit():
                return RouterReply(title="用法提示", content="用法：`/忘掉 <记忆编号>`", card_template="orange")
            if self.storage.delete_user_memory(int(mid)):
                return RouterReply(title="已删除记忆", content=f"已遗忘编号 `#{mid}` 的长期记忆。", card_template="green")
            return RouterReply(title="未找到记忆", content=f"未找到编号 `#{mid}` 的记忆记录。", card_template="orange")

        # --- 轻量个人知识库 RAG 问答 ---
        if cmd in ("/问知识库", "/rag", "/kb"):
            if not arg:
                stats = self.storage.get_knowledge_stats()
                return RouterReply(
                    title="个人知识库 RAG",
                    content=(
                        f"当前已索引 `{stats['sources']}` 份来源 / `{stats['chunks']}` 个语义片段。\n\n"
                        "用法：`/问知识库 <你的问题>`（自动检索收藏夹与历史解析文档并附引用来源）。"
                    ),
                    card_template="indigo",
                )
            ans = self.brain.answer_from_knowledge_base(msg.session_id, arg)
            self.brain.record_context_turn(msg.session_id, f"[问知识库] {arg}", ans)
            return RouterReply(title="知识库 RAG 回答", content=ans, card_template="indigo")

        # --- 一键自动周报 & 全链路可观测性看板 ---
        if cmd in ("/周报", "/weekly"):
            days = int(arg) if arg.isdigit() else 7
            days = max(1, min(30, days))
            report = self.brain.generate_weekly_report(msg.session_id, days=days)
            return RouterReply(title=f"结构化工作周报（近 {days} 天）", content=report, card_template="indigo")

        if cmd in ("/统计", "/stats", "/看板"):
            days = int(arg) if arg.isdigit() else 7
            days = max(1, min(90, days))
            board = self.brain.format_observability_dashboard(days=days)
            return RouterReply(title=f"CHIRP 运行与可观测性看板（近 {days} 天）", content=board, card_template="blue")

        # --- 在线热重载 .env ---
        if cmd in ("/重载配置", "/reload"):
            if not self._is_admin(msg.sender_id):
                return RouterReply(title="权限提示", content="仅管理员白名单可执行热重载配置。", card_template="orange")
            if self._reload_callback is None:
                return RouterReply(title="提示", content="当前运行模式未挂载热重载钩子，请通过托盘右键重启。", card_template="orange")
            try:
                new_cfg = self._reload_callback()
                self.config = new_cfg
                chat_chain = " → ".join(new_cfg.resolve_provider_chain("chat")) or "未配置"
                vision_chain = " → ".join(new_cfg.resolve_provider_chain("vision")) or "未配置"
                skills_cnt = len(self.brain.skills.list_skills())
                return RouterReply(
                    title="配置与技能已热重载",
                    content=(
                        "已重新加载 `.env` 与 `skills/*.md`：\n"
                        f"- 对话路由链：`{chat_chain}`（当前主力：`{new_cfg.active_model_label}`）\n"
                        f"- 识图路由链：`{vision_chain}`\n"
                        f"- 去 AI 味风格：`{self.brain.get_active_style()}` · 已加载技能：`{skills_cnt}` 套\n"
                        f"- 每日早报：`{new_cfg.morning_brief_time or '已关闭'}` · 每周周报：`{new_cfg.weekly_report_time or '已关闭'}`\n"
                        "> 注：若修改了飞书 App ID/Secret，仍需右键托盘点「重启机器人」。"
                    ),
                    card_template="green",
                )
            except Exception as exc:
                return RouterReply(title="热重载失败", content=f"重载配置出错：{exc}", card_template="red")

        # --- 多模态识图（通义千问 VL 国内直连 / Gemini 自动路由） ---
        if cmd in ("/看图", "/识图", "/img", "/vision"):
            if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                return RouterReply(title="通道未启用", content="飞书通道未启用，无法下载图片。", card_template="orange")
            raw_meta = self.storage.get_kv(f"last_image_msg:{msg.session_id}")
            if not raw_meta:
                return RouterReply(
                    title="暂无待识别图片",
                    content="请先在私聊发一张图片或截图给我，再发送 `/看图 [你的问题]`。",
                    card_template="orange",
                )
            if not self.config.vision_ready:
                return RouterReply(
                    title="未配置识图模型",
                    content="国内免翻墙请在 `.env` 配置 `QWEN_API_KEY`（通义千问 VL），或配置 `GEMINI_API_KEY` 后发送 `/重载配置`。",
                    card_template="orange",
                )
            try:
                meta = json.loads(raw_meta)
                res_type = str(meta.get("resource_type") or "image")
                key = str(meta.get("file_key") or meta.get("image_key") or "")
                if hasattr(self.feishu_channel, "download_message_resource"):
                    raw_bytes = self.feishu_channel.download_message_resource(
                        meta["message_id"], key, resource_type=res_type
                    )
                else:
                    raw_bytes = self.feishu_channel.download_message_file(meta["message_id"], key)
                result = self.brain.analyze_image_bytes(
                    msg.session_id,
                    raw_bytes,
                    question=arg,
                    file_name=str(meta.get("file_name") or ""),
                    persist_history=True,
                    on_stream_update=msg.on_stream_update,
                )
                return RouterReply(title="多模态识图分析", content=result, card_template="indigo")
            except Exception as exc:
                return RouterReply(title="识图失败", content=f"图片解析失败：{exc}", card_template="red")

        # --- Gemini Transcribe 1 高精度语音转写 ---
        if cmd in ("/转文字", "/语音", "/听写", "/voice", "/asr"):
            if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                return RouterReply(title="通道未启用", content="飞书通道未启用，无法下载语音。", card_template="orange")
            raw_meta = self.storage.get_kv(f"last_audio_msg:{msg.session_id}")
            if not raw_meta:
                return RouterReply(
                    title="暂无待转写语音",
                    content="请先在私聊发一段飞书语音条或音频文件（MP3/WAV/M4A/OGG 等），再发送 `/转文字 [整理要求]`。",
                    card_template="orange",
                )
            if not self.config.gemini_ready:
                return RouterReply(
                    title="未配置 Gemini API",
                    content="请在 `.env` 中配置 `GEMINI_API_KEY` 后发送 `/重载配置`，即可启用语音转写。",
                    card_template="orange",
                )
            try:
                meta = json.loads(raw_meta)
                res_type = str(meta.get("resource_type") or "file")
                key = str(meta.get("file_key") or "")
                if hasattr(self.feishu_channel, "download_message_resource"):
                    raw_bytes = self.feishu_channel.download_message_resource(
                        meta["message_id"], key, resource_type=res_type
                    )
                else:
                    raw_bytes = self.feishu_channel.download_message_file(meta["message_id"], key)
                out = self.brain.transcribe_audio_bytes(
                    msg.session_id,
                    raw_bytes,
                    file_name=str(meta.get("file_name") or ""),
                    instruction=arg,
                    summarize_long=True,
                )
                transcript = out.get("transcript", "").strip()
                summary = out.get("summary", "").strip()
                if not transcript:
                    return RouterReply(
                        title="语音转写结果",
                        content="（未在语音中识别到清晰人声内容）",
                        card_template="orange",
                    )
                if summary:
                    body = f"**整理与要点**\n{summary}\n\n---\n**转写原文**\n{transcript}"
                else:
                    body = transcript
                return RouterReply(title="Gemini 语音转写", content=body, card_template="indigo")
            except Exception as exc:
                return RouterReply(title="语音转写失败", content=f"转写失败：{exc}", card_template="red")

        # --- 办公文档秒读总结（PDF 优先走 Gemini 原图视觉直读） ---
        if cmd in ("/读文件", "/读文档", "/file"):
            if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                return RouterReply(title="通道未启用", content="飞书通道未启用，无法下载文档。", card_template="orange")
            raw_meta = self.storage.get_kv(f"last_file_msg:{msg.session_id}")
            if not raw_meta:
                return RouterReply(
                    title="暂无待读文件",
                    content="请先直接把 PDF / Word (.docx) / Excel (.xlsx) / TXT / CSV 文件发给我，再发送 `/读文件 [可选提问]`。",
                    card_template="orange",
                )
            try:
                meta = json.loads(raw_meta)
                file_name = str(meta.get("file_name") or "未命名文件")
                raw_bytes = self.feishu_channel.download_message_file(meta["message_id"], meta["file_key"])

                if is_image_filename(file_name) and self.config.vision_ready:
                    result = self.brain.analyze_image_bytes(
                        msg.session_id,
                        raw_bytes,
                        question=arg,
                        file_name=file_name,
                        persist_history=True,
                        on_stream_update=msg.on_stream_update,
                    )
                    return RouterReply(title=f"图片速读 · {file_name[:24]}", content=result, card_template="indigo")

                if is_audio_filename(file_name) and self.config.gemini_ready:
                    out = self.brain.transcribe_audio_bytes(
                        msg.session_id,
                        raw_bytes,
                        file_name=file_name,
                        instruction=arg,
                        summarize_long=True,
                    )
                    transcript = out.get("transcript", "").strip()
                    summary = out.get("summary", "").strip()
                    body = f"**整理与要点**\n{summary}\n\n---\n**转写原文**\n{transcript}" if summary else (transcript or "（未识别到人声）")
                    return RouterReply(title=f"音频转写 · {file_name[:24]}", content=body, card_template="indigo")

                if file_name.lower().endswith(".pdf") and self.config.gemini_ready:
                    try:
                        digest = self.brain.analyze_pdf_bytes(
                            msg.session_id,
                            raw_bytes,
                            file_name=file_name,
                            question=arg,
                            persist_history=True,
                            on_stream_update=msg.on_stream_update,
                        )
                        self.brain.rag.index_document(file_name, digest)
                        return RouterReply(title=f"PDF 原图速读 · {file_name[:22]}", content=digest, card_template="indigo")
                    except Exception as pdf_exc:
                        logger.warning("Gemini 原生 PDF 解析失败，自动回退本地文本提取：%s", pdf_exc)

                full_doc_text = extract_document_full_text(file_name, raw_bytes)
                self.brain.rag.index_document(file_name, full_doc_text)
                doc_text = extract_document_text(file_name, raw_bytes)
                if not self.config.any_llm_ready:
                    return RouterReply(title=f"文档正文 · {file_name[:24]}", content=doc_text[:2800], card_template="indigo")
                if arg:
                    prompt = f"请根据下面这份文件「{file_name}」回答我的问题：{arg}\n\n{doc_text}"
                else:
                    prompt = (
                        f"请速读下面这份文件「{file_name}」，按 **核心结论（3~5条要点） / 关键数据或细节 / 建议行动项** 输出结构化总结：\n\n"
                        f"{doc_text}"
                    )
                digest = self.brain.chat(msg.session_id, prompt, persist_history=False, task_type="doc_summary")
                self.brain.record_context_turn(msg.session_id, f"[读文件:{file_name}] {arg or '总结文档'}", digest)
                return RouterReply(title=f"文档速读 · {file_name[:24]}", content=digest, card_template="indigo")
            except Exception as exc:
                return RouterReply(title="文档读取失败", content=f"解析失败：{exc}", card_template="red")

        # --- 随身灵感与知识收藏夹 ---
        if cmd in ("/收藏", "/bookmark", "/save"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/收藏 [#标签] <内容>`，例：`/收藏 #灵感 产品首页文案模板`", card_template="orange")
            tag = "默认"
            content_body = arg
            if arg.startswith("#"):
                sp = arg.split(maxsplit=1)
                if len(sp) < 2:
                    return RouterReply(title="用法提示", content="请在标签后面写上要收藏的内容。", card_template="orange")
                tag, content_body = sp[0].lstrip("#"), sp[1]
            item = self.storage.add_bookmark(content_body, tag=tag, author=msg.sender_name)
            self.brain.rag.index_bookmark(int(item["id"]), str(item["tag"]), str(item["content"]))
            return RouterReply(
                title="已加入收藏夹与知识库",
                content=f"已收藏 `#{item['id']}` [`{item['tag']}`] 并写入本地 RAG 索引：\n\n{item['content']}\n\n随时发 `/查收藏` 或 `/问知识库 <问题>` 检索。",
                card_template="green",
            )

        if cmd in ("/查收藏", "/收藏夹", "/bookmarks"):
            tag_q = arg.lstrip("#") if arg.startswith("#") else ""
            text_q = "" if arg.startswith("#") else arg
            rows = self.storage.search_bookmarks(query=text_q, tag=tag_q, limit=20)
            if not rows:
                return RouterReply(title="随身收藏夹", content="未找到匹配的收藏记录。发送 `/收藏 [#标签] <内容>` 添加第一条吧！", card_template="indigo")
            lines = [f"**随身收藏夹（共 {len(rows)} 条）**", ""]
            for r in rows:
                lines.append(f"- `#{r['id']}` [`{r['tag']}`] {r['content']}  *({r['created_at'][:10]})*")
            lines.append("\n发送 `/删收藏 <编号>` 可删除记录。")
            return RouterReply(title="随身收藏夹", content="\n".join(lines), card_template="indigo")

        if cmd in ("/删收藏", "/delbookmark"):
            cid = arg.lstrip("#").strip()
            if not cid.isdigit():
                return RouterReply(title="用法提示", content="用法：`/删收藏 <编号>`", card_template="orange")
            if self.storage.delete_bookmark(int(cid)):
                self.brain.rag.remove_bookmark(int(cid))
                return RouterReply(title="已删除收藏", content=f"已删除编号 `#{cid}` 的收藏记录与知识库索引。", card_template="green")
            return RouterReply(title="未找到记录", content=f"未找到编号 `#{cid}` 的收藏。", card_template="orange")

        # --- RSS 资讯订阅与早报 ---
        if cmd in ("/订阅", "/rss"):
            sub = arg.split(maxsplit=1)
            if len(sub) < 2:
                return RouterReply(
                    title="用法提示",
                    content="用法：`/订阅 <名称> <RSS链接>`\n例：`/订阅 阮一峰 https://www.ruanyifeng.com/blog/atom.xml`",
                    card_template="orange",
                )
            try:
                feed = self.storage.add_rss_feed(sub[0], sub[1])
                return RouterReply(
                    title="订阅成功",
                    content=f"已添加 RSS 源 `#{feed['id']}`：**{feed['name']}**\n链接：{feed['url']}\n\n发送 `/早报` 即可立即拉取最新资讯。",
                    card_template="green",
                )
            except ValueError as exc:
                return RouterReply(title="订阅失败", content=str(exc), card_template="orange")

        if cmd in ("/订阅列表", "/feeds"):
            feeds = self.storage.list_rss_feeds()
            if not feeds:
                return RouterReply(title="RSS 订阅列表", content="暂无订阅源。发送 `/订阅 <名称> <RSS链接>` 添加。", card_template="indigo")
            lines = [f"**已订阅的 RSS 资讯源（{len(feeds)} 个）**", ""]
            for f in feeds:
                lines.append(f"- `#{f['id']}` **{f['name']}** — {f['url']}")
            lines.append("\n发送 `/早报` 立即生成早报，`/取消订阅 <编号>` 移出列表。")
            return RouterReply(title="RSS 订阅列表", content="\n".join(lines), card_template="indigo")

        if cmd in ("/取消订阅", "/unsub"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/取消订阅 <编号或名称>`", card_template="orange")
            if self.storage.remove_rss_feed(arg):
                return RouterReply(title="已取消订阅", content=f"已移出订阅源 `{arg}`。", card_template="green")
            return RouterReply(title="未找到订阅源", content=f"未找到编号或名称为 `{arg}` 的订阅源。", card_template="orange")

        if cmd in ("/早报", "/brief"):
            body = self.brain.generate_ops_morning_brief(msg.session_id)
            return RouterReply(title="AI 运营情报早报", content=body, card_template="blue")

        # --- 日常效率工具箱：天气 / 翻译 / 职场润色 / 群投票 ---
        if cmd in ("/天气", "/weather"):
            city = arg or "上海"
            try:
                report = fetch_weather(city, http_client=self.brain._web_http_client)
                return RouterReply(title=f"天气预报 · {city}", content=report, card_template="blue")
            except Exception as exc:
                return RouterReply(title="天气查询失败", content=f"获取 {city} 天气失败：{exc}", card_template="red")

        if cmd in ("/翻译", "/translate", "/tr"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/翻译 <中文或英文内容>`", card_template="orange")
            prompt = (
                "请将下面这段文本进行高质量中英互译（中文译为地道自然的英文，英文译为流畅优雅的简体中文），"
                "直接给出译文即可，无需多余寒暄：\n\n" + arg
            )
            res = self.brain.chat(msg.session_id, prompt, persist_history=False)
            self.brain.record_context_turn(msg.session_id, f"[翻译] {arg[:200]}", res)
            return RouterReply(title="中英互译", content=res, card_template="blue", as_card=False)

        if cmd in ("/润色", "/polish"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/润色 <草稿内容>`", card_template="orange")
            prompt = (
                "请把下面这段工作沟通草稿润色成适合发在飞书的职场表达，提供 **精炼专业版** 和 **温和友好版** 两个可直接复制的版本：\n\n"
                + arg
            )
            res = self.brain.chat(msg.session_id, prompt, persist_history=False)
            self.brain.record_context_turn(msg.session_id, f"[润色] {arg[:200]}", res)
            return RouterReply(title="职场沟通润色", content=res, card_template="indigo", as_card=False)

        if cmd in ("/投票", "/poll"):
            if not self._is_admin(msg.sender_id):
                return RouterReply(title="权限提示", content="仅管理员白名单可发起群投票。", card_template="orange")
            if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                return RouterReply(title="通道未启用", content="飞书通道未启用，无法发起群投票。", card_template="orange")
            segs = [s.strip() for s in arg.replace("｜", "|").split("|") if s.strip()]
            if len(segs) < 3:
                return RouterReply(
                    title="用法提示",
                    content="用法：`/投票 <主题> | <选项1> | <选项2> [| 选项3...]`\n例：`/投票 周五聚餐 | 火锅 | 烧烤 | 日料`",
                    card_template="orange",
                )
            topic, opts = segs[0], segs[1:]
            try:
                target_cid = msg.chat_id if (msg.chat_type == "group" and msg.chat_id) else self.feishu_channel.resolve_group("")["chat_id"]
                res = self.feishu_channel.send_poll_card(target_cid, topic, opts, creator=msg.sender_name)
                if res.get("ok"):
                    return RouterReply(title="群投票已发起", content=f"已在群内发起投票：**{topic}**（共 {len(opts)} 个选项）。", card_template="green")
                return RouterReply(title="发起失败", content="发送群投票卡片失败，请检查机器人是否仍在群内。", card_template="red")
            except ValueError as exc:
                return RouterReply(title="无法发起投票", content=str(exc), card_template="orange")

        # --- 群列表与私聊代发群消息 ---
        if cmd in ("/群列表", "/groups"):
            groups = (
                self.feishu_channel.list_groups()
                if self.feishu_channel is not None
                else self.storage.list_known_groups()
            )
            if not groups:
                return RouterReply(
                    title="飞书群列表",
                    content="暂未发现已加入的飞书群。请先把小鸡拉进群（或在群里 `@小鸡` 说一句话）后再试。",
                    card_template="orange",
                )
            lines = [f"**小鸡当前所在的飞书群（{len(groups)} 个）**", ""]
            for idx, g in enumerate(groups, start=1):
                lines.append(f"{idx}. **{g['name']}**（`{g['chat_id']}`）")
            lines.append("\n发送 `/发群 <序号或群名> <内容>` 或直接说“帮我在XX群发一条……”即可代发。")
            return RouterReply(title="飞书群列表", content="\n".join(lines), card_template="indigo")

        if cmd in ("/发群", "/sendgroup"):
            if not self._is_admin(msg.sender_id):
                return RouterReply(title="权限提示", content="仅管理员白名单可遥控代发群消息。", card_template="orange")
            if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                return RouterReply(title="通道未启用", content="飞书通道未启用，无法代发群消息。", card_template="orange")
            sub = arg.split(maxsplit=1)
            if len(sub) < 2:
                return RouterReply(
                    title="用法提示",
                    content="用法：`/发群 <群名或序号> <消息内容>`，例如：`/发群 1 大家晚上 9 点开会`",
                    card_template="orange",
                )
            try:
                group = self.feishu_channel.resolve_group(sub[0])
                res = self.feishu_channel.send_group_message(group["chat_id"], sub[1])
                ok = res.get("ok") if isinstance(res, dict) else bool(res)
                if ok:
                    return RouterReply(
                        title="群消息已发出",
                        content=f"已代发至 **{group['name']}**（`{group['chat_id']}`）：\n\n> {sub[1]}",
                        card_template="green",
                    )
                return RouterReply(title="发送失败", content="飞书接口返回发送失败，请检查机器人是否仍在目标群内。", card_template="red")
            except ValueError as exc:
                return RouterReply(title="无法定位目标群", content=str(exc), card_template="orange")

        if cmd in ("/转发", "/forward"):
            if not self._is_admin(msg.sender_id):
                return RouterReply(title="权限提示", content="仅管理员白名单可转发消息到群。", card_template="orange")
            if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                return RouterReply(title="通道未启用", content="飞书通道未启用，无法转发到群。", card_template="orange")
            raw_saved = self.storage.get_kv(f"last_forwardable_msg:{msg.session_id}")
            if not raw_saved:
                return RouterReply(
                    title="暂无待转发动态",
                    content="请先把飞书里的动态/卡片/图片/帖子转发给我，再发送 `/转发` 或 `/转发 <群名>`。",
                    card_template="orange",
                )
            try:
                saved = json.loads(raw_saved)
                group = self.feishu_channel.resolve_group(arg)
                res = self.feishu_channel.forward_message(saved["message_id"], group["chat_id"])
                if res.get("ok"):
                    return RouterReply(
                        title="动态转发成功",
                        content=f"已将刚才暂存的消息原样转发至 **{group['name']}**（`{group['chat_id']}`）。",
                        card_template="green",
                    )
                return RouterReply(
                    title="转发失败",
                    content=str(res.get("error") or "飞书接口返回转发失败（部分特殊系统消息不支持直接转发）。"),
                    card_template="red",
                )
            except ValueError as exc:
                return RouterReply(title="无法定位目标群", content=str(exc), card_template="orange")

        # --- 定时提醒查看与取消 ---
        if cmd in ("/提醒", "/reminders"):
            items = self.storage.list_reminders(active_only=True)
            if not items:
                return RouterReply(
                    title="定时提醒清单",
                    content="当前没有生效中的定时提醒。\n\n直接跟我说 **“20分钟后提醒我喝水”** 或 **“每天9点在项目群提醒大家站会”** 即可创建！",
                    card_template="indigo",
                )
            lines = [f"**生效中的定时提醒（{len(items)} 项）**", ""]
            for it in items:
                when = f"每天 {it['repeat_rule'].removeprefix('daily:')}" if it["repeat_rule"] else it["trigger_at"]
                lines.append(f"- `#{it['id']}` [{when} · {it['target_label'] or it['target_type']}] {it['content']}")
            lines.append("\n发送 `/取消提醒 <编号>` 可关闭对应提醒。")
            return RouterReply(title="定时提醒清单", content="\n".join(lines), card_template="indigo")

        if cmd in ("/取消提醒", "/cancel"):
            cleaned_id = arg.lstrip("#").strip()
            if not cleaned_id.isdigit():
                return RouterReply(title="用法提示", content="用法：`/取消提醒 <编号>`，例如：`/取消提醒 1`", card_template="orange")
            ok = self.storage.cancel_reminder(int(cleaned_id))
            if ok:
                return RouterReply(title="已取消提醒", content=f"已取消编号 `#{cleaned_id}` 的定时提醒。", card_template="green")
            return RouterReply(title="未找到提醒", content=f"未找到生效中的提醒 `#{cleaned_id}`。", card_template="orange")

        # --- 群聊爬楼总结 ---
        if cmd in ("/总结", "/summary"):
            limit = 50
            group_query = ""
            if arg:
                if arg.isdigit():
                    limit = max(5, min(200, int(arg)))
                else:
                    group_query = arg

            target_chat_id = msg.chat_id if (not group_query and msg.chat_type == "group") else ""
            target_label = "本群"
            if group_query:
                try:
                    if self.feishu_channel is not None:
                        g = self.feishu_channel.resolve_group(group_query)
                        target_chat_id, target_label = g["chat_id"], g["name"]
                    else:
                        target_chat_id, target_label = group_query, group_query
                except ValueError as exc:
                    return RouterReply(title="无法定位群聊", content=str(exc), card_template="orange")

            if not target_chat_id:
                return RouterReply(
                    title="用法提示",
                    content="请在群里发 `@小鸡 /总结 [条数]`，或在私聊发 `/总结 <群名>`。",
                    card_template="orange",
                )
            rows = self.storage.get_group_messages(target_chat_id, limit=limit)
            if not rows:
                return RouterReply(
                    title="暂无可总结记录",
                    content=(
                        f"本地尚未缓存到「{target_label}」的聊天记录。\n\n"
                        "提示：如需让小鸡静默记录群里**未 @ 它**的普通聊天用于爬楼总结，"
                        "请在飞书开放平台权限管理开通 `im:message.group_msg` 并发布版本。"
                    ),
                    card_template="orange",
                )
            transcript = "\n".join(f"[{r['created_at'][11:16]} {r['sender_name']}] {r['content']}" for r in rows)
            if not self.config.llm_ready:
                return RouterReply(title=f"{target_label}近期记录（{len(rows)}条）", content=transcript[-3500:], card_template="indigo")
            prompt = (
                f"请对以下「{target_label}」最近 {len(rows)} 条群聊记录做一份极简清晰的结构化总结，"
                "按 **核心议题 / 已达成结论 / 待办行动项** 分点整理（无内容则写无）：\n\n"
                f"{transcript}"
            )
            summary = self.brain.chat(
                msg.session_id,
                prompt,
                on_stream_update=msg.on_stream_update,
                persist_history=False,
            )
            return RouterReply(title=f"群聊总结 · {target_label}（{len(rows)}条）", content=summary, card_template="indigo")

        # --- 实时联网搜索与网页速读 ---
        if cmd in ("/搜", "/搜索", "/search"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/搜 <关键词>`，例如：`/搜 欧记大排档 招牌菜`", card_template="orange")
            if msg.on_stream_update:
                msg.on_stream_update("", "正在联网检索最新信息…")
            try:
                # 1. 优先博查 / Tavily 专业联网 API（稳定带真实可点 URL）
                if self.config.bocha_ready or self.config.tavily_ready:
                    sr = smart_web_search(
                        arg,
                        max_results=5,
                        bocha_api_key=self.config.bocha_api_key,
                        bocha_api_base=self.config.bocha_api_base,
                        tavily_api_key=self.config.tavily_api_key,
                        tavily_api_base=self.config.tavily_api_base,
                        http_client=self.brain._web_http_client,
                    )
                    items = sr.get("results") or []
                    if items:
                        self.storage.set_kv(
                            f"last_search_results:{msg.session_id}",
                            json.dumps({"query": arg, "results": items[:8]}, ensure_ascii=False),
                        )
                    formatted = format_search_results(arg, items)
                    if sr.get("answer"):
                        formatted = f"{sr['answer']}\n\n{formatted}"
                    self.brain.record_context_turn(msg.session_id, f"[联网搜索] {arg}", formatted)
                    return RouterReply(title=f"联网搜索 · {arg[:20]}", content=formatted, card_template="blue")

                # 2. 次选千问原生强制深搜
                if (
                    self.config.qwen_ready
                    and self.config.qwen_enable_search
                    and self.brain._web_http_client is None
                ):
                    try:
                        qwen_ans = self.brain.openai.search_via_qwen(arg)
                        if qwen_ans:
                            self.brain.record_context_turn(msg.session_id, f"[联网搜索] {arg}", qwen_ans)
                            return RouterReply(
                                title=f"联网搜索 · {arg[:20]}",
                                content=qwen_ans,
                                card_template="blue",
                            )
                    except Exception:
                        pass

                # 3. 免费中文多源搜索兜底
                results = web_search(arg, max_results=5, http_client=self.brain._web_http_client)
                if results:
                    self.storage.set_kv(
                        f"last_search_results:{msg.session_id}",
                        json.dumps({"query": arg, "results": results[:8]}, ensure_ascii=False),
                    )
                formatted = format_search_results(arg, results)
                self.brain.record_context_turn(msg.session_id, f"[联网搜索] {arg}", formatted)
                return RouterReply(
                    title=f"联网搜索 · {arg[:20]}",
                    content=formatted,
                    card_template="blue",
                )
            except Exception as exc:
                return RouterReply(title="联网搜索失败", content=f"搜索失败：{exc}", card_template="red")

        if cmd in ("/读网页", "/web", "/read"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/读网页 <http/https 链接>`", card_template="orange")
            if msg.on_stream_update:
                msg.on_stream_update("", "正在抓取并速读网页正文…")
            try:
                page = fetch_webpage(
                    arg,
                    http_client=self.brain._web_http_client,
                    resolve_dns=(self.brain._web_http_client is None),
                )
                if not self.config.llm_ready:
                    return RouterReply(
                        title=f"网页正文 · {page['title'][:24]}",
                        content=f"来源：{page['url']}\n\n{page['content'][:2500]}",
                        card_template="indigo",
                    )
                prompt = (
                    f"请速读下面这篇网页，提炼 **核心结论（3~5条要点）** 和 **适用价值**：\n"
                    f"标题：{page['title']}\n链接：{page['url']}\n\n正文：\n{page['content']}"
                )
                digest = self.brain.chat(
                    msg.session_id,
                    prompt,
                    on_stream_update=msg.on_stream_update,
                    persist_history=False,
                )
                self.brain.record_context_turn(msg.session_id, f"[读网页:{page['title'][:80]}]", digest)
                return RouterReply(title=f"网页速读 · {page['title'][:24]}", content=digest, card_template="indigo")
            except Exception as exc:
                return RouterReply(title="网页读取失败", content=f"读取失败：{exc}", card_template="red")

        # --- 群聊/私聊播报目标动态绑定 ---
        if cmd in ("/绑定播报群", "/绑定播报", "/bind"):
            if not self._is_admin(msg.sender_id):
                return RouterReply(
                    title="权限提示",
                    content=f"当前仅管理员白名单可修改播报群设置（你的 open_id：`{msg.sender_id}`）。",
                    card_template="orange",
                )
            if msg.channel != "feishu":
                return RouterReply(
                    title="绑定播报群",
                    content="请在飞书群聊（`@小鸡 /绑定播报群`）或飞书私聊中发送此指令。",
                    card_template="orange",
                )
            if msg.chat_type == "group" and msg.chat_id:
                self.storage.add_report_target("feishu", "chat_id", msg.chat_id, label="飞书群聊")
                self.storage.upsert_known_group(msg.chat_id)
                return RouterReply(
                    title="播报群绑定成功",
                    content=(
                        f"已将**当前飞书群**（`{msg.chat_id}`）设为 TriBody 成果自动播报目标。\n\n"
                        "后续任务交付、验收通过、待拍板决策与每日成果日报都会直接以卡片推送到本群。\n"
                        "如需取消，发送 `/解绑播报群` 即可。"
                    ),
                    card_template="green",
                )
            if msg.sender_id:
                self.storage.add_report_target("feishu", "open_id", msg.sender_id, label="飞书私聊")
                return RouterReply(
                    title="私聊播报绑定成功",
                    content=f"已将当前飞书私聊（`{msg.sender_id}`）加入 TriBody 成果自动播报目标。",
                    card_template="green",
                )
            return RouterReply(title="绑定失败", content="未获取到有效的会话 ID。", card_template="orange")

        if cmd in ("/解绑播报群", "/解绑播报", "/unbind"):
            if not self._is_admin(msg.sender_id):
                return RouterReply(title="权限提示", content="仅管理员白名单可解绑播报群。", card_template="orange")
            removed = False
            if msg.chat_type == "group" and msg.chat_id:
                removed = self.storage.remove_report_target("feishu", "chat_id", msg.chat_id)
            elif msg.sender_id:
                removed = self.storage.remove_report_target("feishu", "open_id", msg.sender_id)
            if removed:
                return RouterReply(title="已取消播报", content="已将当前窗口移出 TriBody 自动播报目标。", card_template="blue")
            return RouterReply(title="提示", content="当前窗口不在动态绑定的播报目标列表中。", card_template="blue")

        if cmd in ("/播报群", "/targets"):
            targets = self.storage.list_report_targets("feishu")
            lines = ["**当前飞书动态播报目标**"]
            if targets:
                for t in targets:
                    lines.append(f"- [{t['label'] or t['target_type']}] `{t['target_id']}`")
            else:
                lines.append("- 暂无动态绑定群（可在任意飞书群内发 `@小鸡 /绑定播报群` 一键绑定）")
            if self.config.feishu_report_target_ids:
                lines.append("")
                lines.append(f"**`.env` 静态配置目标**：{len(self.config.feishu_report_target_ids)} 个")
            return RouterReply(title="播报目标列表", content="\n".join(lines), card_template="indigo")

        # --- 群/个人待办与灵感 ---
        if cmd in ("/记一下", "/todo", "/add"):
            if not arg:
                return RouterReply(title="用法提示", content="用法：`/记一下 <待办或灵感内容>`", card_template="orange")
            item = self.storage.add_note(msg.session_id, arg, author=msg.sender_name)
            return RouterReply(
                title="已记录待办",
                content=f"已记下 `#{item['id']}`：**{item['content']}**\n\n发送 `/待办` 查看全部清单。",
                card_template="green",
            )

        if cmd in ("/待办", "/notes", "/todos"):
            notes = self.storage.list_notes(msg.session_id, include_done=False)
            label = "本群" if msg.chat_type == "group" else "当前会话"
            return RouterReply(title=f"{label}待办清单", content=format_notes_list(notes, scope_label=label), card_template="indigo")

        if cmd in ("/完成待办", "/done"):
            cleaned_id = arg.lstrip("#").strip()
            if not cleaned_id.isdigit():
                return RouterReply(title="用法提示", content="用法：`/完成待办 <编号>`，例如：`/完成待办 1`", card_template="orange")
            ok = self.storage.complete_note(msg.session_id, int(cleaned_id))
            if ok:
                return RouterReply(title="待办已完成", content=f"已将待办 `#{cleaned_id}` 标记为完成 ✅", card_template="green")
            return RouterReply(title="未找到待办", content=f"当前会话中未找到编号 `#{cleaned_id}` 的待办。", card_template="orange")

        # --- 本地记忆库 ---
        if cmd in ("/项目", "/projects"):
            if arg:
                try:
                    return RouterReply(
                        title=f"记忆库 · {arg}",
                        content=self.memory_reader.read_project(arg),
                        card_template="indigo",
                    )
                except ValueError as exc:
                    return RouterReply(title="查询失败", content=f"查询失败：{exc}", card_template="red")
            info = self.memory_reader.list_projects()
            if not info.get("available"):
                return RouterReply(title="记忆库不可用", content=str(info.get("message") or "本地记忆库暂不可用。"), card_template="orange")
            index_content = str(info.get("index_content") or "").strip()
            if index_content:
                return RouterReply(title="本地记忆库总览", content=index_content, card_template="indigo")
            files = info.get("files") or []
            return RouterReply(
                title="本地记忆库档案",
                content="记忆库可用档案：" + ("、".join(files) if files else "暂无"),
                card_template="indigo",
            )

        # --- TriBody 监工台实时指令 ---
        try:
            if cmd in ("/状态", "/status"):
                state = self.tribody_client.get_state()
                try:
                    tokens = self.tribody_client.get_tokens(days=7)
                except TriBodyUnavailableError:
                    tokens = None
                return RouterReply(
                    title="TriBody 实时状态",
                    content=format_status_report(state, tokens=tokens),
                    card_template="blue",
                )

            if cmd in ("/额度", "/quota", "/quotas"):
                state = self.tribody_client.get_state()
                return RouterReply(title="TriBody 额度状态", content=format_quotas_report(state), card_template="blue")

            if cmd in ("/日报", "/report"):
                state = self.tribody_client.get_state()
                try:
                    tokens = self.tribody_client.get_tokens(days=7)
                except TriBodyUnavailableError:
                    tokens = None
                return RouterReply(
                    title="TriBody 成果汇报",
                    content=format_daily_report(state, tokens=tokens),
                    card_template="indigo",
                )

            if cmd in ("/决策", "/decisions"):
                state = self.tribody_client.get_state()
                return RouterReply(title="TriBody 待拍板决策", content=format_decisions_report(state), card_template="orange")

            if cmd in ("/拍板", "/resolve"):
                if not self._is_admin(msg.sender_id):
                    return RouterReply(title="权限提示", content="仅管理员白名单成员可以执行远程决策拍板。", card_template="orange")
                sub = arg.split(maxsplit=1)
                if len(sub) < 2:
                    return RouterReply(
                        title="用法提示",
                        content="用法：`/拍板 <决策ID> <选项或序号>`，例如：`/拍板 D-A1B2C3 1`",
                        card_template="orange",
                    )
                dec_id, chosen = sub[0].strip(), sub[1].strip()
                res = self.tribody_client.resolve_decision(dec_id, chosen)
                dec = res.get("decision") or {}
                return RouterReply(
                    title="决策拍板完成",
                    content=(
                        f"已完成远程决策拍板：\n"
                        f"- 决策 ID：`{dec.get('decision_id', dec_id)}`\n"
                        f"- 问题：{dec.get('question', '')}\n"
                        f"- 最终选择：**{dec.get('chosen', chosen)}**"
                    ),
                    card_template="green",
                )
        except TriBodyUnavailableError as exc:
            return RouterReply(title="TriBody 监工台未连接", content=str(exc), card_template="orange")
        except ValueError as exc:
            return RouterReply(title="操作失败", content=f"操作失败：{exc}", card_template="orange")

        return RouterReply(
            title="未识别的指令",
            content=f"未识别的指令 `{cmd}`，发送 `/帮助` 查看全部可用指令。",
            card_template="orange",
        )
