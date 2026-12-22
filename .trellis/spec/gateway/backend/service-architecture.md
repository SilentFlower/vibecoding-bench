# cc2api Backend Service Architecture

本目录按业务域拆分网关服务子规范：
- 原生后端选择与契约：[service-native-backend.md](./service-native-backend.md) · 验证/拒绝原因/disabled thinking/工具进度：[service-native-backend-tests.md](./service-native-backend-tests.md)
- Claude V2 认证、组织策略与标题/建议归属：[service-claude-v2-auth.md](./service-claude-v2-auth.md)
- 原生持续预热与 AGY 跨模型 CRIU 启动：[service-prewarm-and-criu.md](./service-prewarm-and-criu.md)
- 压缩编解码、SSE 有界解码与通用 HTTP 边界：[service-codecs-and-http.md](./service-codecs-and-http.md)
- V1 上游 Session 池与峰值预热：[service-session-pool-v1.md](./service-session-pool-v1.md)
- Claude V2 原生上游 Session 池：[service-session-pool-v2.md](./service-session-pool-v2.md)
- 槽位、RPM 准入与 OAuth Usage Scoped 窗口：[service-admission-and-limits.md](./service-admission-and-limits.md)
- 5h/7d 用量控制线与 Fable 周上限 fallback：[service-usage-and-fallback.md](./service-usage-and-fallback.md)
- OAuth 凭据解析、永久错切号与 v3 重授权导入：[service-oauth-credentials.md](./service-oauth-credentials.md)
- v3 API 稳定会话与智能准入：[service-v3-scheduling.md](./service-v3-scheduling.md) · 校验/CLI身份导入/热更新：[service-v3-scheduling-tests.md](./service-v3-scheduling-tests.md)
- Claude 会话策略封禁与 429 共用决策：[service-policy-and-429.md](./service-policy-and-429.md)
- CC V2 交互式 WebSearch、拒答落盘与 502 热接管：[service-cc-v2-websearch-and-hardening.md](./service-cc-v2-websearch-and-hardening.md)
- 多平台账号、AGY 原生凭据与并发在线调整：[service-agy-credentials.md](./service-agy-credentials.md)
- AGY Messages/WebSearch 与自动压缩阈值：[service-agy-messages-and-websearch.md](./service-agy-messages-and-websearch.md)
- AGY 系统提示词位置与图文续问：[service-agy-prompt-position.md](./service-agy-prompt-position.md)
- AGY V2 受管刷新与 CLI 执行器错误识别：[service-agy-v2-refresh-and-errors.md](./service-agy-v2-refresh-and-errors.md)
- AGY 工具续轮与开流失败：[service-agy-tool-turns-core.md](./service-agy-tool-turns-core.md) · [合同续与矩阵](./service-agy-tool-turns-contracts.md) · [示例与测试](./service-agy-tool-turns-tests.md)
- AGY V2 续轮防死锁、显式会话头与 Gemini 工具分叉：[service-agy-v2-hardening.md](./service-agy-v2-hardening.md)

## 适用范围

本文件约束 `services/gateway/src/` 的 Rust 后端结构：

```text
src/main.rs
src/handler/
src/middleware/
src/model/
src/service/
src/store/
src/tlsfp/
```

## 分层契约

- `main.rs` 只负责装配：加载 `Config`、初始化 tracing、注册 SQLx Any driver、初始化 DB/cache/store/service、启动后台 poller、构建 router。
- `handler/router.rs` 负责 HTTP 路由、DTO 解析、管理 API 返回形状和静态资源 fallback，不把复杂业务逻辑塞进 handler。
- `middleware/auth.rs` 只处理管理端 Bearer 密码认证；网关 API token 鉴权留在 `gateway_fallback` 进入 `TokenStore` 查询。
- `model/` 是 DB/API 共享结构。新增字段要同步 store 映射、前端类型和迁移。
- `service/` 放业务逻辑：账号调度、Gateway 转发、OAuth、usage poller、telemetry、rewriter、version profile。
- `store/` 放持久化与缓存抽象。不要让 handler 直接写 SQL。
- `tlsfp/` 和 `craftls/` 是 TLS 指纹链路，改动要按协议/抓包任务处理。

## Claude 账号旧转发配置退役

### 适用范围

账号创建、热更新以及 V1 消息、Token 计数和客户端遥测均使用此合同。

### 接口

管理入口为 `POST /admin/accounts` 和 `PUT /admin/accounts/:id`。列表和详情共用新的账号数据结构。

### 行为

