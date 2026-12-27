# 小鸡 · CHIRP v2.0.0

面向个人与职场团队的 **多模型多模态 Skill-Agent 随身智能助手**——内置 **DeepSeek + 通义千问（阿里云百炼）+ 官方 Gemini 三模型自适应路由与熔断降级**、**去 AI 味风格引擎**、**可热插拔 `skills/*.md` 技能引擎**、**长期记忆 + BM25 轻量知识库 RAG**、**AI 运营情报早报 & 一键周报闭环** 以及 **全链路可观测性看板（`/统计`）**，支持 **7×24 无黑框托盘守护** 与 **免 Python 绿色便携 `.exe`**。

---

## 一、快速启动（国内免翻墙 1~2 秒秒回）

- **便携绿色版（推荐公司电脑）**：解压 `dist\Chirp-v2.0.0-Windows-Portable.zip` → 复制 `.env.example` 为 `.env` 填入 API Key 与飞书凭据 → 双击 `Chirp.exe` 静默驻留右下角小鸡托盘。
- **本机源码托盘启动**：双击 `scripts\start_tray.vbs`。
- **推荐 `.env` 国内免翻墙双通道配置（DeepSeek 极速秒回 + 千问 VL 识图热备）**：
  ```env
  PRIMARY_PROVIDER=auto
  FALLBACK_PROVIDERS=qwen,deepseek,gemini
  VISION_PROVIDER=auto
  DEFAULT_STYLE=concise

  # DeepSeek（主力文本 1~2 秒秒回）
  DEEPSEEK_API_KEY=sk-你的DeepSeek密钥
  DEEPSEEK_MODEL=deepseek-chat

  # 通义千问 / 阿里云百炼（国内免翻墙识图 qwen-vl-max + 对话热备 qwen-plus）
  QWEN_API_KEY=sk-你的阿里云百炼密钥
  QWEN_MODEL=qwen-plus
  QWEN_VL_MODEL=qwen-vl-max

  # 可选：官方 Gemini（有代理时开启，支持原生扫描版 PDF 与 Transcribe 1 语音转写）
  GEMINI_API_KEY=
  GEMINI_MODEL=gemini-helium
  GEMINI_PROXY=
  ```

---

## 二、核心架构能力与快捷指令

| 模块 | 快捷指令 / 亮点能力 |
| :--- | :--- |
| **多模型路由 & 去口癖风格** | `/风格 [极简\|职场\|犀利\|朋友]`（内置反 AI 腔红线，彻底治好套话口癖）；主力通道异常 10 秒内自动熔断降级至备用模型 |
| **可插拔 Skills 技能引擎** | `/技能列表` · `/技能 <名> <内容>` · `/开启技能` · `/关闭技能`；首发 5 套职场/运营技能（`anti-cliche`、`workplace-comms`、`weekly-report`、`competitor-teardown`、`meeting-minutes`），往 `skills/` 新增 `.md` 后发 `/重载配置` 零代码扩展 |
| **长期记忆 & 知识库 RAG** | `/记住 [#分类] <偏好>` · `/记忆` · `/忘掉 <编号>`；`/问知识库 <问题>` 基于 BM25 混合分词检索收藏夹与历史文档并附精确引用溯源 |
| **多模态（识图 / 语音 / 文档）** | `/看图 [提问]`（千问 VL 国内直连 / Gemini 互备） · `/转文字 [要求]`（Gemini Transcribe 1） · `/读文件 [提问]`（PDF/Word/Excel/TXT/CSV 速读并自动入库 RAG） |
| **AI 运营情报早报 & 一键周报** | `/早报`（RSS 去重 + 聚类 + 运营选题建议） · `/周报 [天数]`（自动聚合近 7 天待办/收藏/群聊/项目进展） |
| **全链路可观测性看板** | `/统计 [天数]` — 实时展示总调用量、成功率、平均/P95 延迟、Token 消耗、工具调用成功率与多模型降级次数 |
| **群聊遥控 & TriBody 联动** | `/群列表` · `/发群` · `/转发` · `/投票` · `/总结` · `/提醒` · `/天气` · `/搜` · `/读网页` · `/状态` · `/日报` · `/拍板` |
