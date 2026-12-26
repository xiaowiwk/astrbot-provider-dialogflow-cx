# AGENTS.md — 维护与协作快速入口

本文件供后续接手维护或扩展 `astrbot-provider-dialogflow-cx` 的 AI 助手快速定位架构与红线；完整架构图、历史踩坑对照表、发版 SOP 与路线图请阅读 [docs/MAINTENANCE.md](docs/MAINTENANCE.md)。

## 项目定位
- **目标**：**AstrBot 4.x 原生小插件**，专注转接 Google Cloud Conversational Agents（Dialogflow CX Playbooks）对话额度（附默认关闭的可选 `dialogflow_cx_stt`）。
- **边界**：不添加多余斜杠指令，不与 AstrBot 生态中的 TTS、表情包、主动聊天、平台插件抢职责（这些玩法依赖于 AstrBot 丰富的生态）；仅内置与 Dialogflow CX 互补的可选联网搜索（免 Key 或辅助小模型摘要，最多并发精读 3 篇）、可选本地 OCR / 视觉小模型看图与动图抽帧，以及通用 AstrBot 工具调用桥接。

## 文件地图
- `cx_client.py`：核心无状态 Dialogflow CX v3 REST 客户端（文件路径/内联 JSON 凭据、独立 Session 代理隔离、防 `SSLEOFError` 重建与 3 次退避重试、`detect_intent_text` / `detect_intent_audio`）。
- `dialogflow_cx_provider.py`：AstrBot 原生适配器（`DialogflowCXChatProvider` + 可选 `DialogflowCXSTTProvider`），含热重载幂等注册、并发最多 3 篇去广告 HTML 正文提取与 SSRF 校验、可选辅助小模型摘要（`aux_llm`）、可选本地 OCR / 视觉小模型看图与动图抽帧、通用 AstrBot 工具调用桥接（`enable_tool_bridge`）、严格 JSON 任务与 `END_SESSION` 空回复自愈重试。
- `_conf_schema.json`：AstrBot 插件设置页配置结构。
- `main.py` / `metadata.yaml` / `requirements.txt`：无指令极简插件入口、元数据与最小依赖清单。
- `scripts/setup_astrbot.py`：幂等、自动备份的 AstrBot 挂接、配置与 `--doctor` 体检脚本。
- `tests/`：单元测试（`test_cx_client.py`、`test_astrbot_provider.py`、`test_setup_astrbot.py`）。
- `docs/MAINTENANCE.md`：长期维护与模型接手手册（架构图、踩坑表、发版与安全 SOP）。
- `.github/`、`SECURITY.md`、`CONTRIBUTING.md`：CI 工作流、Issue/PR 模板与社区治理规范。

## 核心设计约束（红线）
1. **进程零污染代理隔离**：代理仅作用于 `DialogflowCXClient` 自身的 `requests.Session` 和 `httpx.AsyncClient`，**严禁修改 `os.environ["HTTP_PROXY"]` / `HTTPS_PROXY`**。
2. **热重载幂等**：Provider 注册必须兼容 `provider_type_name` 已存在于 `provider_cls_map` 的情况。
3. **无状态 `detectIntent`**：每次调用使用新的 `uuid4().hex` 作为 `session_id`，避免跨会话污染。
4. **费用与安全边界**：
   - `dialogflow_cx_stt` 默认 `enable: False`；
   - 网页正文读取必须经过 `_is_safe_public_url` 校验，拦截本地/内网地址与二进制文件；
   - 严禁在代码、测试、文档或提交中写入任何真实密钥、项目 ID、Agent ID、个人路径、个人端口、第三方 API Key 或私人聊天内容。

## 验证命令
- 核心与脚本单测（CI 一致）：`uv run pytest -v tests/test_cx_client.py tests/test_setup_astrbot.py`
- 真实 AstrBot 环境全量单测：`ASTRBOT_ROOT=<AstrBot目录> <AstrBot_Python> -m pytest -v tests/`
- Schema 语法检查：`python -c "import json; json.load(open('_conf_schema.json', encoding='utf-8')); print('SCHEMA_OK')"`
- 推送前隐私核查：`git status --short --untracked-files=all`
