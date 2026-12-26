# Security Policy

## 安全边界与隐私提醒

1. **绝不公开敏感凭据**：提交 Issue、PR 或贴出报错日志前，请务必移除以下信息：
   - Google Cloud 服务账号 JSON 私钥全文（`private_key`、`private_key_id`、`client_email`）；
   - 真实的 `project_id`、`agent_id`、结算账号 ID 或私人代理地址；
   - 辅助小模型 / 视觉模型的第三方 API Key（如智谱、硅基流动、OpenAI 等）。
2. **本地凭据隔离**：本插件仅在用户本机向 Google Cloud 官方端点（以及用户显式配置的辅助小模型端点）发起请求，不会将密钥上报至任何第三方中转服务。
3. **内置防护机制**：
   - 网页正文抓取强制经过 `_is_safe_public_url` 进行 SSRF 校验，拦截 `localhost`、回环地址、私有内网网段与非文本二进制资源；
   - 代理设置严格隔离在客户端独立会话内，不修改全局 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量；
   - 语音转文字（`dialogflow_cx_stt`）默认关闭，防止意外产生音频计费。

## 报告安全漏洞

如果你发现 SSRF 绕过、密钥泄露、任意文件读取或其他安全隐患：

- **请勿直接在公开 Issue 中披露完整利用细节**；
- 请优先使用 GitHub 仓库的 **Security → Report a vulnerability**（Private Vulnerability Reporting）私密提交，或通过仓库主页联系维护者；
- 请尽量附带复现步骤、受影响版本与修复建议，维护者会在核实后尽快修复并发布安全补丁。