`billing_mode`、`allow_1m_models`、`auto_telemetry` 及模拟发送次数和过期时间退出回显。历史库保留兼容列。旧表单中的三个配置键在更新类型判断前被忽略。客户端发来的真实遥测走原有非生成请求转发。

### 输入与结果

| 输入 | 结果 |
| --- | --- |
| 旧账号申请 1M | `anthropic-beta`、正文 `betas` 或模型后缀 `[1m]` 均由 V1 接收，运行时与上游决定最终结果 |
| 同时申请未授权的 Fast Mode | V1 在发送前返回 400 |
| 客户端遥测遇到上游错误 | 返回上游错误，历史开关值对结果无影响 |

### 示例

旧客户端发送 `{"name":"研发","auto_telemetry":true}` 时仅更新备注。若需要查看模型用量，应读取现有用量统计。模拟遥测的历史计数不能作为模型调用次数。

### 回归

`native_v1_requested_1m_roundtrip` 验证两种历史白名单的正常响应和上游拒绝。`retired_account_options_preserve_real_telemetry` 通过公开路由验证真实遥测成功和错误。账号浏览器回归覆盖手工新建、授权后创建及编辑保存。

## Gateway 热路径规则

`GatewayService::handle_request` / `handle_request_inner` 是最高风险路径。修改前必须明确：

- 请求是否应在账号选择前拦截，例如 assistant prefill、warmup、Auto Mode classifier、非流探针缓存。
- 请求是否会消耗账号并发/RPM；粘性会话下不能因为 RPM 超限随意切号破坏缓存。
- 请求体是否被读取、解压、改写或缓存；读取后转发必须使用最终 body。
- Claude Code 请求改写必须在 CCH 和 `cc_version` 重新计算前完成。
- 上游非成功响应如果要重试，必须保留原有错误体兼容性和敏感信息边界。
- SSE 流式响应只能插入明确允许的 keepalive/comment，不要重排上游 chunk。

## 设置热刷新模式

新增全局 setting 通常要经过这些位置：

```text
src/store/settings_store.rs     默认值常量
src/store/db.rs                 首次插入默认值 / 旧值迁移
src/handler/router.rs           GET/PUT 校验与 reload 调用
src/service/gateway.rs / gateway/config.rs  RwLock 缓存、reload_* 方法、热路径读取（`gateway/` 与 `gemini/` 子模块分别通过父入口 re-export 保持原路径不变）
apps/web/src/api.ts                  前端类型或字段
apps/web/src/components/Settings.vue 控件和文案
```

不要只在 `settings_store.rs` 加常量。漏掉 reload 会导致 UI 写入后服务仍用旧值；漏掉 migration 会导致老实例没有默认值。

画像选择配置通过 `reload_profile_selection_config` 将 mode/default 一次性读入同一把 `RwLock`。请求通过原始 UA 准入后、读取 body 前冻结选择；客户端模式的重试和异步回调复用该画像，不能随 reload 串版。完整配置、账号副本及遥测/缓存契约见 [按客户端 UA 选择请求画像](../protocol/profile-switching-and-ua.md#scenario-按客户端-ua-选择请求画像)。

## 后台任务边界

- `UsagePollerService` 负责 OAuth usage 主动刷新，不应写网关热路径状态；`PollMode::ConfiguredAccounts` 仅覆盖 `claude_code`（`auto_poll_usage` 不对反重力开放），`PollMode::ResetWindows` 额外扫描 `list_platform_accounts()` 中存在 `agy_has_reset_pending` 的活跃反重力账号并经 `AgyQuotaRefreshCoordinator` 异步触发低频刷新。
- `PrimePollerService` 负责峰值预热调度，发出的请求也可能命中网关治理规则；新增拦截规则时必须说明是否影响预热。
- Telemetry 自动代发必须遵守隐私边界，不发送 prompt、tool input、响应正文、token 或 cookie。

## Common Mistakes

| 反模式 | 风险 | 正确做法 |
|--------|------|----------|
| 在 handler 里直接拼 SQL 或写调度逻辑 | 路由层膨胀，测试困难 | 放进 service/store |
| 新 setting 只改默认常量 | 老 DB、UI、热缓存不同步 | 按 settings 热刷新模式全链路更新 |
| 网关读 body 后继续转发原 request | 上游收到空 body 或旧 body | 明确重建 request body |
| 粘性会话遇到限流直接换号 | Claude Code prompt cache 被破坏 | 粘性请求等待或本地返回 |
| CCH 之前/之后插入 body 改写顺序不清 | 请求签名不匹配真实客户端 | 所有 body 改写先完成，再统一算 CCH |

