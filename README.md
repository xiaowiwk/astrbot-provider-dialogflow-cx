# astrbot-provider-dialogflow-cx

[![CI](https://github.com/xiaowiwk/astrbot-provider-dialogflow-cx/actions/workflows/ci.yml/badge.svg)](https://github.com/xiaowiwk/astrbot-provider-dialogflow-cx/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)
[![AstrBot 4.x](https://img.shields.io/badge/AstrBot-4.20%2B-7B61FF.svg)](https://github.com/AstrBotDevs/AstrBot)

**AstrBot 4.x 原生小插件**，专注将 **Google Cloud Conversational Agents（Dialogflow CX Playbooks）** 官方正规对话额度无缝接入 AstrBot，让你在 QQ 等平台直接拥有稳定的聊天大脑。

> **设计边界**：本插件专心把 Dialogflow CX 的对话额度接稳，不侵入命令列表（零斜杠指令）；语音合成（TTS）、表情包、主动私聊、B 站互动等丰富玩法**依赖于 AstrBot 丰富的插件生态**按需组合。

---

## 核心能力

- **安全正规 · 官方直连**：全程直连 Google Cloud 官方 REST API，服务账号 JSON 密钥仅保存在你自己的本地机器或 AstrBot 配置中，无第三方中转。
- **WebUI 开箱直填**：在 AstrBot「模型提供商」页面填写 `cx_project_id`、`cx_agent_id` 与密钥（支持本地 JSON 路径，也支持直接粘贴完整 JSON 文本，方便 Docker / 远程面板部署）。
- **进程级代理隔离与换节点自愈**：代理仅作用于本插件自身的 HTTP 会话，绝不污染全局环境变量；遇到代理切节点触发 `SSLEOFError` 或网络瞬断时自动重建连接并退避重试。
- **可选自主联网 + 精读最多 3 篇网页**（插件设置页下拉切换）：
  - `关闭`：纯对话模式；
  - `内置免 Key 搜索`（默认）：遇到不懂的新词或实时资讯自主触发搜索，自动去广告并发精读最多 **3 篇** 公开网页正文（内置内网 SSRF 安全拦截）；
  - `接入免费/辅助小模型摘要`（**推荐**）：填入任意 OpenAI 兼容小模型 Key（如智谱免费文本模型 `glm-4-flash-250414`、硅基流动、Groq 或本地 Ollama），先将长网页提炼成高密度摘要再喂给主模型，回答更快更准。
- **可选看图、无字表情包与动图理解**（插件设置页下拉切换）：
  - `关闭` / `本地免费离线 OCR`（安装 `rapidocr-onnxruntime` 零 API 识图文字）；
  - `视觉小模型看图与动图`：可复用上方小模型或接入免费视觉模型（如智谱免费视觉模型 `glm-4.6v-flash` 或本地 Ollama `qwen2.5vl:3b`），自动抽取 GIF/WebP 动图关键帧看懂无字表情包与照片，异常自动回退本地 OCR。
- **通用 AstrBot 生态工具桥接（`enable_tool_bridge`）**：将 AstrBot 生态插件注册的 `ToolSet`（例如表情包插件 `meme_manager` 的发图工具）桥接给 Dialogflow CX，支持可选工具白名单与流式透传。
- **无状态会话与严格 JSON 自愈**：每次 `detectIntent` 使用独立 `session_id` 防串上下文；针对长提示词或后台严格 JSON 任务触发 `END_SESSION` 空回复内置自愈重试；可选 `dialogflow_cx_stt` 默认关闭以防意外计费。

---

## 快速上手（把安装交给 AI，人只需拿密钥）

### 3 个 Google Cloud 官方直达链接
1. **查看 1000 美元免费试用说明（官方定价页）**：https://cloud.google.com/products/conversational-agents/pricing
2. **创建项目、创建 Playbook 代理与切换模型（Conversational Agents 控制台）**：https://conversational-agents.cloud.google.com
3. **下载服务账号 JSON 密钥（IAM 服务账号页）**：https://console.cloud.google.com/iam-admin/serviceaccounts

### 第 1 步：在谷歌网页拿到 JSON 密钥（约 3 分钟）
1. 打开 **Conversational Agents 控制台**，新建或选择你的项目，点击 **Create agent → Build your own**，区域选 `global`、语言选 `zh-cn`、类型选 **Playbook** 创建。
2. 在默认 Playbook 的 **Instructions** 中留一段泛用指令即可（具体聊天人设后续全部在 AstrBot 里随时修改，以后谷歌上线更新的模型也直接在此页面下拉切换、插件免改）：
   ```text
   - 严格按照输入中【角色人设与系统规则】设定的人格与语气回复。
   - 参考【最近对话上下文】自然延续话题，不要忘记上一句内容。
   - 始终直接输出回复内容给用户，严禁自行结束会话（END_SESSION）。
   ```
3. 从控制台地址栏记下 `projects/<Project ID>/locations/global/agents/<Agent ID>` 中的 **Project ID** 与 **Agent ID**。
4. 打开 **服务账号页**，确保账号具备 **`Dialogflow API Client`** 角色，点右侧三点菜单 **管理密钥 → 添加键 → 创建新密钥 → JSON**，下载私钥文件到本地（建议在结算页查看「赠金」确认专项试用额度已激活）。

### 第 2 步：直接交给你的本地 AI 助手自动安装（推荐）
把下面这段话复制发给能操作本机的 AI 助手（如 Claude Code、Codex、Antigravity 等），自动拉取仓库、安装依赖、配置并完成 `--doctor` 连通性体检（`Project ID` 与系统代理均可自动识别）：

```text
请帮我把 GitHub 仓库 https://github.com/xiaowiwk/astrbot-provider-dialogflow-cx 安装到我本机的 AstrBot，并运行 --doctor 体检确保连通。
- 我的 GCP 服务账号 JSON 密钥路径：<拖入文件或填路径>
请从 JSON 自动读取 project_id、自动探测本机 AstrBot 目录与系统代理；若需要 Agent ID，先尝试用该密钥查询我项目下的 Agent，查不到或有多个时再问我。全程不要打印或上传私钥内容。
```

> **提示**：服务账号 JSON 本身不含 `Agent ID`；如果希望一次对话不追问、直接一把通，在上面多贴一行 `- Conversational Agents 控制台链接：<直接粘贴地址栏完整 URL>`（`scripts/setup_astrbot.py --console-url` 会自动解析 `Agent ID` 与区域）。

### 第 2 步（备选）：手动安装到 AstrBot
- **AstrBot WebUI**：进入 **插件 → 安装插件**，填入本仓库地址 `https://github.com/xiaowiwk/astrbot-provider-dialogflow-cx` 即可安装。
- **可选增强依赖**（按需在 AstrBot 的 Python 环境中安装）：
  ```bash
  # 开启内置免 Key 联网搜索
  pip install ddgs

  # 开启本地离线图片识字（OCR）
  pip install rapidocr-onnxruntime
  ```
- **WebUI 配置**：
  1. **模型提供商 → 对话 → `+ 新增` → `Dialogflow CX (Google Cloud)`**：填入 `cx_key_file`（本地路径或直接粘贴 JSON 文本）、`cx_project_id`、`cx_agent_id`、`cx_location`（默认 `global`）与可选 `proxy`，保存后拉取模型列表并启用 `dialogflow-cx-playbook`。
  2. **插件 → Dialogflow CX 提供商 → 设置**：按需配置联网模式（推荐选「接入免费或轻量小模型整理摘要」）、看图/动图模式与通用工具调用桥接。

---

## 自动化挂接与体检脚本（可选，裸 Python 可直接运行）

`scripts/setup_astrbot.py` 启动时不依赖任何第三方包，支持直接通过命令行参数传入 GCP 凭据（也兼容仓库根目录的 `config.env`），并会自动向 AstrBot 的 Python 环境安装核心依赖（`google-auth` / `httpx` / `requests`）：

```bash
# 1. 只读预览将执行的配置变更（不改文件、不装依赖；支持 --console-url 自动解析 Project/Agent/区域）
python scripts/setup_astrbot.py --astrbot-dir <AstrBot目录> \
  --key-file <JSON路径> --console-url <控制台地址栏链接> --dry-run

# 2. 自动联接插件、向 AstrBot 环境安装核心+可选依赖并备份/更新配置
python scripts/setup_astrbot.py --astrbot-dir <AstrBot目录> \
  --key-file <JSON路径> --console-url <控制台地址栏链接> --install-extras

# 3. 运行脱敏环境与实时连通性体检（自动探测 AstrBot 的 Python 环境）
python scripts/setup_astrbot.py --astrbot-dir <AstrBot目录> --doctor
```

---

## 推荐搭配的开源生态（不打包第三方源码）

本仓库**不捆绑任何第三方项目源码**。以下优秀开源项目可与本插件在 AstrBot 体系中按需自由组合，使用与二次开发请遵循各自原仓库的开源协议：

| 生态组件 | 作用 | 作者 | 原仓库链接 |
| :--- | :--- | :--- | :--- |
| **AstrBot** | 多平台聊天机器人主框架与插件生态 | AstrBotDevs | https://github.com/AstrBotDevs/AstrBot |
| **HachiMic（哈基麦）** | 本地免费音色复刻与配音工作室（Apache-2.0），可为机器人提供本地语音合成 | Hajimi0721owo | https://github.com/Hajimi0721owo/HachiMic |
| **表情包管理器 `meme_manager`** | 配合本插件工具调用桥接，让机器人自主按情绪检索并发送表情包 | anka (`anka-afk`) | https://github.com/anka-afk/astrbot_plugin_meme_manager |
| **主动消息 `proactive_chat`** | 让机器人在私聊和群聊中结合上下文发起主动消息 | DBJD-CR (`Pancakes-Labs`) | https://github.com/Pancakes-Labs/astrbot_plugin_proactive_chat |
| **B站 AI Bot `bilibili_ai_bot`** | 让角色在 B 站自主刷视频、回评论与私信、发动态 | chenluQwQ | https://github.com/chenluQwQ/astrbot_plugin_bilibili_ai_bot |
| **Ollama** | 本机免费运行轻量视觉/摘要小模型（如 `qwen2.5vl:3b`） | ollama | https://github.com/ollama/ollama |

---

## 目录结构与开发测试

| 文件 / 目录 | 说明 |
| :--- | :--- |
| `cx_client.py` | Dialogflow CX v3 无状态 REST 客户端（路径/内联 JSON、隔离代理、SSL 自愈重试） |
| `dialogflow_cx_provider.py` | AstrBot 原生 Chat Completion 与可选 STT Provider（联网/去广告/SSRF、OCR/VLM、工具桥接、`END_SESSION` 自愈） |
| `_conf_schema.json` | AstrBot 插件设置页配置结构 |
| `main.py` / `metadata.yaml` / `requirements.txt` | 无指令插件入口、元数据与最小依赖清单 |
| `scripts/setup_astrbot.py` | 自动挂接、配置备份与 `--doctor` 体检脚本 |
| `tests/` | 核心客户端、Provider 契约、工具桥接与部署脚本单元测试 |
| `docs/MAINTENANCE.md` / `AGENTS.md` | 长期维护手册与 AI 接手指南 |

```bash
# 安装开发依赖并运行核心与脚本单测
uv sync
uv run pytest -v tests/test_cx_client.py tests/test_setup_astrbot.py

# 在已安装 AstrBot 的环境中运行完整 Provider 契约测试
ASTRBOT_ROOT=<AstrBot目录> <AstrBot_Python> -m pytest -v tests/
```

---

## 社区协作、安全与维护

- 遇到 Bug 或功能建议请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 并使用 Issue 模板提交；
- **切勿在公开 Issue / PR / 日志中粘贴真实的 GCP JSON 私钥、API Key 或结算账号 ID**，安全问题请参阅 [SECURITY.md](SECURITY.md)；
- 后续维护者与 AI 协作助手请查阅 [AGENTS.md](AGENTS.md) 与长期维护手册 [docs/MAINTENANCE.md](docs/MAINTENANCE.md)。

## License

[MIT](LICENSE)
