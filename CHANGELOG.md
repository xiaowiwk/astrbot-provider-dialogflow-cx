# Changelog

本项目遵循 [语义化版本（Semantic Versioning）](https://semver.org/lang/zh-CN/)。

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
