# auto-mode-safeguard-passthrough-fallback

## Goal

- 消除 Claude Code 在 Auto Mode 下经由网关（CC V2 `2.1.293`、`2.1.354` 与 AGY）触发“网关不兼容 / 缺少服务端 `safeguard_results`”提示与 2027-02-16 后退化审批/拒绝的问题，同时保持发往上游的请求字节不变（零 Prompt Cache 影响）。
- **范围包含**：
  1. CC V2 `2.1.293` 真实透传上游 Anthropic 返回的 `message_delta.delta.safeguard_results`（流式与非流式 JSON）。
  2. 网关新增默认关闭（`passthrough`）的管理员可配开关 `intercept_auto_mode_safeguard_mode`（`passthrough | mock_allow | mock_block`），在请求携带 `safeguards(type=dangerous_tool_use)` 且上游 200 响应未返回 `safeguard_results` 时（如 AGY、CC V2 `2.1.354` 或旧模型画像），按本轮真实吐出的 `tool_use.id` 兜底补齐 `safeguard_results`；上游已有真 `safeguard_results` 时原样保留（有真用真）。
  3. 管理后台设置页（`Settings.vue` + `settingsSchema.ts`）暴露该开关及安全边界说明。
- **明确不做**：
  - 不对 `2.1.354` 引入本地 TLS MITM 解密，不改动受管管理员钩子 `engine.js`（不触发容器策略重建）；
  - 不修改冻结基线迁移 `database_schema.rs`，不新增数据库迁移；
  - 不改动发往上游的请求头、请求体或缓存断点；
  - 不对非 200 错误、断流/流内 `error` 响应或未声明 `dangerous_tool_use` 的请求伪造 `safeguard_results`。

## Acceptance Criteria

- CC V2 `2.1.293` 收到上游流式 `message_delta.delta.safeguard_results`（单帧或多帧 `message_delta`）时，流式 SSE 与非流式 JSON 均能原样向客户端交付真实的 `safeguard_results`，即使后台开关保持默认 `passthrough`。
- 网关设置 `intercept_auto_mode_safeguard_mode` 默认返回 `"passthrough"`，`PUT /admin/settings` 拒绝非法值并热加载生效；未开启时 AGY/CC 响应字节零变化。
- 开启 `mock_allow` 或 `mock_block` 后，带 `safeguards(dangerous_tool_use)` 的 `/v1/messages` 200 响应（含 AGY 流式/非流式/WebSearch、CC V2 `2.1.354`、无真结果的 CC V1）：
  - 上游已返回真实 `safeguard_results` 时（如 CC V1 / CC V2 `2.1.293`）原样透传、不覆盖；
  - 上游缺失 `safeguard_results` 时，无工具轮补 `tool_uses: {}`，多工具轮精确按实际吐出的每个 `tool_use.id` 补 `not_flagged` 或 `flagged`（带 `explanation`）；
  - 流内 `event: error`、提前 EOF、非 200 响应、`x-flower2api-local-response` 响应均绝不补齐 `safeguard_results`；
  - 含固定 `content-length` 的 SSE 响应（如 AGY `tool_stream`）不会因字节增长截断；超过单事件解析上限的超大 `content_block_delta` 不 OOM 且不丢字节。
- 前端构建与类型检查通过，Python 与 Rust 定向单测全绿，并用本机真实 Claude Code CLI 对离线回环网关验证 Auto Mode 无弹窗且 `/status` 保持 `Auto mode server: Enabled`。
