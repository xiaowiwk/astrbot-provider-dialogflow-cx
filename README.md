# astrbot-provider-dialogflow-cx

轻量、专注、易于维护的 **AstrBot 4.x 原生模型提供商插件**，将 **Google Cloud Conversational Agents（Dialogflow CX Playbooks）** 对话额度无缝接入 AstrBot 生态。

> **设计定位**：专注做好 Dialogflow CX 额度转接与稳定对话，不绑架用户工作流，不侵入指令列表（零斜杠指令）；语音合成（TTS）、表情包、主动私聊、平台扩展等交给 AstrBot 完整插件生态协同处理。

---

## 核心特性

- **原生 WebUI 配置**：在 AstrBot「模型提供商」页面直接填写 `cx_project_id`、`cx_agent_id` 与密钥（支持填写本地 JSON 路径，或直接粘贴 GCP 服务账号 JSON 内容，方便 Docker / 远程面板部署）。
- **进程级代理隔离与换节点自愈**：代理仅作用于 GCP OAuth 与 `detectIntent` 请求，绝不修改全局环境变量；遇到代理换节点引发的 `SSLEOFError` 或网络瞬断时，自动销毁重建会话并退避重试。
- **可选联网搜索（插件设置页下拉切换）**：
  - `关闭`：纯对话模式，极致轻量；
  - `插件内置免 Key 搜索`（默认）：模型在遇到不懂或实时问题时自主触发搜索，自动抓摘要并并发安全深读最多 **3 篇** 公开网页正文（内置广告/导航/评论区清洗与内网 SSRF 拦截）；
  - `接入免费/轻量小模型摘要`（推荐）：可填入任意免费 OpenAI 兼容小模型（如智谱免费模型、硅基流动、Groq、本地 Ollama），由辅助小模型把多篇网页正文压缩成高密度事实摘要再喂给 Dialogflow CX，更干净且不易触发长文截断。
- **可选看图与动图理解（插件设置页下拉切换）**：
  - `关闭` / `仅本地免费 OCR`（安装 `rapidocr-onnxruntime` 零 API 识图文字）；
  - `视觉小模型看图与动图`：可复用上方小模型或单独接入本地 Ollama / 免费 OpenAI 兼容视觉模型（如 `qwen2.5vl:3b`、`GLM-4V-Flash`），自动抽取 GIF/WebP 动图关键帧，看懂无字表情包与照片，异常时自动回退本地 OCR。
- **通用 AstrBot 工具调用桥接（Function Calling）**：
  - 可选开启 `enable_tool_bridge`（支持可选工具白名单），将 AstrBot 生态插件注册的 `ToolSet`（如表情包 `meme_manager` 的 `send_meme` 等）以极轻量文本指令桥接给 Dialogflow CX，原生兼容 AstrBot 全生态工具调用。
- **可选语音转文字（`dialogflow_cx_stt`）**：复用同一套 GCP 密钥，默认关闭以防意外触发音频计费。
- **无状态会话与自愈保护**：每次 `detectIntent` 使用独立 `session_id` 防止跨群串上下文；内置长提示词与严格 JSON 后台任务触发 `END_SESSION` 空回复时的自愈重试；支持 AstrBot 面板热重载无冲突。

---

## 目录结构

| 文件 | 说明 |
| :--- | :--- |
| `cx_client.py` | Dialogflow CX v3 无状态 REST 客户端（OAuth/JSON 直填、隔离代理、SSL 自愈重试） |
| `dialogflow_cx_provider.py` | AstrBot 原生 Chat Completion 与可选 STT Provider 适配器 |
| `_conf_schema.json` | AstrBot 插件设置页元数据（联网模式下拉框、辅助小模型表单、OCR 开关） |
| `main.py` / `metadata.yaml` / `requirements.txt` | AstrBot 插件入口、元数据与核心依赖（仅 3 个基础包） |
| `scripts/setup_astrbot.py` | 可选自动化挂接、配置备份与 `--doctor` 体检脚本 |
| `tests/` | 核心客户端、Provider 契约、SSRF/去广告与部署脚本单元测试 |

---

## 快速开始

