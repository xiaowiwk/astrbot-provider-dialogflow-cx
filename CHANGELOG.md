# Changelog

本项目遵循 [语义化版本（Semantic Versioning）](https://semver.org/lang/zh-CN/)。

## [0.4.3] - 2026-12-27

### 修复与体验优化
- **打通表情包与生态插件发图/工具调用双通道**：
  - `modalities` 补齐 `"tool_use"`（`["text", "image", "tool_use"]`），修复 `meme_manager` 等插件按模态校验工具能力时误移除 `send_meme` 工具的问题；
  - `cx_client.format_chat_prompt` 超长 `system_prompt` 截断改为**首尾保留**，并将默认 `max_system_chars` 提升至 `6000`，避免插件追加在末尾的分类表与发图/工具规则被裁切。
- **修复裸 Python `--doctor` 探测崩溃**：修复 `scripts/setup_astrbot.py` 在未安装 `google` 父包的纯标准库 Python 中调用 `importlib.util.find_spec("google.oauth2")` 抛出 `ModuleNotFoundError` 的边界缺陷。
- **极简安装体验与控制台 URL 自动解析**：`scripts/setup_astrbot.py` 新增 `--console-url`（及 `--agent-id` 传入完整 URL）自动提取 `project_id` / `location` / `agent_id`；`README.md` 同步精简为仅需 JSON 密钥的一键提示词模板。

## [0.4.2] - 2026-12-26

### 修复与体验优化
- **一键脚本支持纯标准库启动**：移除 `scripts/setup_astrbot.py` 顶层对 `cx_client` 第三方包的强依赖，新机器使用系统默认 Python 即可直接运行 `--dry-run`、自动装依赖与 `--doctor` 体检，彻底消除“先有鸡还是先有蛋”的导入报错。
- **补全部署脚本 CLI 直传参数**：新增 `--key-file`、`--project-id`、`--agent-id`、`--location`、`--language-code`、`--webui-port`、`--skip-deps` 参数，并支持 `--proxy 无/direct` 直连归一化与从服务账号 JSON 自动补全 `project_id`；同步修复无 `config.env` 重跑时误覆盖已有 `cx_key_file` 的问题。
- **拆清核心依赖与可选依赖并精准体检 AstrBot 环境**：默认部署自动向 AstrBot 的 Python 环境安装核心依赖（`google-auth` / `httpx` / `requests`），`--install-extras` 额外安装 `ddgs` 与 `rapidocr-onnxruntime`；`--doctor` 改为直接探测 AstrBot 虚拟环境，且可选依赖/WebUI 未启动项以 `[INFO]` 提示不再误判体检失败。
- **版本号与发版 SOP 对齐**：同步 `main.py`、`metadata.yaml`、`pyproject.toml` 版本号一致，并在 `docs/MAINTENANCE.md` 与单元测试中加入版本号一致性校验。

## [0.4.1] - 2026-12-26

### 新增
- **联网精读升级**：内置联网搜索支持并发安全精读最多 **3 篇** 公开网页正文（`search_max_articles`，默认 `3`），兼顾信息密度与延迟。
- **完整开源治理与 CI**：新增 GitHub Actions 自动化测试工作流（`.github/workflows/ci.yml`）、结构化 Issue 表单（自带脱敏提醒）、PR 自检模板、`SECURITY.md` 与 `CONTRIBUTING.md`。
- **长期维护手册**：新增 [docs/MAINTENANCE.md](docs/MAINTENANCE.md) 并升级 `AGENTS.md`，系统沉淀架构数据流、核心不变量、历史踩坑排障表与发版 SOP，方便后续开发者与 AI 助手接手。
- **开箱体验文档完善**：`README.md` 补全 3 个 Google Cloud 官方直达链接、一键交由本地 AI 助手自动安装的提示词模板，以及带作者署名的推荐搭配 AstrBot 开源生态清单。

## [0.4.0] - 2026-12-25

### 新增
- **通用 AstrBot 工具调用桥接（`enable_tool_bridge`）**：将 AstrBot 生态插件注册的 `ToolSet`（如 `meme_manager` 表情包发送等）以轻量文本指令桥接给 Dialogflow CX，并支持可选工具白名单与流式透传。
- **看图与动图理解模式（`vision_mode`）**：新增 `off` / `ocr` / `vlm` 下拉切换，支持复用辅助小模型或接入独立 OpenAI 兼容视觉模型（如本地 Ollama `qwen2.5vl:3b`），内置 GIF/WebP 动图关键帧抽帧拼图，失败自动回退本地 OCR。
- **推荐开源生态文档**：在 `README.md` 新增外部生态组合指引与原仓库致谢（坚持不捆绑第三方代码）。

### 修复
- **严格 JSON 后台任务自愈**：识别插件后台的严格 JSON 结构化请求，跳过联网/工具注入并使用结构化提示词；首轮与聊天人设冲突触发 `END_SESSION` 空回复时自动剥离冲突人设重试。

## [0.3.0] - 2026-12-25

### 变更（轻量化重构）
- 正式定名为 **`astrbot-provider-dialogflow-cx`**（插件标识 `astrbot_plugin_dialogflow_cx`），专注纯 AstrBot 原生 Provider 插件定位，移除独立直连脚本与多余依赖（`websockets`）。
- 移除全部插件斜杠指令，避免污染 AstrBot 命令列表，功能分工回归 AstrBot 插件体系。
- 全面去敏感与工程化清理，移除本机硬编码路径与私有示例词。

### 新增
- **内联服务账号 JSON 支持**：WebUI 的 `cx_key_file` 既支持本地文件路径，也支持直接粘贴 GCP 服务账号 JSON 文本，并自动补全 `project_id`。
- **插件设置页下拉菜单（`_conf_schema.json`）**：支持下拉切换联网搜索模式（`关闭` / `内置免 Key 搜索` / `接入免费或轻量小模型摘要`），按需展开 OpenAI 兼容辅助小模型配置。
- **正文去广告清洗升级**：单篇网页全文提取优先锁定 `<article>` / `<main>` 主正文区，并过滤常见广告、推荐栏、侧边栏与评论区容器。
- **换节点与瞬断自愈**：`DialogflowCXClient` OAuth 会话改用短连接防陈旧 TLS 复用，遇 `SSLEOFError` / 瞬断 / `401` 自动重建会话并退避重试。
- **一键挂接与体检脚本**：新增去敏感的 `scripts/setup_astrbot.py`（支持 `--dry-run`、自动备份与 `--doctor` 体检）。
