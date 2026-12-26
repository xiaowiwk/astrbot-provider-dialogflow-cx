# Contributing Guide

欢迎为 `astrbot-provider-dialogflow-cx` 提交 Issue 与 Pull Request！为了让仓库长期保持稳定、易维护，请在参与协作前花 1 分钟了解以下约定。

## 设计原则

1. **边界清晰**：本插件专注做好 Google Cloud Conversational Agents（Dialogflow CX Playbooks）到 AstrBot 的模型转接与稳定对话，不添加多余斜杠指令，不与其他 AstrBot 生态插件（TTS、表情包、主动聊天、平台适配器）抢职责。
2. **不捆绑第三方源码**：推荐生态通过文档链接与标准接口协同，不将其他开源项目代码复制到本仓库。
3. **代理零污染**：任何网络改动都必须保持代理仅作用于本插件会话实例，严禁修改 `os.environ["HTTP_PROXY"]` / `HTTPS_PROXY`。
4. **默认省钱安全**：任何可能触发额外云端计费的能力（如 STT）默认保持关闭，网络抓取必须保留 SSRF 校验。

## 本地开发与验证

```bash
# 1. 安装开发依赖
uv sync

# 2. 运行核心客户端与挂接脚本单测
uv run pytest -v tests/test_cx_client.py tests/test_setup_astrbot.py

# 3. 校验插件设置页 schema 合法性
python -c "import json; json.load(open('_conf_schema.json', encoding='utf-8')); print('SCHEMA_OK')"

# 4. 如有本地 AstrBot 环境，运行完整契约测试
ASTRBOT_ROOT=<AstrBot目录> <AstrBot_Python> -m pytest -v tests/
```

## 提交规范

- 推荐使用 Conventional Commits（如 `feat:`、`fix:`、`docs:`、`refactor:`、`test:`、`chore:`）；
- 提交前务必检查 `git status` 与 `git diff`，确认未混入真实 `gcp-cx-key.json`、`config.env`、个人路径或任何 API Key；
- 改动 `_conf_schema.json` 或 `dialogflow_cx_provider.py` 公开行为时，请同步更新单元测试与 `CHANGELOG.md`。