### 第 1 步：准备 Google Cloud Conversational Agents 密钥
1. 在 [Conversational Agents 控制台](https://conversational-agents.cloud.google.com/) 创建或打开你的 Playbook Agent，从地址栏记下 `Project ID`、`Location`（通常为 `global`）和 `Agent ID`。
2. 建议在默认 Playbook 的 **Instructions** 中写入：
   ```text
   - 严格按照输入中【角色人设与系统规则】设定的人格与语气回复。
   - 参考【最近对话上下文】自然延续话题，不要忘记上一句内容。
   - 始终直接输出回复内容给用户，严禁自行结束会话（END_SESSION）。
   ```
3. 在 GCP 控制台 **IAM 和管理 → 服务账号** 创建拥有 **`Dialogflow API Client`** 角色的服务账号，生成并下载 JSON 密钥（建议同步设置低额预算提醒）。

### 第 2 步：安装插件到 AstrBot
- **方式 A（AstrBot WebUI）**：在 AstrBot 面板 **插件 → 安装插件** 填入本仓库地址，或将仓库克隆至 `<AstrBot目录>/data/plugins/astrbot_plugin_dialogflow_cx`。
- **方式 B（开发者本地联接）**：使用符号链接/目录联接挂到 `<AstrBot目录>/data/plugins/astrbot_plugin_dialogflow_cx`，重启 AstrBot 即可。

可选增强依赖（按需安装到 AstrBot 的 Python 环境）：
```bash
# 开启内置免 Key 联网搜索
pip install ddgs

# 开启本地离线图片转文字（OCR）
pip install rapidocr-onnxruntime
```

### 第 3 步：在 AstrBot WebUI 填写密钥与联网选项
1. **配置模型与密钥**：进入 **模型提供商 → 对话 → `+ 新增` → `Dialogflow CX (Google Cloud)`**：
   - `cx_key_file`：填密钥文件路径（默认自动在插件目录与 `AstrBot/data/` 查找 `gcp-cx-key.json`），或**直接粘贴服务账号 JSON 完整文本**；
   - `cx_project_id`、`cx_agent_id`、`cx_location`（默认 `global`）；
   - `proxy`：如需代理访问 Google Cloud，填入如 `http://127.0.0.1:7890`；
   - 保存后点击 **获取模型列表** 并启用 `dialogflow-cx-playbook`，将其设为默认对话模型。
2. **配置联网模式（可选）**：进入 **插件 → Dialogflow CX 提供商 → 设置**：
   - 在 **联网搜索模式** 下拉框中可选择 `关闭` / `内置免 Key 联网搜索` / `接入免费或轻量小模型整理摘要`；
   - 选「小模型摘要」时填入任意 OpenAI 兼容接口（如硅基流动、Groq、DeepSeek 或本地 Ollama）即可生效。

---

## 自动化部署辅助与体检（可选）

```bash
# 预览将要执行的配置变更（只读）
python scripts/setup_astrbot.py --astrbot-dir <AstrBot目录> --dry-run

# 自动联接插件并备份/更新 cmd_config.json
python scripts/setup_astrbot.py --astrbot-dir <AstrBot目录> --install-extras

# 运行脱敏环境与实时连通性体检
python scripts/setup_astrbot.py --astrbot-dir <AstrBot目录> --doctor
```

## 开发与测试

```bash
# 安装开发依赖
uv sync

# 核心客户端与部署脚本单测
uv run pytest -v tests/test_cx_client.py tests/test_setup_astrbot.py

# 在已安装 AstrBot 的环境中运行完整 Provider 契约测试
ASTRBOT_ROOT=<AstrBot目录> <AstrBot_Python> -m pytest -v tests/
```

## 推荐搭配的开源生态（不打包第三方源码）

本仓库保持轻量化与纯粹定位，**不捆绑第三方项目源码**。以下优秀开源项目可与本插件通过 AstrBot 生态按需自由组合，打造零额外 API 费用的全本地多模态体验（安装与使用请遵循各自原仓库的开源协议）：

| 生态组件 | 作用 | 原仓库 / 官方链接 |
| :--- | :--- | :--- |
| **AstrBot** | 多平台聊天机器人主框架与插件生态 | https://github.com/AstrBotDevs/AstrBot |
| **Ollama** | 本机免费运行轻量视觉/摘要小模型（如 `qwen2.5vl:3b`），为本插件提供联网摘要与无字表情包/动图理解 | https://github.com/ollama/ollama |
| **HachiMic（哈基麦）** | 本地免费音色复刻与配音工作室（Apache-2.0），可配合 AstrBot TTS 提供专属语音 | https://github.com/Hajimi0721owo/HachiMic |
| **AstrBot 表情包管理插件** | 配合本插件的「通用工具调用桥接」让机器人自主检索并发送表情包 | 请在 AstrBot 插件市场安装 `meme_manager` |

## License

[MIT](LICENSE)
