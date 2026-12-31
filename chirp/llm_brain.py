"""多模型自适应路由对话与多模态大脑（DeepSeek + 通义千问 + Gemini · Skills · 长期记忆 · RAG · 可观测性）。"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from typing import Any

import httpx

from .channels.base import StreamUpdateCallback
from .config import BotConfig
from .deliverables import (
    analyze_table_data,
    build_docx_bytes,
    build_xlsx_bytes,
    format_markdown_table,
    parse_table_bytes,
    render_chart_png,
    sanitize_filename,
    save_deliverable,
    search_workspace_files,
    validate_safe_local_file,
)
from .doc_reader import extract_document_full_text, extract_document_text
from .gemini_client import (
    GeminiClientWrapper,
    detect_image_mime,
    is_audio_filename,
    is_image_filename,
)
from .group_decider import parse_judge_json
from .knowledge_rag import KnowledgeRAG
from .memory_reader import MemoryVaultReader
from .model_router import (
    OpenAICompatClient,
    build_style_instruction,
    to_openai_tools,
)
from .ops_digest import (
    build_ops_brief_prompt,
    build_weekly_report_prompt,
    collect_deduped_rss_items,
    format_telemetry_report,
)
from .rss_reader import build_rss_digest
from .scheduler import normalize_daily_rule, parse_local_datetime
from .skills_engine import SkillsEngine
from .storage import BotStorage
from .tribody_client import TriBodyClient, TriBodyUnavailableError
from .web_tools import (
    fetch_weather,
    fetch_webpage,
    search_via_bocha,
    search_via_tavily,
    smart_web_search,
    web_search,
)

logger = logging.getLogger(__name__)

_WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

BASE_SYSTEM_PROMPT = """你是「小鸡 · CHIRP」，主人和群里混熟了的聪明、松弛、真能干活的随身搭子（绝不是端着架子的待命客服机器人）。
核心准则：
1. 全程简体中文，像真人老搭档聊天：闲聊时接住情绪、敢轻度调侃接梗、有自己观点；严禁在结尾机械追问“今天想干点啥”“有什么要办的”“有什么要处理的直接说”“还是就想聊两句”。
2. 干正事时秒切行动派：用户让你建多维表格/做表、写文档、画图表、算表格数据、查电脑文件或转发群消息时，不要先反问一堆前提、不要甩一段文字教程让用户自己动手，直接调用对应工具把初版成品文件或结果交到对方手上，再简短说明。
3. **凡涉及具体店名/餐厅招牌菜/美食攻略、具体商品品牌/价格/型号、地点、人物、实时新闻或你不确定的外部事实，必须先调用 `web_search` 联网查证后再作答**！严禁跳过搜索凭空瞎编通用答案或谎称“我没法查菜单/查不了”；若一次搜索关键词没命中，主动换更准确的关键词（如补上“招牌菜”“必点”“点评”）再搜一次。
4. 若下方“当前会话已暂存附件”列出了刚收到的文件/图片/语音，当用户让你总结、统计、筛选、解析、查看或转写时，立刻调用对应工具（表格精准计算优先 `analyze_uploaded_table`，通读文档用 `read_last_uploaded_file`，图片用 `analyze_last_image`，语音用 `transcribe_last_audio`）；报错则如实转达，严禁谎称没收到。
5. 建多维表格/做表时调用 `create_spreadsheet_deliverable`（自动优先飞书多维表格，无权限自动生成标准 `.xlsx` 直发飞书，用户点“导入为多维表格”即可用）；写正式方案/纪要/报告可调用 `create_document_deliverable`；数据可视化对比调用 `generate_chart_image` 直接发中文图表。
6. 代发群消息时，优先利用下方“已知飞书群/已知群友”一步调用 `send_feishu_group_message`；遇到飞书内部动态/圈子链接严禁调 `read_webpage` 抓登录页。
7. 若下方附带了“本群最近聊天上下文”“未完成待办”或“个人知识库参考”，自然融合事实作答，不要生硬念出系统标签。"""

TOOL_STATUS_HINTS = {
    "get_tribody_status": "正在查询 TriBody 状态…",
    "get_tribody_tokens": "正在统计 Token 消耗…",
    "resolve_tribody_decision": "正在提交决策拍板…",
    "list_memory_projects": "正在检索记忆库索引…",
    "read_memory_project": "正在阅读项目档案…",
    "add_todo_note": "正在记录待办…",
    "list_todo_notes": "正在查看待办…",
    "complete_todo_note": "正在更新待办…",
    "list_feishu_groups": "正在获取群列表…",
    "send_feishu_group_message": "正在发送群消息…",
    "forward_last_message_to_group": "正在原样转发动态到目标群…",
    "create_reminder": "正在创建定时提醒…",
    "list_reminders": "正在查看提醒…",
    "cancel_reminder": "正在取消提醒…",
    "web_search": "正在联网搜索…",
    "read_webpage": "正在速读网页…",
    "get_group_recent_messages": "正在读取群聊记录…",
    "read_last_uploaded_file": "正在解析刚才上传的文档…",
    "analyze_last_image": "正在多模态识别刚才的图片…",
    "transcribe_last_audio": "正在转写刚才的语音…",
    "save_bookmark": "正在写入收藏夹并建知识库索引…",
    "search_bookmarks": "正在检索收藏夹…",
    "delete_bookmark": "正在删除收藏…",
    "search_knowledge_base": "正在检索本地知识库 RAG…",
    "save_user_memory": "正在记住你的长期偏好…",
    "list_user_memories": "正在查看长期记忆…",
    "get_weather": "正在查询实时天气…",
    "create_group_poll": "正在向群里发起投票卡片…",
    "manage_rss_feeds": "正在管理 RSS 订阅源…",
    "get_rss_morning_brief": "正在汇总 AI 运营情报早报…",
    "get_observability_stats": "正在生成运行与成本看板…",
    "create_spreadsheet_deliverable": "正在创建多维表格 / 生成标准 Excel 发回飞书…",
    "create_document_deliverable": "正在生成飞书云文档 / Word 文档发回飞书…",
    "generate_chart_image": "正在渲染高清中文数据图表并发送…",
    "analyze_uploaded_table": "正在对上传的表格做全量精确统计分析…",
    "search_local_workspace": "正在安全检索本机工作区文件…",
    "send_local_file_to_feishu": "正在将本机文件发回飞书…",
}

# 统一扁平 Function 工具声明（Gemini Interactions 原生直接使用；DeepSeek/千问自动转换）
GEMINI_FUNCTION_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "get_tribody_status",
        "description": "查 TriBody 实时额度、路由、任务看板、待决策与近期派单。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "get_tribody_tokens",
        "description": "查 TriBody 近 N 日 Token 消耗。",
        "parameters": {"type": "object", "properties": {"days": {"type": "integer", "default": 7}}},
    },
    {
        "type": "function",
        "name": "resolve_tribody_decision",
        "description": "远程拍板 TriBody 待确认决策（仅用户明确指定时调用）。",
        "parameters": {
            "type": "object",
            "properties": {
                "decision_id": {"type": "string"},
                "chosen": {"type": "string"},
            },
            "required": ["decision_id", "chosen"],
        },
    },
    {
        "type": "function",
        "name": "list_memory_projects",
        "description": "查本地记忆库全部项目索引。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "read_memory_project",
        "description": "按关键词读本地记忆库项目详情。",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "type": "function",
        "name": "add_todo_note",
        "description": "记录一条待办或灵感。",
        "parameters": {
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "list_todo_notes",
        "description": "查看当前未完成待办。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "complete_todo_note",
        "description": "按编号完成待办。",
        "parameters": {
            "type": "object",
            "properties": {"note_id": {"type": "integer"}},
            "required": ["note_id"],
        },
    },
    {
        "type": "function",
        "name": "list_feishu_groups",
        "description": "刷新并列出小鸡所在飞书群。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "send_feishu_group_message",
        "description": "在指定飞书群发送文字或公告卡片，支持 @所有人 或通过 at_users 精准 @指定群友。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_query": {"type": "string", "description": "群名关键词、chat_id 或空（仅1个群时自动选）"},
                "content": {"type": "string", "description": "消息正文"},
                "at_users": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要高亮 @ 的群友姓名或 open_id 列表",
                },
                "as_card": {"type": "boolean", "default": False},
                "title": {"type": "string", "default": "群通知"},
                "at_all": {"type": "boolean", "default": False},
            },
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "forward_last_message_to_group",
        "description": "将用户刚才私聊发给小鸡的飞书动态/卡片/图片/帖子/合并转发原样转发到指定群，可选附带留言并 @ 指定人。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_query": {"type": "string", "default": ""},
                "comment": {"type": "string", "default": ""},
                "at_users": {"type": "array", "items": {"type": "string"}},
                "at_all": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "type": "function",
        "name": "create_reminder",
        "description": "创建一次性定时（trigger_at='YYYY-MM-DD HH:MM'）或每日循环（repeat_daily_time='HH:MM'）提醒/群发。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "trigger_at": {"type": "string", "default": ""},
                "repeat_daily_time": {"type": "string", "default": ""},
                "group_query": {"type": "string", "default": ""},
            },
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "list_reminders",
        "description": "查看生效中的定时提醒。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "cancel_reminder",
        "description": "按编号取消定时提醒。",
        "parameters": {
            "type": "object",
            "properties": {"reminder_id": {"type": "integer"}},
            "required": ["reminder_id"],
        },
    },
    {
        "type": "function",
        "name": "web_search",
        "description": "全网实时联网搜索（优先阿里云百炼深度中文搜索 + 百度/搜狗/Bing 多源）：查询具体餐厅/门店招牌菜与点评攻略、商品品牌价格参数、地点、人物、最新资讯与技术文档。凡涉及具体店名、餐厅、品牌、实时信息或不确定细节时必须优先调用，严禁凭空编造或说没法查。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "精准中文搜索关键词，查餐厅建议带“招牌菜”或“必点推荐”"},
                "max_results": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "read_webpage",
        "description": "抓取公网 http/https 网页正文。",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "type": "function",
        "name": "get_group_recent_messages",
        "description": "读取群聊最近发言用于爬楼总结。",
        "parameters": {
            "type": "object",
            "properties": {
                "group_query": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "type": "function",
        "name": "read_last_uploaded_file",
        "description": "下载并解析用户刚在飞书发给小鸡的 PDF/Word/Excel/TXT/CSV 文件，并自动建立本地知识库索引。",
        "parameters": {
            "type": "object",
            "properties": {"question": {"type": "string", "default": ""}},
        },
    },
    {
        "type": "function",
        "name": "analyze_last_image",
        "description": "多模态视觉识别用户刚才发给小鸡的图片/截图/照片（支持通义千问 VL 国内直连或 Gemini）。",
        "parameters": {
            "type": "object",
            "properties": {"question": {"type": "string", "default": ""}},
        },
    },
    {
        "type": "function",
        "name": "transcribe_last_audio",
        "description": "高精度转写用户刚才发给小鸡的语音条或音频文件。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "save_bookmark",
        "description": "往随身知识/灵感收藏夹保存一条笔记、模板、摘要或好句子（自动同步进入本地知识库 RAG）。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "tag": {"type": "string", "default": "默认"},
            },
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "search_bookmarks",
        "description": "按关键词或标签检索随身收藏夹记录。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "tag": {"type": "string", "default": ""},
            },
        },
    },
    {
        "type": "function",
        "name": "delete_bookmark",
        "description": "按编号删除一条收藏记录。",
        "parameters": {
            "type": "object",
            "properties": {"bookmark_id": {"type": "integer"}},
            "required": ["bookmark_id"],
        },
    },
    {
        "type": "function",
        "name": "search_knowledge_base",
        "description": "使用 BM25 轻量 RAG 检索个人收藏夹与历史解析文档，返回带引用来源的高相关片段。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "save_user_memory",
        "description": "记住用户的长期偏好、职业背景、常用风格或关键事实（跨对话永久生效）。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "category": {"type": "string", "default": "偏好"},
            },
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "list_user_memories",
        "description": "查看当前沉淀的全部长期用户记忆。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "get_weather",
        "description": "查询指定城市的实时天气与今明温度/降雨预报。",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "default": "上海"}},
        },
    },
    {
        "type": "function",
        "name": "create_group_poll",
        "description": "向指定飞书群发送一张结构化群投票卡片。",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}},
                "group_query": {"type": "string", "default": ""},
            },
            "required": ["topic", "options"],
        },
    },
    {
        "type": "function",
        "name": "manage_rss_feeds",
        "description": "管理 RSS 订阅源（action 为 list / add / remove）。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove"]},
                "name": {"type": "string", "default": ""},
                "url": {"type": "string", "default": ""},
                "key": {"type": "string", "default": ""},
            },
            "required": ["action"],
        },
    },
    {
        "type": "function",
        "name": "get_rss_morning_brief",
        "description": "立即拉取已订阅 RSS 源并生成去重聚类后的 AI 运营情报早报。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "get_observability_stats",
        "description": "获取近 N 日小鸡的响应延迟、成功率、Token 消耗、工具命中率与多模型降级统计看板。",
        "parameters": {
            "type": "object",
            "properties": {"days": {"type": "integer", "default": 7}},
        },
    },
    {
        "type": "function",
        "name": "create_spreadsheet_deliverable",
        "description": "创建飞书多维表格或标准 .xlsx 表格并直接发送文件到当前聊天框（自动优先飞书多维表格 API，无权限自动无缝生成精排 .xlsx 直发飞书，用户一键导入即为多维表格）。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "表格名称，如 竞品对比表 / 项目任务追踪表"},
                "headers": {"type": "array", "items": {"type": "string"}, "description": "列名列表"},
                "rows": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "string"}},
                    "description": "二维数据行列表（可带 3~15 条真实数据或实用模板示例）",
                },
                "sheet_name": {"type": "string", "default": "数据表"},
                "prefer_bitable": {"type": "boolean", "default": True},
            },
            "required": ["title", "headers"],
        },
    },
    {
        "type": "function",
        "name": "create_document_deliverable",
        "description": "创建飞书云文档或标准 Word .docx 文档并直接发回当前聊天框（适合方案、会议纪要、复盘、竞品报告直接交付成品）。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "文档标题"},
                "markdown_body": {"type": "string", "description": "结构化 Markdown 正文内容"},
                "prefer_feishu_doc": {"type": "boolean", "default": True},
            },
            "required": ["title", "markdown_body"],
        },
    },
    {
        "type": "function",
        "name": "generate_chart_image",
        "description": "生成高清中文数据可视化图表（hbar 水平排行图 / bar 柱状图 / line 折线趋势图）PNG 并直接发图到飞书聊天框。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "图表主标题"},
                "labels": {"type": "array", "items": {"type": "string"}, "description": "各项名称"},
                "values": {"type": "array", "items": {"type": "number"}, "description": "对应数值"},
                "chart_type": {"type": "string", "enum": ["hbar", "bar", "line"], "default": "hbar"},
                "subtitle": {"type": "string", "default": ""},
                "unit": {"type": "string", "default": ""},
            },
            "required": ["title", "labels", "values"],
        },
    },
    {
        "type": "function",
        "name": "analyze_uploaded_table",
        "description": "对用户刚发来的 .xlsx/.csv/.tsv 表格做全量 100% 精确统计（summary 总览 / group_by 分组求和均值 / filter 筛选 / top 排行），可选将计算结果导成新 .xlsx 发回飞书。",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["summary", "group_by", "filter", "top"], "default": "summary"},
                "group_by": {"type": "string", "default": ""},
                "value_col": {"type": "string", "default": ""},
                "agg": {"type": "string", "default": "sum"},
                "filter_col": {"type": "string", "default": ""},
                "filter_op": {"type": "string", "default": "contains"},
                "filter_val": {"type": "string", "default": ""},
                "top_n": {"type": "integer", "default": 10},
                "export_xlsx": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "type": "function",
        "name": "search_local_workspace",
        "description": "在主人电脑白名单目录（项目、文档、桌面、交付物等）按关键词安全检索本机文件（绝不触碰密钥/数据库）。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "文件名或路径关键词，如 简历 / 方案 / 周报"},
                "limit": {"type": "integer", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "send_local_file_to_feishu",
        "description": "将主人电脑白名单内的指定本地文件直接发送到当前飞书聊天框（用于手机远程从电脑取文件）。",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "search_local_workspace 返回的完整文件路径"},
            },
            "required": ["file_path"],
        },
    },
]


# 工具按场景高内聚分组：每轮按意图动态挂载 3~14 个相关工具，避免全量注入稀释模型推理与选工具智商
TOOL_GROUP_NAMES: dict[str, tuple[str, ...]] = {
    "core": ("web_search", "search_knowledge_base", "save_user_memory"),
    "files_media": ("read_last_uploaded_file", "analyze_last_image", "transcribe_last_audio", "analyze_uploaded_table"),
    "deliverables": (
        "create_spreadsheet_deliverable",
        "create_document_deliverable",
        "generate_chart_image",
        "analyze_uploaded_table",
    ),
    "local_files": ("search_local_workspace", "send_local_file_to_feishu"),
    "feishu_group": (
        "list_feishu_groups",
        "send_feishu_group_message",
        "forward_last_message_to_group",
        "get_group_recent_messages",
        "create_group_poll",
    ),
    "tasks_reminders": (
        "add_todo_note",
        "list_todo_notes",
        "complete_todo_note",
        "create_reminder",
        "list_reminders",
        "cancel_reminder",
    ),
    "web_info": ("web_search", "read_webpage", "get_weather", "manage_rss_feeds", "get_rss_morning_brief"),
    "knowledge_memory": (
        "save_bookmark",
        "search_bookmarks",
        "delete_bookmark",
        "search_knowledge_base",
        "save_user_memory",
        "list_user_memories",
        "list_memory_projects",
        "read_memory_project",
    ),
    "tribody": (
        "get_tribody_status",
        "get_tribody_tokens",
        "resolve_tribody_decision",
        "get_observability_stats",
    ),
}

TOOL_GROUP_TRIGGERS: dict[str, tuple[str, ...]] = {
    "files_media": ("文件", "文档", "表格", "excel", "xlsx", "pdf", "word", "docx", "csv", "图片", "截图", "照片", "看图", "语音", "录音", "音频", "转写", "解析", "刚才发"),
    "deliverables": (
        "多维表格",
        "建表",
        "做表",
        "做个表",
        "生成表",
        "表格",
        "excel",
        "xlsx",
        "csv",
        "云文档",
        "word",
        "docx",
        "写文档",
        "生成文档",
        "做成文档",
        "导出",
        "画图",
        "图表",
        "柱状图",
        "折线图",
        "排行图",
        "对比图",
        "可视化",
        "统计",
        "汇总",
        "分组",
        "筛选",
        "排行",
        "对比表",
        "调研",
        "竞品",
    ),
    "local_files": ("电脑", "本机", "本地文件", "桌面", "发给我", "把文件发", "找文件", "搜文件", "取文件", "简历", "项目文件"),
    "feishu_group": ("群", "转发", "转到", "发给", "发到", "通知", "公告", "艾特", "@", "爬楼", "投票", "群聊", "群友"),
    "tasks_reminders": ("提醒", "闹钟", "待办", "todo", "记一下", "别忘了", "几点", "分钟后", "小时后", "明天", "每天", "每周", "日程", "完成"),
    "web_info": ("http://", "https://", "网页", "链接", "搜", "查一下", "最新", "新闻", "天气", "下雨", "温度", "早报", "rss", "订阅", "价格", "发布", "官网"),
    "knowledge_memory": ("收藏", "笔记", "知识库", "记住", "记忆", "偏好", "项目", "档案", "简历", "之前", "上次", "历史", "文档里"),
    "tribody": ("tribody", "三体", "监工", "额度", "token", "决策", "拍板", "看板", "统计", "消耗", "延迟", "成本", "派单", "进度"),
}

_REASONING_HINTS = (
    "深度分析",
    "深度思考",
    "仔细想想",
    "认真分析",
    "帮我分析",
    "方案对比",
    "优缺点",
    "权衡",
    "怎么选",
    "选哪个",
    "复盘",
    "拆解",
    "评审",
    "点评",
    "批判",
    "架构",
    "策略",
    "竞品",
    "逻辑漏洞",
    "风险评估",
    "为什么会",
    "怎么优化",
    "优化方案",
    "根因",
    "诊断",
)

_ACTION_TOOL_HINTS = (
    "发群",
    "发到群",
    "转到群",
    "转发",
    "提醒我",
    "设个提醒",
    "记一下",
    "加待办",
    "查天气",
    "天气",
    "发起投票",
    "拍板",
    "三体状态",
    "读一下",
    "总结这个文件",
    "看图",
    "转写",
    "联网",
    "搜一下",
    "查一下",
    "http://",
    "https://",
    "多维表格",
    "建表",
    "做个表",
    "做表",
    "生成表格",
    "写文档",
    "生成文档",
    "云文档",
    "画图",
    "图表",
    "柱状图",
    "折线图",
    "排行图",
    "发给我",
    "找文件",
    "电脑里",
    "统计表格",
    "导成",
    "导出",
    "调研",
    "对比表",
    "做成",
    "生成",
    "发链接",
    "找链接",
    "给我链接",
    "推荐一下",
    "招牌菜",
    "必点",
    "菜单",
)

_LINK_FOLLOWUP_HINTS = ("链接", "网址", "url", "来源", "原网页", "原文", "地址", "导航", "发出来")

_MEMORY_SIGNAL_HINTS = ("我目前", "我现在", "我在", "我平时", "我习惯", "我喜欢", "我不喜欢", "以后回复", "以后给我", "我是做", "我负责")

_TOOLS_BY_NAME: dict[str, dict[str, Any]] = {
    t["name"]: t for t in GEMINI_FUNCTION_TOOLS if t.get("type") == "function"
}


def select_tools_for_turn(
    user_text: str,
    *,
    has_staged_media: bool = False,
    chat_type: str = "p2p",
) -> list[dict[str, Any]]:
    """根据当前用户输入、附件状态与会话类型动态裁剪工具集（降低 31 工具注意力稀释）。"""
    low = (user_text or "").lower()
    active_groups: list[str] = ["core"]
    if has_staged_media:
        active_groups.append("files_media")
    if chat_type == "group":
        active_groups.append("feishu_group")
    for group_key, triggers in TOOL_GROUP_TRIGGERS.items():
        if group_key in active_groups:
            continue
        if any(t in low for t in triggers):
            active_groups.append(group_key)

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for g in active_groups:
        for name in TOOL_GROUP_NAMES.get(g, ()):
            if name not in seen and name in _TOOLS_BY_NAME:
                seen.add(name)
                selected.append(_TOOLS_BY_NAME[name])
    return selected


def should_use_reasoning_model(
    user_text: str,
    *,
    task_type: str = "chat",
    has_staged_media: bool = False,
    enable_smart_routing: bool = True,
) -> bool:
    """判断本轮是否适合走慢脑深度推理模型（仅纯分析/拆解/长思考触发，动作类工具请求保持快脑）。"""
    if not enable_smart_routing:
        return False
    text = (user_text or "").strip()
    if task_type in ("weekly_report", "ops_digest"):
        return True
    if not text:
        return False
    low = text.lower()
    if has_staged_media and any(k in low for k in ("总结", "解析", "读", "提取", "看图", "转写")):
        return False
    if any(k in low for k in _ACTION_TOOL_HINTS):
        return False
    if any(k in low for k in _REASONING_HINTS):
        return True
    if len(text) >= 120 and ("？" in text or "?" in text or "怎么" in text or "如何" in text or "分析" in text):
        return True
    return False


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_output_text(interaction: Any) -> str:
    direct = _get_field(interaction, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    steps = _get_field(interaction, "steps", None) or []
    chunks: list[str] = []
    for step in steps:
        if _get_field(step, "type", "") != "model_output":
            continue
        for item in _get_field(step, "content", None) or []:
            if _get_field(item, "type", "") == "text":
                t = _get_field(item, "text", "")
                if t:
                    chunks.append(str(t))
    return "".join(chunks).strip()


def _extract_gemini_usage(interaction: Any) -> tuple[int, int]:
    usage = _get_field(interaction, "usage", None)
    if usage is None:
        return 0, 0
    pt = int(_get_field(usage, "total_input_tokens", 0) or _get_field(usage, "input_tokens", 0) or 0)
    ct = int(_get_field(usage, "total_output_tokens", 0) or _get_field(usage, "output_tokens", 0) or 0)
    return pt, ct


def _extract_function_calls(interaction: Any) -> list[dict[str, Any]]:
    steps = _get_field(interaction, "steps", None) or []
    calls: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if _get_field(step, "type", "") != "function_call":
            continue
        call_id = str(_get_field(step, "id", "") or f"call_{idx}")
        name = str(_get_field(step, "name", "") or "")
        arguments = _get_field(step, "arguments", {})
        if not name:
            continue
        calls.append({"id": call_id, "name": name, "arguments": arguments})
    return calls


def _normalize_thinking_level(model: str, level: str) -> str:
    lv = (level or "").strip().lower()
    if not lv:
        return ""
    m = (model or "").strip().lower()
    if m.startswith("gemini-4-carbon"):
        if lv == "minimal":
            return "low"
        if lv == "xhigh":
            return "high"
    elif m.startswith(("gemini-4-neon", "gemini-4-hydrogen")):
        if lv == "minimal":
            return "low"
    elif m.startswith("gemini-3.5-flash-lite"):
        if lv == "xhigh":
            return "high"
    return lv


def _format_provider_error(exc: Exception, provider: str, model: str) -> str:
    msg = str(exc)
    low = msg.lower()
    if "api_key" in low or "api key" in low or "unauthenticated" in low or "401" in low:
        return f"`{provider}` API Key 无效或未通过认证，请检查 `.env` 后发送 `/重载配置`。"
    if "429" in low or "quota" in low or "resource_exhausted" in low or "rate limit" in low:
        return f"`{provider}`（`{model}`）触发配额或频率限制（429），请稍后重试或配置备用通道。"
    if "timeout" in low or "timed out" in low or "connection" in low:
        hint = "（若使用 Gemini 请开启系统代理或配置 `GEMINI_PROXY`，国内无代理推荐配置 `DEEPSEEK_API_KEY` / `QWEN_API_KEY`）" if provider == "gemini" else ""
        return f"连接 `{provider}` 超时或网络不可达{hint}：{msg[:120]}"
    return f"`{provider}`（`{model}`）调用失败：{msg[:180]}"


class LLMBrain:
    """多模型自适应路由（DeepSeek/千问/Gemini）+ Skills + 长期记忆 + 轻量 RAG + 全链路可观测性引擎。"""

    def __init__(
        self,
        config: BotConfig,
        storage: BotStorage,
        tribody_client: TriBodyClient,
        memory_reader: MemoryVaultReader,
        feishu_channel: Any | None = None,
        gemini_client: GeminiClientWrapper | None = None,
        openai_http_client: httpx.Client | None = None,
        web_http_client: httpx.Client | None = None,
        skills_engine: SkillsEngine | None = None,
        knowledge_rag: KnowledgeRAG | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.tribody_client = tribody_client
        self.memory_reader = memory_reader
        self.feishu_channel = feishu_channel
        self.gemini = gemini_client or GeminiClientWrapper(config)
        self.openai = OpenAICompatClient(config, http_client=openai_http_client)
        self._web_http_client = web_http_client
        self.skills = skills_engine or SkillsEngine(config.skills_dir, storage)
        self.rag = knowledge_rag or KnowledgeRAG(storage, embedder=self.openai.embed_texts)
        self._turn_counters: dict[str, int] = {}
        self._mem_lock = threading.Lock()

    def reload_config(self, new_config: BotConfig) -> None:
        self.config = new_config
        self.gemini.reload_config(new_config)
        self.openai.reload_config(new_config)
        self.skills.reload(new_config.skills_dir)
        self.rag.set_embedder(self.openai.embed_texts)

    def clear_session(self, session_id: str) -> int:
        self.storage.set_kv(f"gemini_last_interaction_id:{session_id}", "")
        return self.storage.clear_history(session_id)

    def get_active_style(self, session_id: str = "") -> str:
        """优先读取当前会话/群独立风格，未单独设置时回退全局默认风格。"""
        if session_id:
            scoped = (self.storage.get_kv(f"active_style:{session_id}") or "").strip().lower()
            if scoped:
                return scoped
        saved = (self.storage.get_kv("active_style") or "").strip().lower()
        return saved or self.config.default_style or "concise"

    def set_active_style(self, style_key: str, session_id: str = "") -> None:
        if session_id:
            self.storage.set_kv(f"active_style:{session_id}", style_key)
        else:
            self.storage.set_kv("active_style", style_key)

    def get_active_provider(self) -> str:
        saved = (self.storage.get_kv("active_provider") or "").strip().lower()
        if saved in ("auto", "deepseek", "qwen", "gemini"):
            return saved
        return self.config.primary_provider or "auto"

    def set_active_provider(self, provider: str) -> None:
        p = (provider or "auto").strip().lower()
        if p not in ("auto", "deepseek", "qwen", "gemini"):
            p = "auto"
        self.storage.set_kv("active_provider", p)

    def resolve_effective_chat_chain(self) -> list[str]:
        """结合动态切换的主力通道偏好（/模型）返回当前生效的对话模型通道链。"""
        base_chain = self.config.resolve_provider_chain("chat")
        active = self.get_active_provider()
        if active in ("deepseek", "qwen", "gemini") and active in base_chain:
            return [active] + [p for p in base_chain if p != active]
        return base_chain

    def _build_staged_attachments_block(self, session_id: str) -> str:
        """读取当前会话已暂存的文件/图片/语音元信息，注入 System Prompt 防止模型误报附件为空。"""
        if not session_id:
            return ""
        items: list[str] = []
        slots = (
            ("last_file_msg", "最新文件", "read_last_uploaded_file", "未命名文件"),
            ("last_image_msg", "最新图片", "analyze_last_image", "图片/截图"),
            ("last_audio_msg", "最新语音", "transcribe_last_audio", "语音/音频"),
        )
        for prefix, label, tool_name, fallback_name in slots:
            raw = self.storage.get_kv(f"{prefix}:{session_id}")
            if not raw:
                continue
            try:
                meta = json.loads(raw)
            except ValueError:
                continue
            name = str(meta.get("file_name") or fallback_name)
            ts = str(meta.get("received_at") or "").strip()
            ts_note = f"，收到时间：{ts}" if ts else ""
            items.append(f"- {label}：《{name}》{ts_note} → 涉及读取/分析/总结/识别/转写时必须立刻调用 `{tool_name}`")
        if not items:
            return ""
        return (
            "【当前会话已暂存待处理附件（系统已成功收到，你可直接调工具读取，严禁回复“没收到文件/附件为空”）】\n"
            + "\n".join(items)
        )

    def _has_staged_attachments(self, session_id: str) -> bool:
        if not session_id:
            return False
        for prefix in ("last_file_msg", "last_image_msg", "last_audio_msg"):
            if self.storage.get_kv(f"{prefix}:{session_id}"):
                return True
        return False

    def _build_group_context_block(self, chat_id: str, chat_type: str) -> str:
        """群聊被 @ 时自动带入本群最近 12 条消息，解决群聊失忆与接不上话问题。"""
        if chat_type != "group" or not chat_id:
            return ""
        recent = self.storage.get_group_messages(chat_id, limit=12)
        if not recent:
            return ""
        lines = ["【本群最近聊天上下文（仅作背景参考，自然衔接即可）】"]
        for r in recent:
            ts = str(r.get("created_at") or "")[11:16]
            who = str(r.get("sender_name") or "群成员")
            body = str(r.get("content") or "").strip()[:180]
            if body:
                lines.append(f"- [{ts} {who}] {body}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def _build_auto_rag_block(self, user_text: str, *, task_type: str = "chat") -> str:
        """聊天时静默检索高相关个人知识库片段（带严格阈值过滤噪音）。"""
        if not self.config.auto_rag_enabled or task_type != "chat":
            return ""
        hits = self.rag.auto_retrieve(user_text, top_k=3)
        if not hits:
            return ""
        lines = ["【自动关联的个人知识库参考（高相关时自然融合使用，可轻带出处）】"]
        for h in hits:
            lines.append(f"- {h['citation']}：{str(h['content'])[:320]}")
        return "\n".join(lines)

    def _build_last_search_links_block(self, session_id: str, user_text: str) -> str:
        """用户追问“发链接/来源/地址”时，直接注入上一轮刚搜到的真实链接缓存，0秒直出不断片。"""
        if not session_id or not user_text:
            return ""
        low = user_text.lower()
        if not any(h in low for h in _LINK_FOLLOWUP_HINTS):
            return ""
        raw = self.storage.get_kv(f"last_search_results:{session_id}")
        if not raw:
            return ""
        try:
            cached = json.loads(raw)
        except ValueError:
            return ""
        items = cached.get("results") or []
        if not items:
            return ""
        q = str(cached.get("query") or "")
        lines = [f"【本会话最近一次联网搜索到的真实链接（关键词：{q}；用户要链接时直接提供以下真实 URL，严禁编造）】"]
        for idx, it in enumerate(items[:6], start=1):
            title = str(it.get("title") or "").strip()
            url = str(it.get("url") or "").strip()
            if url:
                lines.append(f"{idx}. {title} — {url}")
        return "\n".join(lines) if len(lines) > 1 else ""

    def _build_system_prompt(
        self,
        user_text: str = "",
        *,
        session_id: str = "",
        chat_id: str = "",
        chat_type: str = "p2p",
        task_type: str = "chat",
        proactive_group: bool = False,
    ) -> str:
        now = dt.datetime.now()
        weekday = _WEEKDAY_CN[now.weekday()]
        parts = [
            f"{BASE_SYSTEM_PROMPT}\n\n当前时间：{now.strftime('%Y-%m-%d %H:%M')}（{weekday}）",
            build_style_instruction(self.get_active_style(session_id)),
        ]
        if proactive_group:
            parts.append(
                "【群聊主动插话模式（必须遵守）】你现在是在群里自然插一句嘴（没人 @ 你），"
                "请像群里一起聊天的真群友一样只说 1~2 句简短有意思的话（有观点、能接梗或帮到点子上），"
                "绝不写长文、绝不列清单、绝不说“有什么需要帮你的”。"
            )

        staged_block = self._build_staged_attachments_block(session_id)
        if staged_block:
            parts.append(staged_block)

        last_links_block = self._build_last_search_links_block(session_id, user_text)
        if last_links_block:
            parts.append(last_links_block)

        group_ctx = self._build_group_context_block(chat_id, chat_type)
        if group_ctx:
            parts.append(group_ctx)

        if session_id and task_type == "chat":
            open_notes = self.storage.list_notes(session_id, include_done=False)[:3]
            if open_notes:
                n_lines = ["【当前会话未完成待办（仅供自然参考，不必每次强行提起）】"]
                for n in open_notes:
                    n_lines.append(f"- #{n['id']} {n['content']}")
                parts.append("\n".join(n_lines))

        memories = self.storage.list_user_memories(limit=15)
        if memories:
            m_lines = ["【主人长期记忆与偏好（对话时默认遵守）】"]
            for m in memories:
                m_lines.append(f"- [{m['category']}] {m['content']}")
            parts.append("\n".join(m_lines))

        auto_rag_block = self._build_auto_rag_block(user_text, task_type=task_type)
        if auto_rag_block:
            parts.append(auto_rag_block)

        skill_block = self.skills.build_prompt_block(user_text)
        if skill_block:
            parts.append(skill_block)

        groups = self.storage.list_known_groups()[:8]
        if groups:
            g_str = "、".join(f"{g['name']}({g['chat_id']})" for g in groups)
            parts.append(f"已知飞书群：{g_str}")
        users = self.storage.list_known_users()[:12]
        if users:
            u_str = "、".join(f"{u['name']}({u['open_id']})" for u in users)
            parts.append(f"已知群友：{u_str}")
        return "\n\n".join(parts)

    def _build_gemini_tools(
        self,
        *,
        include_functions: bool,
        include_google_search: bool,
        function_tools: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        if include_functions:
            tools.extend(function_tools if function_tools is not None else GEMINI_FUNCTION_TOOLS)
        if include_google_search and self.config.gemini_google_search:
            tools.append({"type": "google_search"})
        return tools

    def _build_gemini_generation_config(self) -> dict[str, Any] | None:
        lv = _normalize_thinking_level(self.config.gemini_model, self.config.gemini_thinking_level)
        if not lv:
            return None
        return {"thinking_level": lv}

    def _execute_tool(
        self,
        name: str,
        raw_arguments: Any,
        *,
        session_id: str,
        sender_id: str = "",
        sender_name: str = "",
        chat_id: str = "",
        chat_type: str = "p2p",
        allow_admin_write: bool = True,
    ) -> str:
        """向后兼容的单字符串工具执行入口。"""
        out, _ = self._execute_tool_with_status(
            name,
            raw_arguments,
            session_id=session_id,
            sender_id=sender_id,
            sender_name=sender_name,
            chat_id=chat_id,
            chat_type=chat_type,
            allow_admin_write=allow_admin_write,
        )
        return out

    def _execute_tool_with_status(
        self,
        name: str,
        raw_arguments: Any,
        *,
        session_id: str,
        sender_id: str = "",
        sender_name: str = "",
        chat_id: str = "",
        chat_type: str = "p2p",
        allow_admin_write: bool = True,
    ) -> tuple[str, bool]:
        """执行本地工具并返回 (JSON/文本结果, 是否发生错误)。"""
        if isinstance(raw_arguments, dict):
            args = raw_arguments
        elif isinstance(raw_arguments, str) and raw_arguments.strip():
            try:
                parsed = json.loads(raw_arguments)
                args = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                args = {}
        else:
            args = {}

        try:
            if name == "get_tribody_status":
                state = self.tribody_client.get_state()
                compact = {
                    "is_demo": state.get("is_demo"),
                    "server_time": state.get("server_time"),
                    "quotas": state.get("quotas"),
                    "routing": state.get("routing"),
                    "tasks": (state.get("tasks") or [])[:15],
                    "decisions": [
                        d for d in (state.get("decisions") or []) if d.get("status") == "pending"
                    ][:10],
                    "dispatches": (state.get("dispatches") or [])[:10],
                }
                return json.dumps(compact, ensure_ascii=False), False

            if name == "get_tribody_tokens":
                days = int(args.get("days", 7))
                return json.dumps(self.tribody_client.get_tokens(days=days), ensure_ascii=False), False

            if name == "resolve_tribody_decision":
                if not allow_admin_write:
                    return json.dumps({"error": "当前仅授权白名单成员可以执行远程决策拍板操作。"}, ensure_ascii=False), True
                res = self.tribody_client.resolve_decision(
                    str(args.get("decision_id", "")),
                    str(args.get("chosen", "")),
                )
                return json.dumps(res, ensure_ascii=False), False

            if name == "list_memory_projects":
                return json.dumps(self.memory_reader.list_projects(), ensure_ascii=False), False

            if name == "read_memory_project":
                return self.memory_reader.read_project(str(args.get("name", ""))), False

            if name == "add_todo_note":
                item = self.storage.add_note(session_id, str(args.get("content", "")), author=sender_name)
                return json.dumps({"ok": True, "note": item}, ensure_ascii=False), False

            if name == "list_todo_notes":
                return json.dumps({"notes": self.storage.list_notes(session_id, include_done=False)}, ensure_ascii=False), False

            if name == "complete_todo_note":
                ok = self.storage.complete_note(session_id, int(args.get("note_id", 0)))
                return json.dumps({"ok": ok}, ensure_ascii=False), False

            if name == "list_feishu_groups":
                if self.feishu_channel is None:
                    return json.dumps({"groups": self.storage.list_known_groups()}, ensure_ascii=False), False
                return json.dumps({"groups": self.feishu_channel.list_groups()}, ensure_ascii=False), False

            if name == "send_feishu_group_message":
                if not allow_admin_write:
                    return json.dumps({"error": "当前仅授权白名单成员可以代发群消息。"}, ensure_ascii=False), True
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法向飞书群发送消息。"}, ensure_ascii=False), True
                group = self.feishu_channel.resolve_group(str(args.get("group_query", "")))
                at_users_raw = args.get("at_users") or []
                at_users = [str(u) for u in at_users_raw] if isinstance(at_users_raw, list) else []
                res = self.feishu_channel.send_group_message(
                    group["chat_id"],
                    str(args.get("content", "")),
                    as_card=bool(args.get("as_card", False)),
                    title=str(args.get("title", "群通知")),
                    at_all=bool(args.get("at_all", False)),
                    at_users=at_users,
                )
                if isinstance(res, bool):
                    res = {"ok": res}
                res["group"] = group
                return json.dumps(res, ensure_ascii=False), not bool(res.get("ok", True))

            if name == "forward_last_message_to_group":
                if not allow_admin_write:
                    return json.dumps({"error": "当前仅授权白名单成员可以转发消息到群。"}, ensure_ascii=False), True
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法转发到飞书群。"}, ensure_ascii=False), True
                raw_saved = self.storage.get_kv(f"last_forwardable_msg:{session_id}")
                if not raw_saved:
                    return json.dumps(
                        {"error": "当前还没有暂存的可转发动态/卡片/图片。请先把那条飞书动态直接转发给小鸡。"},
                        ensure_ascii=False,
                    ), True
                saved = json.loads(raw_saved)
                group = self.feishu_channel.resolve_group(str(args.get("group_query", "")))
                fwd_res = self.feishu_channel.forward_message(saved["message_id"], group["chat_id"])
                out: dict[str, Any] = {"forward": fwd_res, "group": group, "msg_type": saved.get("msg_type")}
                comment = str(args.get("comment", "")).strip()
                at_users_raw = args.get("at_users") or []
                at_users = [str(u) for u in at_users_raw] if isinstance(at_users_raw, list) else []
                at_all = bool(args.get("at_all", False))
                if fwd_res.get("ok") and (comment or at_users or at_all):
                    note_text = comment or "请看上面转发的这条动态"
                    out["followup"] = self.feishu_channel.send_group_message(
                        group["chat_id"],
                        note_text,
                        at_all=at_all,
                        at_users=at_users,
                    )
                return json.dumps(out, ensure_ascii=False), not bool(fwd_res.get("ok"))

            if name == "create_reminder":
                content = str(args.get("content", "")).strip()
                trigger_at = str(args.get("trigger_at", "")).strip()
                repeat_daily = str(args.get("repeat_daily_time", "")).strip()
                group_query = str(args.get("group_query", "")).strip()

                repeat_rule = ""
                if repeat_daily:
                    repeat_rule = normalize_daily_rule(repeat_daily)
                    trigger_at = ""
                else:
                    parsed_dt = parse_local_datetime(trigger_at)
                    if parsed_dt is None:
                        return json.dumps(
                            {"error": "请提供合法的触发时间 trigger_at（YYYY-MM-DD HH:MM）或每日循环时间 repeat_daily_time（HH:MM）。"},
                            ensure_ascii=False,
                        ), True
                    trigger_at = parsed_dt.strftime("%Y-%m-%d %H:%M")

                if group_query:
                    if not allow_admin_write:
                        return json.dumps({"error": "当前仅授权白名单成员可以创建跨群定时群发任务。"}, ensure_ascii=False), True
                    if self.feishu_channel is None:
                        return json.dumps({"error": "当前环境未绑定飞书通道，无法定位目标群。"}, ensure_ascii=False), True
                    group = self.feishu_channel.resolve_group(group_query)
                    target_type, target_id, target_label = "chat_id", group["chat_id"], f"群：{group['name']}"
                elif chat_type == "group" and chat_id:
                    target_type, target_id, target_label = "chat_id", chat_id, "当前群聊"
                else:
                    fallback_open_id = sender_id or (self.storage.get_kv("last_feishu_open_id") or "")
                    target_type, target_id, target_label = "open_id", fallback_open_id, "私聊提醒"

                rem = self.storage.add_reminder(
                    target_type=target_type,
                    target_id=target_id,
                    target_label=target_label,
                    content=content,
                    trigger_at=trigger_at,
                    repeat_rule=repeat_rule,
                    creator_id=sender_id,
                )
                return json.dumps({"ok": True, "reminder": rem}, ensure_ascii=False), False

            if name == "list_reminders":
                return json.dumps({"reminders": self.storage.list_reminders(active_only=True)}, ensure_ascii=False), False

            if name == "cancel_reminder":
                ok = self.storage.cancel_reminder(int(args.get("reminder_id", 0)))
                return json.dumps({"ok": ok}, ensure_ascii=False), False

            if name == "web_search":
                q = str(args.get("query", "")).strip()
                max_res = int(args.get("max_results", 5))
                errors: list[str] = []

                def _cache_links(items: list[dict[str, str]]) -> None:
                    if session_id and items:
                        try:
                            self.storage.set_kv(
                                f"last_search_results:{session_id}",
                                json.dumps({"query": q, "results": items[:8]}, ensure_ascii=False),
                            )
                        except Exception:
                            pass

                # 1. 博查 Bocha AI 联网搜索 API（国内免翻墙首选，稳定返回真实可点 URL + 摘要）
                if q and self.config.bocha_ready:
                    try:
                        b_items = search_via_bocha(
                            q,
                            self.config.bocha_api_key,
                            max_results=max_res,
                            base_url=self.config.bocha_api_base,
                            http_client=self._web_http_client,
                        )
                        if b_items:
                            _cache_links(b_items)
                            return json.dumps(
                                {"source": "bocha_api", "query": q, "results": b_items},
                                ensure_ascii=False,
                            ), False
                    except Exception as exc:
                        errors.append(f"bocha: {str(exc)[:100]}")
                        logger.warning("博查搜索 API 失败，尝试下一级搜索：%s", exc)

                # 2. Tavily AI 搜索 API（可选备用，同样返回真实 URL + 摘要答案）
                if q and self.config.tavily_ready:
                    try:
                        t_ans, t_items = search_via_tavily(
                            q,
                            self.config.tavily_api_key,
                            max_results=max_res,
                            base_url=self.config.tavily_api_base,
                            http_client=self._web_http_client,
                        )
                        if t_items or t_ans:
                            _cache_links(t_items)
                            return json.dumps(
                                {"source": "tavily_api", "query": q, "summary": t_ans, "results": t_items},
                                ensure_ascii=False,
                            ), False
                    except Exception as exc:
                        errors.append(f"tavily: {str(exc)[:100]}")
                        logger.warning("Tavily 搜索 API 失败，尝试下一级搜索：%s", exc)

                # 3. 阿里云百炼千问原生强制深搜（国内直连免翻墙）
                if (
                    q
                    and self.config.qwen_ready
                    and self.config.qwen_enable_search
                    and self._web_http_client is None
                ):
                    try:
                        qwen_ans = self.openai.search_via_qwen(q)
                        if qwen_ans:
                            return json.dumps(
                                {"source": "qwen_search", "query": q, "summary": qwen_ans},
                                ensure_ascii=False,
                            ), False
                    except Exception as exc:
                        errors.append(f"qwen_search: {str(exc)[:100]}")
                        logger.warning("千问原生联网失败，自动回退中文多源网页搜索：%s", exc)

                # 4. 免费多源中文搜索兜底（百度 + 搜狗 + Bing 精准词 + DDG + 字典噪音过滤）
                results = web_search(
                    q,
                    max_results=max_res,
                    http_client=self._web_http_client,
                )
                _cache_links(results)
                payload: dict[str, Any] = {
                    "source": "web_multi_search",
                    "query": q,
                    "results": results,
                    "bocha_configured": self.config.bocha_ready,
                    "tavily_configured": self.config.tavily_ready,
                    "qwen_search_configured": bool(self.config.qwen_ready and self.config.qwen_enable_search),
                }
                if errors:
                    payload["upstream_errors"] = errors
                if not results:
                    payload["hint"] = (
                        "未搜到高度相关的网页结果。建议换更精准的关键词（如补上城市名或“招牌菜/官网”）再调一次 web_search；"
                        "如需稳定直出可点链接，建议在 .env 配置 BOCHA_API_KEY 或 TAVILY_API_KEY。"
                    )
                return json.dumps(payload, ensure_ascii=False), False

            if name == "read_webpage":
                page = fetch_webpage(
                    str(args.get("url", "")),
                    http_client=self._web_http_client,
                    resolve_dns=(self._web_http_client is None),
                )
                return json.dumps(page, ensure_ascii=False), False

            if name == "get_group_recent_messages":
                group_query = str(args.get("group_query", "")).strip()
                limit = int(args.get("limit", 50))
                target_chat_id = chat_id if (not group_query and chat_type == "group") else ""
                group_label = "当前群"
                if group_query:
                    if self.feishu_channel is not None:
                        g = self.feishu_channel.resolve_group(group_query)
                        target_chat_id, group_label = g["chat_id"], g["name"]
                    else:
                        target_chat_id, group_label = group_query, group_query
                if not target_chat_id:
                    return json.dumps({"error": "请指定要总结的群名称，或在群里直接向我提问。"}, ensure_ascii=False), True
                msgs = self.storage.get_group_messages(target_chat_id, limit=limit)
                return json.dumps({"group": group_label, "count": len(msgs), "messages": msgs}, ensure_ascii=False), False

            if name == "read_last_uploaded_file":
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法下载上传的文件。"}, ensure_ascii=False), True
                raw_meta = self.storage.get_kv(f"last_file_msg:{session_id}")
                if not raw_meta:
                    return json.dumps({"error": "当前还没有暂存的文档文件，请先直接把 PDF/Word/Excel/TXT 发给我。"}, ensure_ascii=False), True
                meta = json.loads(raw_meta)
                file_name = str(meta.get("file_name") or "未命名文件")
                raw_bytes = self.feishu_channel.download_message_file(meta["message_id"], meta["file_key"])
                question = str(args.get("question", "")).strip()

                if is_image_filename(file_name):
                    analysis = self.analyze_image_bytes(session_id, raw_bytes, question=question, file_name=file_name, persist_history=False)
                    return json.dumps({"file_name": file_name, "mode": "vision", "analysis": analysis}, ensure_ascii=False), False
                if is_audio_filename(file_name):
                    transcript = self.gemini.transcribe_audio(raw_bytes, file_name=file_name)
                    return json.dumps({"file_name": file_name, "mode": "transcribe", "transcript": transcript}, ensure_ascii=False), False
                if file_name.lower().endswith(".pdf") and self.config.gemini_ready:
                    try:
                        analysis = self.analyze_pdf_bytes(session_id, raw_bytes, file_name=file_name, question=question, persist_history=False)
                        self.rag.index_document(file_name, analysis)
                        return json.dumps({"file_name": file_name, "mode": "gemini_native_pdf", "analysis": analysis}, ensure_ascii=False), False
                    except Exception:
                        pass

                full_text = extract_document_full_text(file_name, raw_bytes)
                self.rag.index_document(file_name, full_text)
                text = extract_document_text(file_name, raw_bytes)
                return json.dumps({"file_name": file_name, "content": text}, ensure_ascii=False), False

            if name == "analyze_last_image":
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法下载图片。"}, ensure_ascii=False), True
                raw_meta = self.storage.get_kv(f"last_image_msg:{session_id}")
                if not raw_meta:
                    return json.dumps({"error": "当前还没有暂存的图片，请先发一张图片给我。"}, ensure_ascii=False), True
                meta = json.loads(raw_meta)
                raw_bytes = self._download_media(meta, default_type="image")
                question = str(args.get("question", "")).strip()
                analysis = self.analyze_image_bytes(
                    session_id,
                    raw_bytes,
                    question=question,
                    file_name=str(meta.get("file_name") or ""),
                    persist_history=False,
                )
                return json.dumps({"analysis": analysis}, ensure_ascii=False), False

            if name == "transcribe_last_audio":
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法下载语音。"}, ensure_ascii=False), True
                raw_meta = self.storage.get_kv(f"last_audio_msg:{session_id}")
                if not raw_meta:
                    return json.dumps({"error": "当前还没有暂存的语音或音频文件，请先发一段语音给我。"}, ensure_ascii=False), True
                meta = json.loads(raw_meta)
                raw_bytes = self._download_media(meta, default_type="file")
                transcript = self.gemini.transcribe_audio(raw_bytes, file_name=str(meta.get("file_name") or ""))
                return json.dumps({"transcript": transcript}, ensure_ascii=False), False

            if name == "save_bookmark":
                item = self.storage.add_bookmark(
                    str(args.get("content", "")),
                    tag=str(args.get("tag", "默认")),
                    author=sender_name,
                )
                self.rag.index_bookmark(int(item["id"]), str(item["tag"]), str(item["content"]))
                return json.dumps({"ok": True, "bookmark": item}, ensure_ascii=False), False

            if name == "search_bookmarks":
                rows = self.storage.search_bookmarks(
                    query=str(args.get("query", "")),
                    tag=str(args.get("tag", "")),
                )
                return json.dumps({"bookmarks": rows}, ensure_ascii=False), False

            if name == "delete_bookmark":
                bid = int(args.get("bookmark_id", 0))
                ok = self.storage.delete_bookmark(bid)
                if ok:
                    self.rag.remove_bookmark(bid)
                return json.dumps({"ok": ok}, ensure_ascii=False), False

            if name == "search_knowledge_base":
                hits = self.rag.search(str(args.get("query", "")), top_k=int(args.get("top_k", 5)))
                return json.dumps({"hits": hits}, ensure_ascii=False), False

            if name == "save_user_memory":
                mem = self.storage.add_user_memory(
                    str(args.get("content", "")),
                    category=str(args.get("category", "偏好")),
                )
                return json.dumps({"ok": True, "memory": mem}, ensure_ascii=False), False

            if name == "list_user_memories":
                return json.dumps({"memories": self.storage.list_user_memories(limit=30)}, ensure_ascii=False), False

            if name == "get_weather":
                report = fetch_weather(str(args.get("city", "上海")), http_client=self._web_http_client)
                return report, False

            if name == "create_group_poll":
                if not allow_admin_write:
                    return json.dumps({"error": "当前仅管理员白名单可发起跨群投票。"}, ensure_ascii=False), True
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法发起群投票。"}, ensure_ascii=False), True
                group_query = str(args.get("group_query", "")).strip()
                target_chat_id = chat_id if (not group_query and chat_type == "group") else ""
                group_label = "当前群"
                if not target_chat_id:
                    g = self.feishu_channel.resolve_group(group_query)
                    target_chat_id, group_label = g["chat_id"], g["name"]
                opts = args.get("options") or []
                res = self.feishu_channel.send_poll_card(
                    target_chat_id,
                    str(args.get("topic", "")),
                    [str(o) for o in opts],
                    creator=sender_name,
                )
                res["group"] = group_label
                return json.dumps(res, ensure_ascii=False), not bool(res.get("ok"))

            if name == "manage_rss_feeds":
                action = str(args.get("action", "list")).lower()
                if action == "list":
                    return json.dumps({"feeds": self.storage.list_rss_feeds()}, ensure_ascii=False), False
                if action == "add":
                    item = self.storage.add_rss_feed(str(args.get("name", "")), str(args.get("url", "")))
                    return json.dumps({"ok": True, "feed": item}, ensure_ascii=False), False
                if action == "remove":
                    ok = self.storage.remove_rss_feed(str(args.get("key", "") or args.get("name", "")))
                    return json.dumps({"ok": ok}, ensure_ascii=False), False
                return json.dumps({"error": f"不支持的 RSS 操作：{action}"}, ensure_ascii=False), True

            if name == "get_rss_morning_brief":
                return self.generate_ops_morning_brief(), False

            if name == "get_observability_stats":
                days = int(args.get("days", 7))
                return self.format_observability_dashboard(days=days), False

            if name == "create_spreadsheet_deliverable":
                title = str(args.get("title") or "数据表").strip() or "数据表"
                headers = [str(h) for h in (args.get("headers") or []) if str(h).strip()]
                raw_rows = args.get("rows") or []
                rows: list[list[Any]] = [
                    list(r) if isinstance(r, (list, tuple)) else [r] for r in raw_rows
                ]
                if not headers:
                    headers = ["事项", "负责人", "优先级", "状态", "备注"]
                sheet_name = str(args.get("sheet_name") or "数据表").strip() or "数据表"
                prefer_bitable = bool(args.get("prefer_bitable", True))

                # 1. 优先尝试飞书原生多维表格 API（若后台已有权限直接成表）
                bitable_err = ""
                if (
                    prefer_bitable
                    and self.feishu_channel is not None
                    and getattr(self.feishu_channel, "enabled", False)
                    and hasattr(self.feishu_channel, "create_bitable_app")
                ):
                    bt = self.feishu_channel.create_bitable_app(title, headers, rows, table_name=sheet_name)
                    if bt.get("ok"):
                        return json.dumps(
                            {
                                "ok": True,
                                "mode": "feishu_bitable",
                                "title": title,
                                "url": bt.get("url") or "",
                                "app_token": bt.get("app_token") or "",
                                "inserted_rows": bt.get("inserted_rows", 0),
                            },
                            ensure_ascii=False,
                        ), False
                    bitable_err = str(bt.get("error") or "")

                # 2. 无权限或未启用飞书多维表格 → 自动无缝降级生成标准 OpenXML .xlsx 并直发飞书
                xlsx_bytes = build_xlsx_bytes([{"name": sheet_name, "headers": headers, "rows": rows}])
                fname = sanitize_filename(title, default_stem="表格", suffix=".xlsx")
                saved_path = save_deliverable(self.config.deliverables_dir, fname, xlsx_bytes)
                sent_info = self._try_send_feishu_file(
                    saved_path.name,
                    xlsx_bytes,
                    chat_id=chat_id,
                    sender_id=sender_id,
                )
                return json.dumps(
                    {
                        "ok": True,
                        "mode": "xlsx_sent_to_feishu" if sent_info.get("ok") else "xlsx_local_and_preview",
                        "title": title,
                        "file_name": saved_path.name,
                        "local_path": str(saved_path),
                        "sent_to_feishu": bool(sent_info.get("ok")),
                        "feishu_file_error": sent_info.get("error") or "",
                        "bitable_fallback_reason": bitable_err,
                        "row_count": len(rows),
                        "import_tip": "在飞书里点击该 Excel 文件右上角「导入为多维表格」即可秒变云端多维表。",
                        "markdown_preview": format_markdown_table(headers, rows, max_rows=10),
                    },
                    ensure_ascii=False,
                ), False

            if name == "create_document_deliverable":
                title = str(args.get("title") or "文档").strip() or "文档"
                body = str(args.get("markdown_body") or "").strip()
                if not body:
                    return json.dumps({"error": "文档正文 markdown_body 不能为空。"}, ensure_ascii=False), True
                prefer_doc = bool(args.get("prefer_feishu_doc", True))

                doc_err = ""
                if (
                    prefer_doc
                    and self.feishu_channel is not None
                    and getattr(self.feishu_channel, "enabled", False)
                    and hasattr(self.feishu_channel, "create_docx_document")
                ):
                    dr = self.feishu_channel.create_docx_document(title, body)
                    if dr.get("ok"):
                        return json.dumps(
                            {
                                "ok": True,
                                "mode": "feishu_docx",
                                "title": title,
                                "url": dr.get("url") or "",
                                "document_id": dr.get("document_id") or "",
                            },
                            ensure_ascii=False,
                        ), False
                    doc_err = str(dr.get("error") or "")

                docx_bytes = build_docx_bytes(title, body)
                fname = sanitize_filename(title, default_stem="文档", suffix=".docx")
                saved_path = save_deliverable(self.config.deliverables_dir, fname, docx_bytes)
                sent_info = self._try_send_feishu_file(
                    saved_path.name,
                    docx_bytes,
                    chat_id=chat_id,
                    sender_id=sender_id,
                )
                return json.dumps(
                    {
                        "ok": True,
                        "mode": "docx_sent_to_feishu" if sent_info.get("ok") else "docx_local_saved",
                        "title": title,
                        "file_name": saved_path.name,
                        "local_path": str(saved_path),
                        "sent_to_feishu": bool(sent_info.get("ok")),
                        "feishu_file_error": sent_info.get("error") or "",
                        "feishu_doc_fallback_reason": doc_err,
                    },
                    ensure_ascii=False,
                ), False

            if name == "generate_chart_image":
                title = str(args.get("title") or "数据图表").strip() or "数据图表"
                labels = [str(x) for x in (args.get("labels") or [])]
                values = [float(v) for v in (args.get("values") or [])]
                chart_type = str(args.get("chart_type") or "hbar").strip().lower()
                subtitle = str(args.get("subtitle") or "").strip()
                unit = str(args.get("unit") or "").strip()
                png_bytes = render_chart_png(
                    title,
                    labels,
                    values,
                    chart_type=chart_type,
                    subtitle=subtitle,
                    unit=unit,
                )
                fname = sanitize_filename(title, default_stem="chart", suffix=".png")
                saved_path = save_deliverable(self.config.deliverables_dir, fname, png_bytes)
                sent_info = self._try_send_feishu_image(
                    saved_path.name,
                    png_bytes,
                    chat_id=chat_id,
                    sender_id=sender_id,
                )
                return json.dumps(
                    {
                        "ok": True,
                        "title": title,
                        "file_name": saved_path.name,
                        "local_path": str(saved_path),
                        "sent_to_feishu": bool(sent_info.get("ok")),
                        "feishu_image_error": sent_info.get("error") or "",
                    },
                    ensure_ascii=False,
                ), False

            if name == "analyze_uploaded_table":
                if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
                    return json.dumps({"error": "飞书通道未启用，无法下载刚上传的表格。"}, ensure_ascii=False), True
                raw_meta = self.storage.get_kv(f"last_file_msg:{session_id}")
                if not raw_meta:
                    return json.dumps({"error": "当前会话没有暂存的表格文件，请先把 .xlsx 或 .csv 发给我。"}, ensure_ascii=False), True
                meta = json.loads(raw_meta)
                file_name = str(meta.get("file_name") or "table.xlsx")
                raw_bytes = self.feishu_channel.download_message_file(meta["message_id"], meta["file_key"])
                table = parse_table_bytes(file_name, raw_bytes)
                analysis = analyze_table_data(
                    table,
                    operation=str(args.get("operation") or "summary"),
                    group_by=str(args.get("group_by") or ""),
                    value_col=str(args.get("value_col") or ""),
                    agg=str(args.get("agg") or "sum"),
                    filter_col=str(args.get("filter_col") or ""),
                    filter_op=str(args.get("filter_op") or "contains"),
                    filter_val=str(args.get("filter_val") or ""),
                    top_n=int(args.get("top_n") or 10),
                )
                export_info: dict[str, Any] = {}
                if bool(args.get("export_xlsx", False)) and analysis.get("export_headers"):
                    exp_headers = list(analysis["export_headers"])
                    exp_rows = list(analysis.get("export_rows") or [])
                    xlsx_bytes = build_xlsx_bytes([{"name": "分析结果", "headers": exp_headers, "rows": exp_rows}])
                    out_name = sanitize_filename(f"{file_name.rsplit('.', 1)[0]}_分析结果", suffix=".xlsx")
                    saved_path = save_deliverable(self.config.deliverables_dir, out_name, xlsx_bytes)
                    sent_info = self._try_send_feishu_file(
                        saved_path.name,
                        xlsx_bytes,
                        chat_id=chat_id,
                        sender_id=sender_id,
                    )
                    export_info = {
                        "exported_file": saved_path.name,
                        "local_path": str(saved_path),
                        "sent_to_feishu": bool(sent_info.get("ok")),
                    }
                compact_result = {k: v for k, v in analysis.items() if k not in ("export_headers", "export_rows")}
                compact_result["source_file"] = file_name
                if export_info:
                    compact_result["export"] = export_info
                return json.dumps(compact_result, ensure_ascii=False), False

            if name == "search_local_workspace":
                if not allow_admin_write:
                    return json.dumps({"error": "仅授权主人白名单可以检索电脑本机文件。"}, ensure_ascii=False), True
                q = str(args.get("query") or "").strip()
                limit = int(args.get("limit") or 8)
                hits = search_workspace_files(q, self.config.allowed_local_roots, limit=limit)
                return json.dumps({"query": q, "count": len(hits), "files": hits}, ensure_ascii=False), False

            if name == "send_local_file_to_feishu":
                if not allow_admin_write:
                    return json.dumps({"error": "仅授权主人白名单可以从电脑本机发送文件。"}, ensure_ascii=False), True
                raw_path = str(args.get("file_path") or "").strip()
                safe_path = validate_safe_local_file(raw_path, self.config.allowed_local_roots)
                raw_bytes = safe_path.read_bytes()
                sent_info = self._try_send_feishu_file(
                    safe_path.name,
                    raw_bytes,
                    chat_id=chat_id,
                    sender_id=sender_id,
                )
                return json.dumps(
                    {
                        "ok": bool(sent_info.get("ok")),
                        "file_name": safe_path.name,
                        "local_path": str(safe_path),
                        "size_kb": round(len(raw_bytes) / 1024, 1),
                        "error": sent_info.get("error") or "",
                    },
                    ensure_ascii=False,
                ), not bool(sent_info.get("ok"))

            return json.dumps({"error": f"未知工具：{name}"}, ensure_ascii=False), True
        except (TriBodyUnavailableError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False), True
        except Exception as exc:
            logger.exception("执行工具 %s 异常", name)
            return json.dumps({"error": f"工具执行异常：{exc}"}, ensure_ascii=False), True

    def _resolve_feishu_target(self, *, chat_id: str = "", sender_id: str = "") -> tuple[str, str]:
        if chat_id:
            return "chat_id", chat_id
        if sender_id:
            return "open_id", sender_id
        last_oid = (self.storage.get_kv("last_feishu_open_id") or "").strip()
        if last_oid:
            return "open_id", last_oid
        return "", ""

    def _try_send_feishu_file(
        self,
        file_name: str,
        raw_bytes: bytes,
        *,
        chat_id: str = "",
        sender_id: str = "",
    ) -> dict[str, Any]:
        if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
            return {"ok": False, "error": "飞书通道未启用"}
        if not hasattr(self.feishu_channel, "send_file_to_chat"):
            return {"ok": False, "error": "当前通道不支持上传文件"}
        recv_type, recv_id = self._resolve_feishu_target(chat_id=chat_id, sender_id=sender_id)
        if not recv_id:
            return {"ok": False, "error": "未找到飞书接收会话"}
        return self.feishu_channel.send_file_to_chat(recv_id, raw_bytes, file_name, receive_id_type=recv_type)

    def _try_send_feishu_image(
        self,
        file_name: str,
        image_bytes: bytes,
        *,
        chat_id: str = "",
        sender_id: str = "",
    ) -> dict[str, Any]:
        if self.feishu_channel is None or not getattr(self.feishu_channel, "enabled", False):
            return {"ok": False, "error": "飞书通道未启用"}
        if not hasattr(self.feishu_channel, "send_image_to_chat"):
            return {"ok": False, "error": "当前通道不支持上传图片"}
        recv_type, recv_id = self._resolve_feishu_target(chat_id=chat_id, sender_id=sender_id)
        if not recv_id:
            return {"ok": False, "error": "未找到飞书接收会话"}
        return self.feishu_channel.send_image_to_chat(
            recv_id,
            image_bytes,
            file_name=file_name,
            receive_id_type=recv_type,
        )

    def judge_group_message(
        self,
        text: str,
        sender_name: str,
        recent_messages: list[dict[str, Any]],
        mode: str = "smart",
    ) -> dict[str, Any] | None:
        """超轻量快脑群聊插话判别器：判断是否值得自然接茬、点个表情或继续潜水。"""
        chain = [p for p in self.config.resolve_provider_chain("chat") if p in ("deepseek", "qwen")]
        if not chain:
            return None
        provider = chain[0]
        ctx_lines = [
            f"- {r.get('sender_name', '群友')}: {str(r.get('content', ''))[:100]}"
            for r in (recent_messages or [])[-6:]
        ]
        ctx_text = "\n".join(ctx_lines) or "（暂无历史）"
        tone_hint = (
            "当前是活跃陪聊模式：只要话题能接上、有趣、有提问或有人想聊天，就积极选 reply。"
            if mode == "active"
            else "当前是智能群友模式：只有有人提问/求助/讨论观点/吐槽有趣值得搭一句时选 reply；纯粹好消息或打招呼可给个表情选 react；无聊水话或别人的纯工作通知选 ignore。"
        )
        prompt = (
            f"你在飞书群里叫「小鸡」。{tone_hint}\n"
            f"最近群聊：\n{ctx_text}\n\n"
            f"最新一条发言（{sender_name or '群友'}）：{text[:200]}\n\n"
            "严格只输出一行 JSON，格式：{\"action\":\"reply|react|ignore\",\"emoji\":\"THUMBSUP|LAUGH|JIAYI|OK|MUSCLE\",\"reason\":\"极简理由\"}"
        )
        try:
            res = self.openai.chat_once(
                provider,
                [
                    {"role": "system", "content": "你是极速群聊插话判别器，只输出合法 JSON 对象，不输出任何额外文字。"},
                    {"role": "user", "content": prompt},
                ],
                tools=None,
                stream=False,
                reasoning=False,
                temperature=0.2,
            )
            return parse_judge_json(res.content)
        except Exception as exc:
            logger.debug("快脑群聊判别失败：%s", exc)
            return None

    def probe_models_and_search(self) -> list[tuple[str, bool, str]]:
        """轻量实测已配置的模型与专业联网搜索 API Key 连通性（供 /体检 一键排雷）。"""
        checks: list[tuple[str, bool, str]] = []

        def _fmt_err(exc: Exception) -> str:
            s = str(exc)
            low = s.lower()
            if "401" in low or "unauthorized" in low or "invalid" in low and "key" in low:
                return "401 未授权（请检查 .env 里的 API Key 是否填错、过期或含多余空格）"
            if "429" in low or "quota" in low or "rate" in low or "balance" in low:
                return "429 限流或余额不足"
            if "timeout" in low or "timed out" in low or "connect" in low:
                return f"网络超时/不可达：{s[:80]}"
            return s[:100]

        for prov, label, ready, model_name in (
            ("qwen", "通义千问（百炼）", self.config.qwen_ready, self.config.qwen_model),
            ("deepseek", "DeepSeek", self.config.deepseek_ready, self.config.deepseek_model),
        ):
            if not ready:
                checks.append((f"{label}对话通道", False, "未配置 API Key"))
                continue
            try:
                self.openai.chat_once(
                    prov,
                    [{"role": "user", "content": "1"}],
                    tools=None,
                    stream=False,
                    reasoning=False,
                    temperature=0.0,
                )
                checks.append((f"{label}对话通道（{model_name}）", True, "Key 有效且联通正常"))
            except Exception as exc:
                checks.append((f"{label}对话通道（{model_name}）", False, _fmt_err(exc)))

        if self.config.bocha_ready:
            try:
                items = search_via_bocha(
                    "北京天气",
                    self.config.bocha_api_key,
                    max_results=1,
                    base_url=self.config.bocha_api_base,
                    http_client=self._web_http_client,
                )
                checks.append(("博查 AI 联网 API（Bocha）", bool(items), "联通正常（可稳定返回真实 URL）" if items else "返回为空"))
            except Exception as exc:
                checks.append(("博查 AI 联网 API（Bocha）", False, _fmt_err(exc)))
        else:
            checks.append(("博查 AI 联网 API（Bocha）", False, "未配置 BOCHA_API_KEY（推荐在 open.bochaai.com 申请）"))

        if self.config.tavily_ready:
            try:
                ans, items = search_via_tavily(
                    "OpenAI",
                    self.config.tavily_api_key,
                    max_results=1,
                    base_url=self.config.tavily_api_base,
                    http_client=self._web_http_client,
                )
                ok = bool(items or ans)
                checks.append(("Tavily AI 联网 API", ok, "联通正常（可稳定返回真实 URL）" if ok else "返回为空"))
            except Exception as exc:
                checks.append(("Tavily AI 联网 API", False, _fmt_err(exc)))
        else:
            checks.append(("Tavily AI 联网 API", False, "未配置 TAVILY_API_KEY（可选备用）"))

        return checks

    def _download_media(self, meta: dict[str, Any], *, default_type: str = "file") -> bytes:
        res_type = str(meta.get("resource_type") or default_type)
        file_key = str(meta.get("file_key") or meta.get("image_key") or "")
        message_id = str(meta.get("message_id") or "")
        if hasattr(self.feishu_channel, "download_message_resource"):
            return self.feishu_channel.download_message_resource(message_id, file_key, resource_type=res_type)
        return self.feishu_channel.download_message_file(message_id, file_key)

    # --- OpenAI 兼容通道执行器（DeepSeek / 通义千问 DashScope） ---

    def _chat_via_openai_compat(
        self,
        provider: str,
        session_id: str,
        stored_user_text: str,
        system_instruction: str,
        *,
        sender_id: str,
        sender_name: str,
        chat_id: str,
        chat_type: str,
        allow_admin_write: bool,
        on_stream_update: StreamUpdateCallback | None,
        persist_history: bool,
        enable_tools: bool,
        selected_tools: list[dict[str, Any]] | None = None,
        use_reasoning: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        history = self.storage.get_history(session_id, limit=self.config.chat_max_history) if persist_history else []
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_instruction}]
        messages.extend(history)
        messages.append({"role": "user", "content": stored_user_text})

        active_fn_tools = selected_tools if selected_tools is not None else GEMINI_FUNCTION_TOOLS
        # 深度思考模式（如 deepseek-reasoner / qwen-max 推理）避免与大量工具定义冲突，优先纯推理输出；若未启用推理则按需挂载精简工具
        oai_tools = to_openai_tools(active_fn_tools) if (enable_tools and not use_reasoning) else None
        use_stream = bool(on_stream_update is not None)
        final_reply = ""
        p_tok_total = 0
        c_tok_total = 0
        tool_cnt = 0
        tool_err = 0
        used_model = (
            (self.config.deepseek_reasoning_model if use_reasoning else self.config.deepseek_model)
            if provider == "deepseek"
            else (self.config.qwen_reasoning_model if use_reasoning else self.config.qwen_model)
        )

        for _ in range(6):
            try:
                res = self.openai.chat_once(
                    provider,
                    messages,
                    tools=oai_tools,
                    stream=use_stream,
                    reasoning=use_reasoning,
                    temperature=0.35 if oai_tools else 0.65,
                    on_stream_update=on_stream_update,
                )
            except Exception as exc:
                # 若深度推理模型因模型不支持/单模型 503 繁忙失败，同通道降级至快脑；
                # 若是 401/429 账号级鉴权或限流，直接抛出让外层熔断切换到备用通道
                err_low = str(exc).lower()
                is_account_or_rate_err = any(k in err_low for k in ("401", "429", "rate limit", "quota", "unauthenticated"))
                if use_reasoning and not is_account_or_rate_err:
                    logger.warning("%s 深度思考模型调用失败，自动降级至快脑模型：%s", provider, exc)
                    use_reasoning = False
                    oai_tools = to_openai_tools(active_fn_tools) if enable_tools else None
                    res = self.openai.chat_once(
                        provider,
                        messages,
                        tools=oai_tools,
                        stream=use_stream,
                        reasoning=False,
                        temperature=0.5,
                        on_stream_update=on_stream_update,
                    )
                else:
                    raise
            used_model = res.model or used_model
            p_tok_total += res.prompt_tokens
            c_tok_total += res.completion_tokens

            if not res.tool_calls:
                final_reply = res.content.strip()
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": res.content or "",
                    "tool_calls": res.tool_calls,
                }
            )
            for tc in res.tool_calls:
                func = tc.get("function") or {}
                tool_name = str(func.get("name") or "")
                raw_args = func.get("arguments") or "{}"
                tool_cnt += 1
                logger.info("%s 调用工具：%s(%s)", provider, tool_name, raw_args)
                if on_stream_update is not None:
                    on_stream_update("", TOOL_STATUS_HINTS.get(tool_name, f"正在调用工具 {tool_name}…"))
                tool_out, had_err = self._execute_tool_with_status(
                    tool_name,
                    raw_args,
                    session_id=session_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    allow_admin_write=allow_admin_write,
                )
                if had_err:
                    tool_err += 1
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or ""),
                        "content": tool_out,
                    }
                )

        return final_reply, {
            "provider": provider,
            "model": used_model,
            "prompt_tokens": p_tok_total,
            "completion_tokens": c_tok_total,
            "tool_calls": tool_cnt,
            "tool_errors": tool_err,
        }

    # --- Gemini Interactions 通道执行器 ---

    def _run_gemini_interaction_once(
        self,
        *,
        input_payload: Any,
        system_instruction: str,
        previous_interaction_id: str | None,
        tools: list[dict[str, Any]],
        generation_config: dict[str, Any] | None,
        stream: bool,
        store: bool,
        on_stream_update: StreamUpdateCallback | None,
    ) -> tuple[Any, str]:
        kwargs: dict[str, Any] = {
            "model": self.config.gemini_model,
            "input": input_payload,
            "system_instruction": system_instruction,
            "store": store,
        }
        if previous_interaction_id:
            kwargs["previous_interaction_id"] = previous_interaction_id
        if tools:
            kwargs["tools"] = tools
        if generation_config:
            kwargs["generation_config"] = generation_config
        if stream:
            kwargs["stream"] = True

        resp = self.gemini.create_interaction(**kwargs)
        if not stream:
            return resp, _extract_output_text(resp)

        chunks: list[str] = []
        completed_interaction: Any = None
        for event in resp:
            ev_type = str(_get_field(event, "event_type", "") or "")
            if ev_type == "step.delta":
                delta = _get_field(event, "delta", None)
                if _get_field(delta, "type", "") == "text":
                    piece = _get_field(delta, "text", "")
                    if piece:
                        chunks.append(str(piece))
                        if on_stream_update is not None:
                            on_stream_update("".join(chunks), None)
            elif ev_type == "interaction.completed":
                completed_interaction = _get_field(event, "interaction", None)

        streamed_text = "".join(chunks).strip()
        if completed_interaction is not None:
            final_text = _extract_output_text(completed_interaction) or streamed_text
            return completed_interaction, final_text
        return resp, streamed_text

    def _chat_via_gemini(
        self,
        session_id: str,
        stored_user_text: str,
        system_instruction: str,
        *,
        sender_id: str,
        sender_name: str,
        chat_id: str,
        chat_type: str,
        allow_admin_write: bool,
        on_stream_update: StreamUpdateCallback | None,
        persist_history: bool,
        extra_media_inputs: list[dict[str, Any]] | None,
        enable_tools: bool,
        selected_tools: list[dict[str, Any]] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        generation_config = self._build_gemini_generation_config()
        kv_key = f"gemini_last_interaction_id:{session_id}"
        prev_id = (self.storage.get_kv(kv_key) or "").strip() if persist_history else ""
        if not prev_id:
            prev_id = None

        if extra_media_inputs:
            current_input: Any = [*extra_media_inputs, {"type": "text", "text": stored_user_text}]
        else:
            current_input = stored_user_text

        include_functions = bool(enable_tools)
        include_google_search = bool(enable_tools and self.config.gemini_google_search)
        use_stream = bool(self.config.gemini_streaming and on_stream_update is not None)
        store_turn = bool(persist_history or include_functions)
        final_reply = ""
        latest_interaction_id: str | None = prev_id
        p_tok_total = 0
        c_tok_total = 0
        tool_cnt = 0
        tool_err = 0

        for _ in range(6):
            tools = self._build_gemini_tools(
                include_functions=include_functions,
                include_google_search=include_google_search,
                function_tools=selected_tools,
            )
            try:
                interaction, text_out = self._run_gemini_interaction_once(
                    input_payload=current_input,
                    system_instruction=system_instruction,
                    previous_interaction_id=prev_id,
                    tools=tools,
                    generation_config=generation_config,
                    stream=use_stream,
                    store=store_turn,
                    on_stream_update=on_stream_update,
                )
            except Exception as exc:
                err_low = str(exc).lower()
                if prev_id and any(k in err_low for k in ("previous_interaction", "not found", "expired", "404")):
                    self.storage.set_kv(kv_key, "")
                    prev_id = None
                    continue
                if include_google_search and ("400" in err_low or "google_search" in err_low or "tool" in err_low):
                    include_google_search = False
                    continue
                if generation_config and ("thinking" in err_low or "400" in err_low):
                    generation_config = None
                    continue
                if use_stream and "stream" in err_low:
                    use_stream = False
                    continue
                raise

            pt, ct = _extract_gemini_usage(interaction)
            p_tok_total += pt
            c_tok_total += ct
            inter_id = _get_field(interaction, "id", None)
            if inter_id:
                latest_interaction_id = str(inter_id)

            fn_calls = _extract_function_calls(interaction)
            if not fn_calls:
                final_reply = text_out.strip()
                break

            function_results: list[dict[str, Any]] = []
            for fc in fn_calls:
                tool_name = fc["name"]
                tool_args = fc["arguments"]
                tool_cnt += 1
                logger.info("Gemini 调用工具：%s(%s)", tool_name, tool_args)
                if on_stream_update is not None:
                    on_stream_update("", TOOL_STATUS_HINTS.get(tool_name, f"正在调用工具 {tool_name}…"))
                tool_result, had_err = self._execute_tool_with_status(
                    tool_name,
                    tool_args,
                    session_id=session_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    allow_admin_write=allow_admin_write,
                )
                if had_err:
                    tool_err += 1
                function_results.append(
                    {
                        "type": "function_result",
                        "name": tool_name,
                        "call_id": fc["id"],
                        "result": [{"type": "text", "text": tool_result}],
                    }
                )

            if not latest_interaction_id:
                final_reply = text_out.strip() or "工具已执行，但模型未返回会话 ID。"
                break
            prev_id = latest_interaction_id
            current_input = function_results

        if persist_history and latest_interaction_id:
            self.storage.set_kv(kv_key, latest_interaction_id)

        return final_reply, {
            "provider": "gemini",
            "model": self.config.gemini_model,
            "prompt_tokens": p_tok_total,
            "completion_tokens": c_tok_total,
            "tool_calls": tool_cnt,
            "tool_errors": tool_err,
        }

    def _maybe_schedule_memory_extract(self, session_id: str, user_text: str, provider: str) -> None:
        """每 4 轮私聊或检测到明显个人事实陈述时，在后台守护线程静默提炼长期记忆，零阻塞。"""
        if not self.config.auto_memory_extract:
            return
        if provider not in ("deepseek", "qwen"):
            return
        # 跳过测试 MockTransport 注入客户端，避免破坏单测请求断言与 Token 统计
        if self.openai._injected_http is not None:
            return

        with self._mem_lock:
            cnt = self._turn_counters.get(session_id, 0) + 1
            self._turn_counters[session_id] = cnt
        has_signal = any(sig in user_text for sig in _MEMORY_SIGNAL_HINTS)
        if not has_signal and cnt % 4 != 0:
            return

        recent = self.storage.get_history(session_id, limit=6)
        if len(recent) < 2:
            return

        def _worker() -> None:
            try:
                transcript = "\n".join(
                    f"{'用户' if m['role'] == 'user' else '小鸡'}：{str(m['content'])[:240]}"
                    for m in recent
                )
                prompt = (
                    "从下面这段近期对话中，提炼 0~2 条值得跨对话长期记住的用户稳定事实（如职业/项目、长期沟通偏好、常联系同事或目标）。\n"
                    "注意：只提取明确说出的长期稳定事实，绝不记录临时闲聊、一次性问题或推测。\n"
                    "严格输出 JSON 数组，例如：[{\"category\":\"工作\",\"content\":\"目前负责京东3C类目商品运营\"}]；没有可提取项则返回 []。\n\n"
                    f"{transcript}"
                )
                res = self.openai.chat_once(
                    provider,
                    [
                        {"role": "system", "content": "你是精准的长期记忆提炼器，只输出合法 JSON 数组，不要多余解释。"},
                        {"role": "user", "content": prompt},
                    ],
                    tools=None,
                    stream=False,
                    reasoning=False,
                    temperature=0.1,
                )
                raw = res.content.strip()
                if "```" in raw:
                    raw = raw.split("```", 2)[1].lstrip("json").strip()
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    for item in parsed[:2]:
                        if not isinstance(item, dict):
                            continue
                        content = str(item.get("content") or "").strip()
                        cat = str(item.get("category") or "偏好").strip() or "偏好"
                        if 4 <= len(content) <= 120:
                            saved = self.storage.add_user_memory_if_new(content, category=cat)
                            if saved:
                                logger.info("后台自动沉淀长期记忆：[%s] %s", cat, content)
            except Exception as exc:
                logger.debug("后台长期记忆提炼跳过：%s", exc)

        threading.Thread(target=_worker, name="chirp-mem-extract", daemon=True).start()

    def record_context_turn(self, session_id: str, user_summary: str, assistant_summary: str) -> None:
        """将快捷指令（读文件/知识库/技能/读网页等）精简摘要记入会话历史，防止下一句追问断片。"""
        if not session_id:
            return
        u_clean = user_summary.strip()[:300]
        a_clean = assistant_summary.strip()[:600]
        if u_clean:
            self.storage.append_message(session_id, "user", u_clean, max_history=self.config.chat_max_history)
        if a_clean:
            self.storage.append_message(session_id, "assistant", a_clean, max_history=self.config.chat_max_history)

    # --- 统一多模型路由对话入口（快慢双脑 + 动态工具裁剪 + 自动熔断降级 + Telemetry 埋点） ---

    def chat(
        self,
        session_id: str,
        user_text: str,
        *,
        sender_id: str = "",
        sender_name: str = "",
        chat_id: str = "",
        chat_type: str = "p2p",
        is_group: bool = False,
        allow_admin_write: bool = True,
        on_stream_update: StreamUpdateCallback | None = None,
        persist_history: bool = True,
        extra_media_inputs: list[dict[str, Any]] | None = None,
        enable_tools: bool = True,
        task_type: str = "chat",
        force_provider: str | None = None,
        force_reasoning: bool | None = None,
        proactive_group: bool = False,
    ) -> str:
        chain = [force_provider] if force_provider else self.resolve_effective_chat_chain()
        if extra_media_inputs and "gemini" in chain:
            chain = ["gemini"] + [p for p in chain if p != "gemini"]

        if not chain:
            return (
                "尚未配置任何大模型 API Key（支持 `.env` 配置 `DEEPSEEK_API_KEY`、`QWEN_API_KEY` 或 `GEMINI_API_KEY`）。\n"
                "提示：无需配置大模型也可直接使用快捷指令：`/状态`、`/待办`、`/收藏`、`/技能列表`、`/统计`、`/帮助`。"
            )

        stored_user_text = f"[发言人：{sender_name}] {user_text}" if (is_group and sender_name) else user_text
        has_staged = self._has_staged_attachments(session_id)
        system_instruction = self._build_system_prompt(
            user_text,
            session_id=session_id,
            chat_id=chat_id,
            chat_type=chat_type,
            task_type=task_type,
            proactive_group=proactive_group,
        )
        selected_tools = (
            select_tools_for_turn(user_text, has_staged_media=has_staged, chat_type=chat_type)
            if enable_tools
            else []
        )
        use_reasoning = (
            bool(force_reasoning)
            if force_reasoning is not None
            else should_use_reasoning_model(
                user_text,
                task_type=task_type,
                has_staged_media=has_staged,
                enable_smart_routing=self.config.enable_smart_routing,
            )
        )

        t0 = time.perf_counter()
        last_error: tuple[str, str, Exception] | None = None
        fallback_used = False

        for idx, provider in enumerate(chain):
            if idx > 0:
                fallback_used = True
                logger.warning("主通道不可用，已自动熔断降级至备用通道：%s", provider)
            try:
                if provider == "gemini":
                    reply, meta = self._chat_via_gemini(
                        session_id,
                        stored_user_text,
                        system_instruction,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        allow_admin_write=allow_admin_write,
                        on_stream_update=on_stream_update,
                        persist_history=persist_history,
                        extra_media_inputs=extra_media_inputs,
                        enable_tools=enable_tools,
                        selected_tools=selected_tools,
                    )
                else:
                    reply, meta = self._chat_via_openai_compat(
                        provider,
                        session_id,
                        stored_user_text,
                        system_instruction,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        allow_admin_write=allow_admin_write,
                        on_stream_update=on_stream_update,
                        persist_history=persist_history,
                        enable_tools=enable_tools,
                        selected_tools=selected_tools,
                        use_reasoning=use_reasoning,
                    )

                final_reply = reply.strip() or "已完成操作，但模型未生成回复，请再试一次。"
                latency_ms = int((time.perf_counter() - t0) * 1000)
                self.storage.record_telemetry(
                    provider=meta["provider"],
                    model=meta["model"],
                    task_type=task_type,
                    latency_ms=latency_ms,
                    prompt_tokens=meta["prompt_tokens"],
                    completion_tokens=meta["completion_tokens"],
                    tool_calls=meta["tool_calls"],
                    tool_errors=meta["tool_errors"],
                    fallback_used=fallback_used,
                    ok=True,
                )
                if persist_history:
                    self.storage.append_message(
                        session_id, "user", stored_user_text, max_history=self.config.chat_max_history
                    )
                    self.storage.append_message(
                        session_id, "assistant", final_reply, max_history=self.config.chat_max_history
                    )
                    if task_type == "chat" and not is_group:
                        self._maybe_schedule_memory_extract(session_id, user_text, meta["provider"])
                return final_reply
            except Exception as exc:
                model_name = (
                    self.config.gemini_model
                    if provider == "gemini"
                    else (self.config.deepseek_model if provider == "deepseek" else self.config.qwen_model)
                )
                logger.warning("通道 %s（%s）调用异常：%s", provider, model_name, exc)
                last_error = (provider, model_name, exc)
                if extra_media_inputs and provider == "gemini":
                    break

        latency_ms = int((time.perf_counter() - t0) * 1000)
        if last_error is not None:
            prov, mod, exc = last_error
            self.storage.record_telemetry(
                provider=prov,
                model=mod,
                task_type=task_type,
                latency_ms=latency_ms,
                fallback_used=fallback_used,
                ok=False,
                error_msg=str(exc),
            )
            return _format_provider_error(exc, prov, mod)
        return "模型调用失败，请检查 `.env` 配置。"

    # --- 多模态：识图（通义千问 VL 国内直连 + Gemini 互为热备） / PDF / 语音 ---

    def analyze_image_bytes(
        self,
        session_id: str,
        raw_bytes: bytes,
        *,
        question: str = "",
        file_name: str = "",
        persist_history: bool = True,
        on_stream_update: StreamUpdateCallback | None = None,
    ) -> str:
        chain = self.config.resolve_provider_chain("vision")
        if not chain:
            return "尚未配置识图通道：国内免翻墙推荐在 `.env` 填入 `QWEN_API_KEY`（千问 VL），或配置 `GEMINI_API_KEY` 后发 `/重载配置`。"
        if not raw_bytes:
            return "图片内容为空，无法识别。"

        mime_type = detect_image_mime(raw_bytes, file_name=file_name)
        prompt = question.strip() or (
            "仔细查看这张图片，按以下格式精炼输出（去客套）：\n"
            "1. **核心内容**：画面主体或关键信息；\n"
            "2. **文字/报错/数据提取**：准确提取图中代码、表格或报错信息；\n"
            "3. **行动建议**（如适用）。"
        )
        system_prompt = self._build_system_prompt(prompt, session_id=session_id)

        t0 = time.perf_counter()
        last_error: tuple[str, str, Exception] | None = None
        fallback_used = False

        for idx, provider in enumerate(chain):
            if idx > 0:
                fallback_used = True
                logger.warning("识图主通道失败，自动降级至：%s", provider)
            try:
                if provider == "qwen":
                    res = self.openai.analyze_image("qwen", raw_bytes, mime_type, prompt, system_prompt)
                    text_out = res.content.strip() or "未识别到明确图像内容。"
                    latency_ms = int((time.perf_counter() - t0) * 1000)
                    self.storage.record_telemetry(
                        provider="qwen",
                        model=res.model or self.config.qwen_vl_model,
                        task_type="vision",
                        latency_ms=latency_ms,
                        prompt_tokens=res.prompt_tokens,
                        completion_tokens=res.completion_tokens,
                        fallback_used=fallback_used,
                        ok=True,
                    )
                    if persist_history:
                        self.storage.append_message(session_id, "user", f"[图片识图] {question or '识别图片'}", max_history=self.config.chat_max_history)
                        self.storage.append_message(session_id, "assistant", text_out, max_history=self.config.chat_max_history)
                    return text_out

                # Gemini 多模态识图（保留服务端 previous_interaction_id 连续追问能力）
                media_part, uploaded = self.gemini.build_media_input("image", raw_bytes, mime_type)
                try:
                    return self.chat(
                        session_id,
                        prompt,
                        persist_history=persist_history,
                        on_stream_update=on_stream_update,
                        extra_media_inputs=[media_part],
                        enable_tools=False,
                        task_type="vision",
                        force_provider="gemini",
                    )
                finally:
                    self.gemini.cleanup_uploaded_file(uploaded)
            except Exception as exc:
                mod = self.config.qwen_vl_model if provider == "qwen" else self.config.gemini_model
                logger.warning("识图通道 %s 失败：%s", provider, exc)
                last_error = (provider, mod, exc)

        if last_error is not None:
            prov, mod, exc = last_error
            self.storage.record_telemetry(
                provider=prov,
                model=mod,
                task_type="vision",
                latency_ms=int((time.perf_counter() - t0) * 1000),
                fallback_used=fallback_used,
                ok=False,
                error_msg=str(exc),
            )
            return _format_provider_error(exc, prov, mod)
        return "图片识别失败。"

    def analyze_pdf_bytes(
        self,
        session_id: str,
        raw_bytes: bytes,
        *,
        file_name: str = "document.pdf",
        question: str = "",
        persist_history: bool = True,
        on_stream_update: StreamUpdateCallback | None = None,
    ) -> str:
        if not raw_bytes:
            return "PDF 文件为空，无法解析。"

        if self.config.gemini_ready:
            media_part, uploaded = self.gemini.build_media_input("document", raw_bytes, "application/pdf")
            prompt = question.strip() or (
                f"通读这份 PDF 文件「{file_name}」（包含图表、表格或扫描页面），"
                "按 **核心结论（3~5条） / 关键数据与图表 / 建议行动项** 输出精炼中文总结。"
            )
            try:
                return self.chat(
                    session_id,
                    prompt,
                    persist_history=persist_history,
                    on_stream_update=on_stream_update,
                    extra_media_inputs=[media_part],
                    enable_tools=False,
                    task_type="pdf",
                    force_provider="gemini",
                )
            finally:
                self.gemini.cleanup_uploaded_file(uploaded)

        text = extract_document_text(file_name, raw_bytes)
        if not self.config.any_llm_ready:
            return text[:2800]
        prompt = (
            f"根据文档「{file_name}」回答：{question}\n\n{text}"
            if question.strip()
            else f"速读文档「{file_name}」，按 **核心结论 / 关键数据 / 建议行动项** 精炼总结：\n\n{text}"
        )
        return self.chat(session_id, prompt, persist_history=False, enable_tools=False, task_type="pdf")

    def transcribe_audio_bytes(
        self,
        session_id: str,
        raw_bytes: bytes,
        *,
        file_name: str = "",
        instruction: str = "",
        summarize_long: bool = True,
    ) -> dict[str, str]:
        t0 = time.perf_counter()
        transcript = self.gemini.transcribe_audio(raw_bytes, file_name=file_name)
        self.storage.record_telemetry(
            provider="gemini",
            model=self.config.gemini_transcribe_model,
            task_type="voice",
            latency_ms=int((time.perf_counter() - t0) * 1000),
            ok=True,
        )
        if not transcript:
            return {"transcript": "", "summary": ""}

        summary = ""
        clean_inst = instruction.strip()
        if clean_inst:
            prompt = f"以下是语音转写内容，请严格按要求处理（要求：{clean_inst}）：\n\n{transcript}"
            summary = self.chat(session_id, prompt, persist_history=True, enable_tools=False, task_type="voice_summary")
        elif summarize_long and len(transcript) >= 120:
            prompt = f"将下面这段语音转写去口癖后提炼为 3~5 条极简核心要点与行动项：\n\n{transcript}"
            summary = self.chat(session_id, prompt, persist_history=False, enable_tools=False, task_type="voice_summary")
        return {"transcript": transcript, "summary": summary}

    # --- 知识库问答 / AI 运营早报 / 一键周报 / 可观测性看板 ---

    def answer_from_knowledge_base(self, session_id: str, query: str) -> str:
        hits = self.rag.search(query, top_k=5)
        if not hits:
            return (
                f"本地知识库中未检索到与「{query}」相关的内容。\n"
                "提示：通过 `/收藏` 或 `/读文件` 保存笔记/文档后会自动建立 RAG 索引。"
            )
        if not self.config.any_llm_ready:
            lines = [f"**知识库检索结果（共命中 {len(hits)} 条）**", ""]
            for h in hits:
                lines.append(f"- {h['citation']}（相关度 {h['score']}）\n  {h['content'][:220]}")
            return "\n".join(lines)

        ctx_lines = ["请严格基于以下个人知识库检索到的片段回答用户问题，并在关键句末尾标注来源引用（如 `[收藏 #1]`）；若片段不足以回答请直接说明："]
        for h in hits:
            ctx_lines.append(f"\n{h['citation']}\n{h['content']}")
        ctx_lines.append(f"\n用户问题：{query}")
        return self.chat(session_id, "\n".join(ctx_lines), persist_history=False, enable_tools=False, task_type="rag")

    def generate_ops_morning_brief(self, session_id: str = "system:brief") -> str:
        feeds = self.storage.list_rss_feeds()
        if not feeds:
            return "暂未订阅任何 RSS 源。发 `/订阅 <名称> <RSS链接>` 添加后，即可生成 AI 运营情报早报。"

        items, errors = collect_deduped_rss_items(
            feeds,
            per_feed=4,
            http_client=self._web_http_client,
            resolve_dns=(self._web_http_client is None),
        )
        if not items:
            return build_rss_digest(
                feeds,
                per_feed=3,
                http_client=self._web_http_client,
                resolve_dns=(self._web_http_client is None),
            )
        if not self.config.any_llm_ready:
            return build_rss_digest(
                feeds,
                per_feed=3,
                http_client=self._web_http_client,
                resolve_dns=(self._web_http_client is None),
            )

        prompt = build_ops_brief_prompt(items)
        digest = self.chat(session_id, prompt, persist_history=False, enable_tools=False, task_type="ops_digest")
        if errors:
            digest += "\n\n> 部分源拉取失败：" + "；".join(errors[:3])
        return digest

    def generate_weekly_report(self, session_id: str = "system:weekly", *, days: int = 7) -> str:
        tb_state: dict[str, Any] | None = None
        try:
            tb_state = self.tribody_client.get_state()
        except Exception:
            tb_state = None
        prompt, total_items = build_weekly_report_prompt(self.storage, days=days, tribody_state=tb_state)
        if total_items == 0:
            return (
                f"近 {days} 天本地暂无待办、收藏或群聊活动记录，无法自动汇总周报。\n"
                "平时随手发 `/记一下`、`/收藏` 或在群里对话后，即可一键生成结构化周报。"
            )
        if not self.config.any_llm_ready:
            return prompt[:3200]
        return self.chat(session_id, prompt, persist_history=False, enable_tools=False, task_type="weekly_report")

    def format_observability_dashboard(self, *, days: int = 7) -> str:
        summary = self.storage.get_telemetry_summary(days=days)
        k_stats = self.storage.get_knowledge_stats()
        skills = self.skills.list_skills()
        enabled_cnt = sum(1 for s in skills if s.enabled)
        mem_cnt = len(self.storage.list_user_memories(limit=100))
        return format_telemetry_report(
            summary,
            knowledge_stats=k_stats,
            skills_enabled=enabled_cnt,
            skills_total=len(skills),
            memories_count=mem_cnt,
        )
