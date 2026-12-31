"""Chirp v2.2.0 全链路单测：群聊免 @ 智能参与、私聊去引用灰条、多维表格/Word/图表双轨交付、精准表格统计与安全本机取件。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from chirp.channels.base import IncomingMessage
from chirp.channels.feishu import FeishuChannel
from chirp.config import PROJECT_ROOT, BotConfig
from chirp.deliverables import (
    analyze_table_data,
    build_docx_bytes,
    build_xlsx_bytes,
    parse_table_bytes,
    render_chart_png,
    search_workspace_files,
    validate_safe_local_file,
)
from chirp.doc_reader import extract_document_text
from chirp.group_decider import GroupChatDecider, detect_natural_mode_switch
from chirp.llm_brain import LLMBrain, select_tools_for_turn, should_use_reasoning_model
from chirp.memory_reader import MemoryVaultReader
from chirp.router import MessageRouter
from chirp.storage import BotStorage
from chirp.tribody_client import TriBodyClient
from chirp.web_tools import filter_search_results, parse_baidu_html, web_search


class FakeFeishuDeliverableChannel:
    enabled = True

    def __init__(self, *, bitable_allowed: bool = False, docx_allowed: bool = False, upload_payload: bytes = b"") -> None:
        self.bitable_allowed = bitable_allowed
        self.docx_allowed = docx_allowed
        self.upload_payload = upload_payload
        self.sent_files: list[tuple[str, str, int]] = []
        self.sent_images: list[tuple[str, str, int]] = []
        self.reactions: list[tuple[str, str]] = []

    def create_bitable_app(self, name: str, headers: list[str], rows: list[list[Any]], *, table_name: str = "数据表") -> dict[str, Any]:
        if not self.bitable_allowed:
            return {"ok": False, "permission_denied": True, "code": 99991672, "error": "缺少 bitable:app 权限"}
        return {"ok": True, "app_token": "bascn_demo", "url": "https://feishu.cn/base/bascn_demo", "inserted_rows": len(rows)}

    def create_docx_document(self, title: str, markdown_body: str) -> dict[str, Any]:
        if not self.docx_allowed:
            return {"ok": False, "permission_denied": True, "code": 99991672, "error": "缺少 docx:document 权限"}
        return {"ok": True, "document_id": "doxcn_demo", "url": "https://feishu.cn/docx/doxcn_demo"}

    def send_file_to_chat(self, receive_id: str, raw_bytes: bytes, file_name: str, *, receive_id_type: str = "chat_id") -> dict[str, Any]:
        self.sent_files.append((receive_id, file_name, len(raw_bytes)))
        return {"ok": True, "file_key": "fk_sent_1", "file_name": file_name}

    def send_image_to_chat(self, receive_id: str, image_bytes: bytes, *, file_name: str = "chart.png", receive_id_type: str = "chat_id") -> dict[str, Any]:
        self.sent_images.append((receive_id, file_name, len(image_bytes)))
        return {"ok": True, "image_key": "img_sent_1"}

    def download_message_file(self, message_id: str, file_key: str) -> bytes:
        return self.upload_payload

    def probe_capabilities(self) -> dict[str, Any]:
        return {"checks": [("身份凭证", True, "正常"), ("上传并回传文件", True, "已开通")]}


class TestV22AgentUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.storage = BotStorage(Path(self.tmp.name) / "chirp.db")
        self.addCleanup(self.storage.close)
        self.config = BotConfig(
            primary_provider="deepseek",
            deepseek_api_key="sk-ds-test",
            deepseek_api_base="https://api.deepseek.local/v1",
            deepseek_model="deepseek-chat",
            deepseek_reasoning_model="deepseek-reasoner",
            feishu_plain_text_chat=True,
            group_chat_mode="smart",
            group_chat_cooldown_seconds=90,
            group_chat_active_cooldown_seconds=15,
            workspace_file_roots=[self.workspace],
            skills_dir=PROJECT_ROOT / "skills",
            data_dir=Path(self.tmp.name),
            memory_vault_dir=Path(self.tmp.name),
        )

    def test_xlsx_docx_and_chart_png_roundtrip_generation(self) -> None:
        # 1. 标准 OpenXML .xlsx 生成与反向解析
        xlsx = build_xlsx_bytes(
            [
                {
                    "name": "竞品对比",
                    "headers": ["品牌", "价格", "卖点"],
                    "rows": [
                        ["图拉斯", 299, "支点磁吸"],
                        ["安克", 269, "Qi2快充"],
                        ["倍思", 159, "性价比"],
                    ],
                }
            ]
        )
        extracted_xlsx = extract_document_text("竞品对比.xlsx", xlsx)
        self.assertIn("图拉斯", extracted_xlsx)
        self.assertIn("299", extracted_xlsx)

        parsed = parse_table_bytes("竞品对比.xlsx", xlsx)
        self.assertEqual(parsed["headers"], ["品牌", "价格", "卖点"])
        self.assertEqual(len(parsed["rows"]), 3)

        # 2. 标准 Word .docx 生成与反向解析
        docx = build_docx_bytes("Q1 运营复盘", "# 核心结论\n- 转化率提升 **18%**\n\n## 下一步动作\n继续优化主图。")
        extracted_docx = extract_document_text("Q1复盘.docx", docx)
        self.assertIn("Q1 运营复盘", extracted_docx)
        self.assertIn("转化率提升 18%", extracted_docx)

        # 3. 高清中文图表 PNG 渲染（hbar / bar / line）
        for ctype in ("hbar", "bar", "line"):
            png = render_chart_png(
                "渠道成交额对比",
                ["拼多多", "抖音", "京东", "天猫"],
                [128000, 96500, 84200, 71000],
                chart_type=ctype,
                unit="元",
            )
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(png), 3000)

    def test_table_exact_analysis_summary_groupby_filter_and_top(self) -> None:
        csv_bytes = (
            "渠道,类目,成交额,订单数\n"
            "拼多多,充电宝,12000,100\n"
            "拼多多,手机壳,8000,200\n"
            "抖音,充电宝,15000,120\n"
            "京东,数据线,3000,60\n"
        ).encode("utf-8")
        table = parse_table_bytes("sales.csv", csv_bytes)

        summary = analyze_table_data(table, operation="summary")
        self.assertEqual(summary["total_rows"], 4)
        gmv_stat = next(s for s in summary["numeric_stats"] if s["column"] == "成交额")
        self.assertEqual(gmv_stat["sum"], 38000.0)
        self.assertEqual(gmv_stat["max"], 15000.0)

        grouped = analyze_table_data(table, operation="group_by", group_by="渠道", value_col="成交额", agg="sum")
        self.assertEqual(grouped["rows"][0][0], "拼多多")
        self.assertEqual(grouped["rows"][0][2], 20000.0)

        filtered = analyze_table_data(table, operation="filter", filter_col="成交额", filter_op=">=", filter_val="10000")
        self.assertEqual(filtered["matched_rows"], 2)

        top = analyze_table_data(table, operation="top", value_col="成交额", top_n=2)
        self.assertEqual(top["rows"][0][0], "抖音")

    def test_safe_local_workspace_search_and_security_guard(self) -> None:
        (self.workspace / "吴昊铭个人简历.pdf").write_bytes(b"%PDF-1.4 demo")
        (self.workspace / ".env").write_text("SECRET_KEY=123456", encoding="utf-8")
        (self.workspace / "api_secret.txt").write_text("topsecret", encoding="utf-8")
        (self.workspace / "notes.md").write_text("项目纪要", encoding="utf-8")

        hits = search_workspace_files("简历", [self.workspace])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["name"], "吴昊铭个人简历.pdf")

        # 敏感文件绝不能被搜到或校验放行
        env_hits = search_workspace_files("env", [self.workspace])
        self.assertEqual(env_hits, [])
        with self.assertRaises(ValueError):
            validate_safe_local_file(self.workspace / ".env", [self.workspace])
        with self.assertRaises(ValueError):
            validate_safe_local_file(self.workspace / "api_secret.txt", [self.workspace])

        # 白名单目录之外的文件必须拦截
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        with self.assertRaises(ValueError):
            validate_safe_local_file(outside, [self.workspace])

    def test_group_decider_no_mention_cooldown_react_and_natural_switch(self) -> None:
        decider = GroupChatDecider(default_mode="smart", smart_cooldown_seconds=90, active_cooldown_seconds=15)

        # 1. 纯水词与 @ 其他真人不抢话
        self.assertEqual(decider.decide(chat_id="oc_1", text="收到", now=100.0).action, "ignore")
        self.assertEqual(decider.decide(chat_id="oc_1", text="+1", now=101.0).action, "ignore")
        self.assertEqual(
            decider.decide(chat_id="oc_1", text="@张三 帮我看下表", mentioned_others_only=True, now=102.0).action,
            "ignore",
        )

        # 2. 叫名字或引用回复小鸡，无需 @ 必回
        d_name = decider.decide(chat_id="oc_1", text="小鸡中午吃啥好", now=105.0)
        self.assertEqual(d_name.action, "reply")
        self.assertFalse(d_name.proactive)

        d_reply = decider.decide(chat_id="oc_1", text="这个可以", is_reply_to_bot=True, now=106.0)
        self.assertEqual(d_reply.action, "reply")

        # 3. 普通群友求助提问触发免 @ 主动插话，随后进入冷却避免刷屏
        d_pro = decider.decide(chat_id="oc_2", text="大家周末团建去哪比较好？", now=200.0)
        self.assertEqual(d_pro.action, "reply")
        self.assertTrue(d_pro.proactive)
        decider.record_bot_reply("oc_2", proactive=True, now=200.0)
        decider.record_bot_reply("oc_2", proactive=True, now=210.0)
        # 连续 2 次主动插话后，不再放宽追问窗口，进入强制冷却
        d_cool = decider.decide(chat_id="oc_2", text="还有别的推荐吗？", now=250.0)
        self.assertEqual(d_cool.action, "ignore")

        # 4. 仅艾特模式忽略普通群消息；口语切档识别
        self.assertEqual(
            decider.decide(chat_id="oc_3", text="大家怎么看这个方案？", mode="mention_only", now=300.0).action,
            "ignore",
        )
        self.assertEqual(detect_natural_mode_switch("小鸡先闭嘴"), "mention_only")
        self.assertEqual(detect_natural_mode_switch("小鸡活跃点"), "active")

        # 5. 快脑判别器返回 react 时正确透传飞书表情
        judge_decider = GroupChatDecider(
            default_mode="smart",
            llm_judge=lambda *a: {"action": "react", "emoji": "LAUGH", "reason": "好笑"},
        )
        d_react = judge_decider.decide(chat_id="oc_4", text="今天把测试库当生产库清了哈哈哈", now=400.0)
        self.assertEqual(d_react.action, "react")
        self.assertEqual(d_react.emoji, "LAUGH")

    def test_feishu_private_direct_text_and_group_no_mention_event(self) -> None:
        fs = FeishuChannel(self.config, self.storage)
        self.addCleanup(fs.stop)
        fs._bot_open_id = "ou_bot"
        fs._bot_name = "小鸡"

        # 1. 私聊且有 chat_id 时优先走 _send_direct_text（去引用灰条）
        direct_sent: list[tuple[str, str]] = []
        reply_sent: list[tuple[str, str]] = []
        fs._send_direct_text = lambda cid, txt: (direct_sent.append((cid, txt)), "om_sent_p2p")[1]  # type: ignore
        fs._reply_text = lambda mid, txt: (reply_sent.append((mid, txt)), "om_sent_grp")[1]  # type: ignore
        fs._on_message = lambda inc: SimpleNamespace(content="哟，今天这么早", title="小鸡", card_template="blue", as_card=False)  # type: ignore

        fs._process_incoming_async(
            "om_in_1",
            IncomingMessage(session_id="feishu:oc_p2p", text="小鸡早", chat_id="oc_p2p", chat_type="p2p", channel="feishu"),
        )
        self.assertEqual(len(direct_sent), 1)
        self.assertEqual(direct_sent[0], ("oc_p2p", "哟，今天这么早"))
        self.assertEqual(len(reply_sent), 0)

        # 2. 群聊回复走 _reply_text，且同步记录小鸡回复到群上下文 + 机器人发出消息 ID
        fs._process_incoming_async(
            "om_in_grp_1",
            IncomingMessage(session_id="feishu:oc_g1", text="大家中午吃啥？", chat_id="oc_g1", chat_type="group", channel="feishu", proactive=True),
        )
        self.assertEqual(len(reply_sent), 1)
        self.assertTrue(self.storage.is_bot_message_id("om_sent_grp"))
        gmsgs = self.storage.get_group_messages("oc_g1", limit=5)
        self.assertTrue(any(m["sender_name"] == "小鸡" and "今天这么早" in m["content"] for m in gmsgs))

        # 3. 模拟未 @ 小鸡的群聊事件：叫了名字直接进入异步处理
        dispatched: list[IncomingMessage] = []
        fs._executor.submit = lambda fn, *args, **kwargs: dispatched.append(args[1]) if fn == fs._process_incoming_async else None  # type: ignore

        fake_event = SimpleNamespace(
            event=SimpleNamespace(
                message=SimpleNamespace(
                    message_id="om_grp_nomention_1",
                    chat_id="oc_g1",
                    chat_type="group",
                    message_type="text",
                    parent_id="",
                    mentions=[],
                    content=json.dumps({"text": "小鸡你觉得这个点子行不行"}, ensure_ascii=False),
                ),
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_u1")),
            )
        )
        fs._handle_message_event(fake_event)
        self.assertEqual(len(dispatched), 1)
        self.assertIn("点子", dispatched[0].text)

    def test_dual_track_deliverable_tools_router_commands_and_tool_selection(self) -> None:
        # 1. 动态工具触发词覆盖“多维表格”和“电脑取件”，且不会误切纯推理慢脑
        bt_tools = {t["name"] for t in select_tools_for_turn("帮我创建一个多维表格追踪本周运营任务")}
        self.assertIn("create_spreadsheet_deliverable", bt_tools)
        self.assertFalse(should_use_reasoning_model("帮我创建一个多维表格追踪本周运营任务"))

        local_tools = {t["name"] for t in select_tools_for_turn("把我电脑里的简历发给我")}
        self.assertIn("search_local_workspace", local_tools)
        self.assertIn("send_local_file_to_feishu", local_tools)

        # 2. 双轨工具实测：多维表格无权限 -> 自动生成 .xlsx 并回传飞书；云文档无权限 -> 自动生成 .docx 并回传
        csv_sample = "渠道,成交额\n拼多多,5000\n抖音,8000\n".encode("utf-8")
        fake_fs = FakeFeishuDeliverableChannel(bitable_allowed=False, docx_allowed=False, upload_payload=csv_sample)
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            feishu_channel=fake_fs,
        )

        out_sheet, err_sheet = brain._execute_tool_with_status(
            "create_spreadsheet_deliverable",
            {
                "title": "本周任务追踪",
                "headers": ["任务", "负责人", "状态"],
                "rows": [["上新主图", "小王", "进行中"], ["复盘投放", "小李", "已完成"]],
            },
            session_id="feishu:oc_p2p",
            chat_id="oc_p2p",
        )
        self.assertFalse(err_sheet)
        res_sheet = json.loads(out_sheet)
        self.assertEqual(res_sheet["mode"], "xlsx_sent_to_feishu")
        self.assertTrue(Path(res_sheet["local_path"]).is_file())
        self.assertEqual(len(fake_fs.sent_files), 1)
        self.assertTrue(fake_fs.sent_files[0][1].endswith(".xlsx"))

        out_doc, err_doc = brain._execute_tool_with_status(
            "create_document_deliverable",
            {"title": "竞品拆解方案", "markdown_body": "# 核心结论\n- 性价比突出"},
            session_id="feishu:oc_p2p",
            chat_id="oc_p2p",
        )
        self.assertFalse(err_doc)
        res_doc = json.loads(out_doc)
        self.assertEqual(res_doc["mode"], "docx_sent_to_feishu")
        self.assertEqual(len(fake_fs.sent_files), 2)
        self.assertTrue(fake_fs.sent_files[1][1].endswith(".docx"))

        out_chart, err_chart = brain._execute_tool_with_status(
            "generate_chart_image",
            {"title": "渠道对比", "labels": ["拼多多", "抖音"], "values": [5000, 8000], "chart_type": "hbar", "unit": "元"},
            session_id="feishu:oc_p2p",
            chat_id="oc_p2p",
        )
        self.assertFalse(err_chart)
        self.assertTrue(json.loads(out_chart)["sent_to_feishu"])
        self.assertEqual(len(fake_fs.sent_images), 1)

        # 上传表格精准统计 + 导出新 .xlsx 回传
        self.storage.set_kv(
            "last_file_msg:feishu:oc_p2p",
            json.dumps({"message_id": "om_csv", "file_key": "fk_csv", "file_name": "sales.csv"}),
        )
        out_tbl, err_tbl = brain._execute_tool_with_status(
            "analyze_uploaded_table",
            {"operation": "group_by", "group_by": "渠道", "value_col": "成交额", "export_xlsx": True},
            session_id="feishu:oc_p2p",
            chat_id="oc_p2p",
        )
        self.assertFalse(err_tbl)
        res_tbl = json.loads(out_tbl)
        self.assertEqual(res_tbl["rows"][0][0], "抖音")
        self.assertTrue(res_tbl["export"]["sent_to_feishu"])

        # 3. 路由层 /群聊模式 与 /体检
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
            feishu_channel=fake_fs,
        )
        mode_set = router.handle_incoming(
            IncomingMessage(session_id="feishu:oc_g1", text="/群聊模式 活跃", chat_id="oc_g1", chat_type="group", channel="feishu")
        )
        self.assertIn("活跃陪聊", mode_set.content)
        self.assertEqual(self.storage.get_group_mode("oc_g1"), "active")

        probe_reply = router.handle_incoming(IncomingMessage(session_id="feishu:oc_p2p", text="/体检", channel="feishu"))
        self.assertIn("能力体检", probe_reply.content)
        self.assertIn("上传并回传文件", probe_reply.content)

    def test_web_search_filters_dictionary_noise_and_qwen_forced_pro_search(self) -> None:
        # 1. 验证垃圾词典/欧模网结果被精准过滤，不会污染“欧记大排档”搜索
        noisy_items = [
            {"title": "欧字的意思_新华字典", "url": "https://dict.example/ou", "snippet": "欧的拼音、部首、笔顺"},
            {"title": "欧模网 - 3D模型下载", "url": "https://om.example", "snippet": "室内设计模型"},
        ]
        self.assertEqual(filter_search_results("欧记大排档", noisy_items), [])

        mixed_items = noisy_items + [
            {"title": "南昌欧记大排档必点招牌菜推荐", "url": "https://food.example/ouji", "snippet": "蟹脚捞粉、油浸鱼、凤爪必点"},
        ]
        filtered = filter_search_results("欧记大排档", mixed_items)
        self.assertEqual(len(filtered), 1)
        self.assertIn("蟹脚捞粉", filtered[0]["snippet"])

        # 2. 验证百度中文 HTML 解析与多源降级
        baidu_html = (
            '<div class="result c-container">'
            '<h3><a href="https://food.example/ouji">欧记大排档必点菜单</a></h3>'
            '<p>招牌蟹脚捞粉、油浸鱼、椒盐虾推荐。</p></div>'
        )
        b_items = parse_baidu_html(baidu_html, max_results=3)
        self.assertEqual(len(b_items), 1)
        self.assertIn("欧记大排档", b_items[0]["title"])

        def mock_web(request: httpx.Request) -> httpx.Response:
            if "baidu.com" in str(request.url):
                return httpx.Response(200, text=baidu_html)
            return httpx.Response(404)

        w_http = httpx.Client(transport=httpx.MockTransport(mock_web))
        self.addCleanup(w_http.close)
        searched = web_search("欧记大排档", http_client=w_http)
        self.assertEqual(len(searched), 1)
        self.assertIn("蟹脚捞粉", searched[0]["snippet"])

        # 3. 验证千问原生搜索携带 forced_search + search_strategy=pro，且支持 /模型 热切换
        self.config.qwen_api_key = "sk-qwen-test"
        self.config.qwen_api_base = "https://dashscope.local/compatible-mode/v1"
        captured_payloads: list[dict[str, Any]] = []

        def mock_qwen(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(body)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "欧记大排档招牌菜：蟹脚捞粉、油浸鱼、辣卤凤爪。"}}]},
            )

        oai_http = httpx.Client(transport=httpx.MockTransport(mock_qwen))
        self.addCleanup(oai_http.close)
        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            openai_http_client=oai_http,
        )
        ans = brain.openai.search_via_qwen("欧记大排档 招牌菜")
        self.assertIn("蟹脚捞粉", ans)
        self.assertTrue(captured_payloads[-1].get("enable_search"))
        self.assertEqual((captured_payloads[-1].get("search_options") or {}).get("forced_search"), True)
        self.assertEqual((captured_payloads[-1].get("search_options") or {}).get("search_strategy"), "pro")

        # 4. 验证 /模型 千问 热切换与持久化
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
        )
        self.assertEqual(brain.resolve_effective_chat_chain()[0], "deepseek")
        sw = router.handle_incoming(IncomingMessage(session_id="s_m", text="/模型 千问", channel="feishu"))
        self.assertIn("qwen", sw.content)
        self.assertEqual(brain.resolve_effective_chat_chain()[0], "qwen")

    def test_v222_bocha_tavily_link_cache_group_media_scoped_style_and_doctor(self) -> None:
        # 1. 博查 API 优先返回真实 URL + 自动写入会话链接缓存，下一句“发链接”自动注入 System Prompt
        self.config.bocha_api_key = "sk-bocha-test"
        self.config.tavily_api_key = "tvly-test"
        self.config.qwen_api_key = "sk-qwen-test"
        self.config.qwen_api_base = "https://dashscope.local/compatible-mode/v1"
        self.config.primary_provider = "auto"

        # 验证默认 auto 优先千问
        self.assertEqual(self.config.resolve_provider_chain("chat")[0], "qwen")

        # 调研做表类输入不误切无工具慢脑
        self.assertFalse(should_use_reasoning_model("帮我调研深圳5家江西大排档对比做成表格"))

        def mock_search_api(request: httpx.Request) -> httpx.Response:
            url_str = str(request.url)
            if "bochaai.com" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "webPages": {
                                "value": [
                                    {
                                        "name": "欧记大排档大众点评必点榜",
                                        "url": "https://www.dianping.com/shop/ouji123",
                                        "summary": "招牌蟹脚捞粉、跳跳蛙、王牌鸡脚。",
                                        "siteName": "大众点评",
                                    }
                                ]
                            }
                        }
                    },
                )
            if "tavily.com" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "answer": "Tavily summary",
                        "results": [{"title": "Tavily Item", "url": "https://example.com/t1", "content": "ok"}],
                    },
                )
            return httpx.Response(404)

        def mock_oai(request: httpx.Request) -> httpx.Response:
            if "dashscope.local" in str(request.url):
                return httpx.Response(401, json={"error": "invalid api key"})
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            )

        w_http = httpx.Client(transport=httpx.MockTransport(mock_search_api))
        o_http = httpx.Client(transport=httpx.MockTransport(mock_oai))
        self.addCleanup(w_http.close)
        self.addCleanup(o_http.close)

        brain = LLMBrain(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            openai_http_client=o_http,
            web_http_client=w_http,
        )
        out, err = brain._execute_tool_with_status("web_search", {"query": "欧记大排档"}, session_id="feishu:oc_fans")
        self.assertFalse(err)
        parsed = json.loads(out)
        self.assertEqual(parsed["source"], "bocha_api")
        self.assertEqual(parsed["results"][0]["url"], "https://www.dianping.com/shop/ouji123")

        # 下一轮追问“发链接”，System Prompt 自动带入刚搜到的真实 URL
        sys_prompt = brain._build_system_prompt("发链接", session_id="feishu:oc_fans")
        self.assertIn("https://www.dianping.com/shop/ouji123", sys_prompt)

        # 2. 按群独立风格（粉丝群设 sharp，工作群保持默认 concise）
        router = MessageRouter(
            self.config,
            self.storage,
            TriBodyClient(),
            MemoryVaultReader(self.config.memory_vault_dir),
            brain,
        )
        r_style = router.handle_incoming(
            IncomingMessage(session_id="feishu:oc_fans", text="/风格 犀利", chat_id="oc_fans", chat_type="group", channel="feishu")
        )
        self.assertIn("犀利", r_style.content)
        self.assertNotIn("（`sharp`）", r_style.content)
        self.assertEqual(brain.get_active_style("feishu:oc_fans"), "sharp")
        self.assertEqual(brain.get_active_style("feishu:oc_work"), "concise")

        # 3. /体检 真实探测模型 401 与博查联通状态
        doc = router.handle_incoming(IncomingMessage(session_id="feishu:oc_fans", text="/体检", channel="feishu"))
        self.assertIn("401 未授权", doc.content)
        self.assertIn("博查 AI 联网 API", doc.content)
        self.assertIn("联通正常", doc.content)

        # 4. 群聊静默收图与收文件（不刷屏回消息，但自动缓存供后续 @小鸡 识图/算表）
        fs = FeishuChannel(self.config, self.storage)
        self.addCleanup(fs.stop)
        dispatched: list[Any] = []
        fs._executor.submit = lambda fn, *a, **kw: dispatched.append((fn, a))  # type: ignore

        img_evt = SimpleNamespace(
            event=SimpleNamespace(
                message=SimpleNamespace(
                    message_id="om_gimg_1",
                    chat_id="oc_fans",
                    chat_type="group",
                    message_type="image",
                    parent_id="",
                    mentions=[],
                    content=json.dumps({"image_key": "img_k_99"}),
                ),
                sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_u1")),
            )
        )
        fs._handle_message_event(img_evt)
        self.assertEqual(len(dispatched), 0)
        staged_img = json.loads(self.storage.get_kv("last_image_msg:feishu:oc_fans") or "{}")
        self.assertEqual(staged_img.get("image_key"), "img_k_99")


if __name__ == "__main__":
    unittest.main()
