# 长期维护与 AI 模型接手手册（Maintenance Guide）

> 本文档面向后续接手维护、排障或扩展 **`astrbot-provider-dialogflow-cx`** 的开发者与 AI 编程助手。阅读完本手册与 [AGENTS.md](../AGENTS.md)，即可在 3 分钟内完整掌握项目架构、硬性红线、历史踩坑与发版规范。

---

## 1. 项目定位与边界

- **核心职责**：将 Google Cloud Conversational Agents（Dialogflow CX v3 Playbooks）以原生 Provider 形态稳定接入 **AstrBot 4.x**（附可选且默认关闭的 `dialogflow_cx_stt`）。
- **明确不做的事**：
  - 不注册任何斜杠指令（保持零命令污染）；
  - 不重复造轮子去实现 TTS、表情包管理、主动私聊、平台协议适配或 B 站脚本——这些玩法**依赖于 AstrBot 丰富的插件生态**，本插件通过通用 `enable_tool_bridge` 与其协同；
  - 不在仓库内打包/拷贝任何第三方开源项目源码。

---

## 2. 系统架构与核心请求流

```mermaid
flowchart TD
    A["AstrBot Core / 生态插件请求"] --> B["DialogflowCXChatProvider.text_chat / text_chat_stream"]
    B --> C{"是否严格 JSON 后台任务?"}
    C -- "是" --> D["跳过联网与工具注入<br/>采用结构化提示词"]
    C -- "否" --> E["可选看图/动图解析<br/>(vision_mode: off / ocr / vlm)"]
    E --> F["可选工具调用协议注入<br/>(enable_tool_bridge + allowlist)"]
    F --> G["拼装上下文与人设提示词"]
    D --> H["DialogflowCXClient.detect_intent_text<br/>(每次新建 uuid4 session_id)"]
    G --> H
    H --> I{"返回内容判定"}
    I -- "包含联网搜索指令" --> J["ddgs 搜摘要 + 并发安全抓最多 3 篇去广告正文<br/>(_is_safe_public_url SSRF 拦截)"]
    J --> K{"web_search_mode == aux_llm?"}
    K -- "是" --> L["OpenAI 兼容辅助小模型压缩摘要"]
    K -- "否" --> M["正文裁剪直喂"]
    L --> H2["二次 detect_intent_text 生成最终回答"]
    M --> H2
    I -- "空文本 / END_SESSION" --> N["剥离冲突聊天人设 + 精简上下文自动重试 1 次"]
    I -- "工具调用指令" --> O["解析为标准 ToolCalls 返回给 AstrBot Core"]
    I -- "正常文本" --> P["返回 LLMResponse / 流式块"]
```

---

## 3. 核心文件与必须守住的不变量

| 文件 | 职责 | 不可破坏的设计不变量 |
| :--- | :--- | :--- |
| `cx_client.py` | Dialogflow CX v3 REST 与 OAuth 认证客户端 | 1. 代理只作用于自身 `requests.Session`，**严禁写入 `os.environ["HTTP_PROXY"]` / `HTTPS_PROXY`**；<br>2. OAuth 会话禁用长连接复用（`Connection: close`）并在 `SSLEOFError` / `401` / 瞬断时重建会话退避重试（3 次）；<br>3. `detect_intent_text` / `detect_intent_audio` 每次调用使用新 `uuid4().hex` 作为 `session_id`，严禁跨会话复用；<br>4. 同时支持 JSON 文件路径与内联 JSON 文本凭据。 |
| `dialogflow_cx_provider.py` | AstrBot 原生 Provider 适配器 | 1. 注册前必须检查 `provider_type_name` 是否已存在，确保 AstrBot 面板热重载幂等不抛冲突异常；<br>2. 网页全文抓取必须经 `_is_safe_public_url` 校验（拦截 localhost / 私网 / 非 HTTP(S) / 二进制大文件）；<br>3. 严格 JSON 任务（如生态插件的评分/结构化分析）遇 `END_SESSION` 空回复时必须触发剥离冲突人设的兜底重试；<br>4. `dialogflow_cx_stt` 默认 `enable: False`，防止意外触发云端音频计费；<br>5. 动图（GIF/WebP）在 VLM 模式下自动抽关键帧拼图并转 JPEG，VLM 异常时自动回退本地 OCR。 |
| `_conf_schema.json` | AstrBot 插件 WebUI 设置结构 | 修改键名或类型时，必须同步更新 `dialogflow_cx_provider.py` 中的读取默认值、`tests/test_astrbot_provider.py` 与 `README.md`。 |
| `main.py` | 极简插件入口 | 仅负责注册 Provider 与同步插件配置，不添加业务指令。 |
| `scripts/setup_astrbot.py` | 幂等挂接与 `--doctor` 体检脚本 | 修改 AstrBot 配置前必须先落盘备份，支持 `--dry-run` 只读预览；`--doctor` 输出必须脱敏，不得打印任何密钥或完整路径。 |

---

## 4. 历史踩坑与排障对照表（避坑必读）

