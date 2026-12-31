# 小鸡 · CHIRP v2.2.2

面向个人与职场团队的 **免 `@` 群友 + 真交付成品的多模型多模态 Skill-Agent 随身智能助手**——内置 **DeepSeek + 通义千问（阿里云百炼）+ 官方 Gemini 快慢双脑路由与熔断降级**、**活人感反客服腔风格引擎**、**群聊免 `@` 智能插话与防刷屏决策器**、**多维表格 / Excel / Word / 中文图表双轨直发交付**、**全量表格精准统计**、**安全本机远程取件**、**可热插拔 `skills/*.md` 技能引擎**、**长期记忆 + 混合向量 RAG** 与 **全链路可观测性看板**，支持 **7×24 无黑框托盘守护** 与 **免 Python 绿色便携 `.exe`**。

---

## 一、快速启动（国内免翻墙 1~2 秒秒回）

- **便携绿色版（推荐公司电脑）**：解压 `dist\Chirp-v2.2.2-Windows-Portable.zip` → 复制 `.env.example` 为 `.env` 填入 API Key 与飞书凭据 → 双击 `Chirp.exe` 静默驻留右下角小鸡托盘。
- **本机源码托盘启动**：双击 `scripts\start_tray.vbs`。
- **推荐 `.env` 国内免翻墙双通道配置（DeepSeek 快慢双脑 + 千问 VL 识图/联网/向量 RAG）**：
  ```env
  PRIMARY_PROVIDER=qwen
  FALLBACK_PROVIDERS=deepseek,qwen,gemini
  VISION_PROVIDER=auto
  DEFAULT_STYLE=concise
  GROUP_CHAT_MODE=smart

  # 通义千问 / 阿里云百炼（推荐默认主力：对话 + 慢脑 + VL 识图 + 强制深搜 + 向量 RAG）
  QWEN_API_KEY=sk-你的阿里云百炼密钥
  QWEN_MODEL=qwen-plus
  QWEN_REASONING_MODEL=qwen-max
  QWEN_VL_MODEL=qwen-vl-max

  # 专业 AI 联网搜索 API（强烈推荐：稳定带真实可点 URL，彻底告别爬虫反爬）
  # 国内免翻墙首选博查（https://open.bochaai.com），可选备用 Tavily（https://tavily.com）
  BOCHA_API_KEY=
  TAVILY_API_KEY=

  # DeepSeek（可选热备）
  DEEPSEEK_API_KEY=sk-你的DeepSeek密钥
  DEEPSEEK_MODEL=deepseek-chat
  DEEPSEEK_REASONING_MODEL=deepseek-reasoner

  # 可选：官方 Gemini（有代理时开启，支持原生扫描版 PDF 与 Transcribe 1 语音转写）
  GEMINI_API_KEY=
  GEMINI_MODEL=gemini-helium
  GEMINI_PROXY=
  ```

---

## 二、v2.2.0 核心能力与快捷指令

| 模块 | 亮点能力 / 快捷指令 |
| :--- | :--- |
| **群聊免 `@` 智能参与** | 按群独立控制三档模式（`smart` 智能群友 / `active` 活跃陪聊 / `mention_only` 仅艾特），支持叫名字、引用回复小鸡、快脑判别自然插话/静默点表情与防刷屏冷却；`/群聊模式` 或群里直接说“小鸡安静点 / 活跃点”一键切换 |
| **私聊去引用 & 反客服腔** | 私聊直接发送原生纯文本（去掉每条都带「回复 xxx」的机械引用灰条）；彻底封杀“有什么要办的/今天想干点啥”式客服收尾；发 `/体检` 一键实测当前飞书应用权限状态 |
| **真干活双轨交付成品** | 直接说“建多维表格/做表”“写成 Word 文档”“画柱状图/折线图/排行图” → 优先尝试飞书原生多维表/云文档 API，无权限自动无缝生成标准 `.xlsx` / `.docx` / 高清中文 `.png` 图表并直发飞书聊天框（Excel 在飞书点「导入为多维表格」3 秒上云） |
| **表格精准统计 & 远程取件** | 上传 `.xlsx`/`.csv` 后支持全量精确汇总、分组求和/均值、条件筛选、TopN 排行并导出新 `.xlsx` 回传；手机飞书里可安全检索并拿取电脑白名单目录里的简历/报告/文档（严格拦截 `.env`/密钥/数据库） |
| **快慢双脑 & 可插拔 Skills** | `/风格 [自然\|职场\|犀利\|朋友]` · `/技能列表` · `/技能 <名> <内容>` · `/开启技能` · `/关闭技能` · `/统计 [天数]` |
| **长期记忆 & 混合向量 RAG** | 私聊后台无感提炼长期记忆 + `/记住` `/记忆` `/忘掉`；百炼 `text-embedding-v3` + BM25 混合检索 + Auto-RAG 静默预检索 + `/问知识库` |
| **多模态 & 情报周报闭环** | `/看图`（千问 VL 免翻墙） · `/转文字` · `/读文件` · `/早报` · `/周报` · `/群列表` · `/发群` · `/转发` · `/投票` · `/总结` · `/提醒` · `/天气` · `/搜` · `/读网页` |
