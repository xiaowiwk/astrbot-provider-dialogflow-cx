## 变更摘要

<!-- 简要说明本次 PR 解决了什么问题或新增了什么能力 -->

## 关联 Issue

Closes #

## 变更类型

- [ ] Bug 修复 (`fix`)
- [ ] 新功能 (`feat`)
- [ ] 文档 / 维护手册 (`docs`)
- [ ] 重构 / 测试 / CI (`refactor` / `test` / `chore`)

## 合并前自检

- [ ] 未包含任何真实密钥、JSON 私钥、个人路径、真实 `project_id`/`agent_id` 或第三方 API Key
- [ ] 代理配置仍严格隔离在独立客户端会话中，未修改全局环境变量
- [ ] 已运行 `uv run pytest -v tests/test_cx_client.py tests/test_setup_astrbot.py` 并全部通过
- [ ] 如修改了配置项或对外行为，已同步更新 `_conf_schema.json`、`README.md` 与 `CHANGELOG.md`