| 症状 / 报错 | 根因 | 当前解决方案与验证点 |
| :--- | :--- | :--- |
| 代理切节点后连续报 `SSLEOFError` / `ProxyError` | `requests` 连接池复用旧 TLS 通道，代理切节点后半开连接失效 | `cx_client.py` 已设置 OAuth 会话短连接、遇 SSL/网络错误主动销毁并重建 `Session` + 3 次退避重试；改代码时勿重新开启全局复用。 |
| 生态插件（如 B 站评价/结构化 JSON 任务）收到空回复 | 聊天人设指令（如“说话带喵”）与插件要求的严格 JSON Schema 冲突，导致 Playbook 触发 `END_SESSION` 空响应 | `dialogflow_cx_provider.py` 会识别严格 JSON 任务、跳过联网/工具注入，并在首次空返回时自动剥离冲突人设重试 1 次。 |
| AstrBot 热重载插件报 `Provider already registered` | 热重载时 `provider_cls_map` 仍保留旧类引用 | 注册逻辑已做幂等兼容，覆盖更新而非直接报错。 |
| 接入某些混合思考小模型（如 `glm-4.7-flash`）做摘要返回空文本或 429 | 模型默认把输出耗在 `reasoning_content` 上导致 `message.content` 为空，或免费高并发限流 | 文档默认推荐稳定纯输出免费模型（如文本 `glm-4-flash-250414`、视觉 `glm-4.6v-flash`），客户端对小模型异常有清晰日志与回退。 |
| 发无字表情包或 GIF 动图时机器人看不懂 | 纯 OCR 无法理解无文字画面；多帧 GIF 直接发给部分视觉模型会拒收或只看首帧 | `vision_mode="vlm"` 已支持抽取最多 3 帧拼成单张横排图再送视觉模型，并兼容 `vision_reuse_aux_llm` 复用配置。 |
| QQ 聊天无响应但 `--doctor` 全绿 | 通常是本机休眠唤醒后 QQ 协议端（OneBot 客户端）掉线，AstrBot 与 Dialogflow CX 本身仍健康 | 先跑 `scripts/setup_astrbot.py --doctor` 排除模型与代理问题，再检查 AstrBot 日志是否收到新消息事件与 QQ 协议端登录态。 |
| 用户把密钥或 `config.env` 误提交到仓库 | 本地联调常在仓库根目录放置临时 `gcp-cx-key.json` / `config.env` | `.gitignore` 已忽略常见凭据名；任何提交前仍必须执行隐私扫描与 `git status` 检查。 |

---

## 5. 测试与验收矩阵

每次改代码或发版前，按以下顺序验证：

1. **核心与脚本单测（无需 AstrBot，CI 默认执行）**：
   ```bash
   uv run pytest -v tests/test_cx_client.py tests/test_setup_astrbot.py
   ```
2. **配置文件语法验证**：
   ```bash
   python -c "import json; json.load(open('_conf_schema.json', encoding='utf-8')); print('SCHEMA_OK')"
   ```
3. **真实 AstrBot 环境全量契约测试（含 Provider、工具桥接、OCR/VLM、3 篇并发精读、SSRF）**：
   ```powershell
   $env:ASTRBOT_ROOT="D:\AstrBot"
   D:\AstrBot\.venv\Scripts\python.exe -m pytest -v tests/
   ```
4. **提交前隐私扫描**：
   确认 `git ls-files` 与 `git diff` 中无 `BEGIN PRIVATE KEY`、真实 `project_id` / `agent_id` / 结算 ID、第三方 API Key、个人用户名路径或私人聊天记录。

---

## 6. 发版与仓库管理 SOP

1. 同步更新以下 4 处的版本号（遵循 SemVer）：
   - `metadata.yaml` (`version`)
   - `pyproject.toml` (`version`)
   - `main.py` (`@register` 版本号)
   - `CHANGELOG.md`（写清新增、修复与破坏性变更）
2. 跑通第 5 节全部测试 + 隐私检查，确认 GitHub Actions `CI` 工作流为绿色。
3. 推送 `main` 后打语义化 Tag（例如 `v0.4.1`）并创建对应的 GitHub Release，Release Notes 直接提炼自 `CHANGELOG.md`。
4. 处理社区 Issue / PR 时：
   - 发现用户误贴私钥或 API Key，第一时间提醒其立即在 GCP / 模型平台**吊销并轮换密钥**；
   - 新需求先对照第 1 节「项目边界」评估：属于通用生态玩法的引导搭配 AstrBot 生态插件，属于 Dialogflow CX 转接稳定性/能力补齐的再纳入路线图。

---

## 7. 后续演进建议（非阻塞 Backlog）

- **流式体验优化**：跟踪 Google Cloud Conversational Agents 官方 Streaming DetectIntent REST/gRPC 支持情况，待接口稳定后按需评估真流式接入。
- **更多辅助小模型兼容性**：在 `aux_llm` 与 `vlm` 响应解析中，如需兼容默认开启思考模式的模型，可按需提供可选 `extra_body` 开关（如关闭 thinking）与 `reasoning_content` 降级日志。
- **AstrBot 版本适配**：AstrBot 4.x 升级如调整 `Provider` / `ToolSet` 基类签名，优先更新 `tests/test_astrbot_provider.py` 契约测试以第一时间捕获破坏性变更。
