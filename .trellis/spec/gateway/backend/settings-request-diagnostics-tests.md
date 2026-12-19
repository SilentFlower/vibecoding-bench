---
applies_to: [services/gateway/src/service/diagnostics.rs, services/gateway/src/service/tui_sender.rs]
triggers: [零块拒答诊断, V2 Messages协议头]
---

# 请求诊断验证、零块拒答与 V2 协议头

## Scenario: 请求级诊断与发送尝试关联（校验与测试）

> 核心签名与契约见 [settings-request-diagnostics.md](./settings-request-diagnostics.md#scenario-请求级诊断与发送尝试关联)。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 401 恢复、签名修复或换号 | 同一根请求，独立尝试与实际账号/状态/重试原因 |
| 模拟、缓存、本地拒绝 | 根结果明确，未发送时尝试数为零 |
| 选号 / 凭据 / 环境绑定 / 原生准备失败，均返回本地 503 | 分别记录 `account_selection` / `credentials` / `runtime_prepare` / `native_prepare`，保留原 HTTP 响应；无边界的通用 503 为 `gateway` |
| 原始会话映射、重试、换号 / info 或 debug | 根 original_session_id 保持入站完整值 / 两种模式均记录 |
| 显式会话缺失或会话头无效，且有稳定输入／无有效派生键／旧 JSON 缺字段 | 保存实际派生键／会话字段可空／兼容读取 None |
| 已核验的反重力工具接续或重读，缺少客户端值 | 记录原工具轮派生键，保留原工具账号归属 |
| 账号改名 / 删除 / 旧记录缺展示字段 | 查询当前名称邮箱 / LEFT JOIN 保留诊断及 ID，资料为空 / 兼容读取 |
| 流内错误、读取异常、取消 | 保留部分 token，受控终态，响应原始字节继续透传 |
| 生成公开响应前取消且缺少已知错误阶段 | `cancelled/downstream_headers`，HTTP 状态为空，保留实际尝试与预留 |
| V2 历史缓存守卫 422 / 模型返回同形 422 | 均保留一次实际尝试；已确认模型响应分别为 0 / 1，阶段由受信来源决定 |
| 损坏压缩、采样超限、非法 JSON | `partial=true`，受控错误类型与观察失败计数，不阻断业务 |
| 队列满、写入或清理失败 | 记录脱敏失败信号，不改变转发/费用，不返回假完整覆盖 |
| 非法分页、账号、时间或结果筛选 | 400 |
| 未鉴权管理查询 / 不存在详情 / 存储不可用 | 401 / 404 / 503，不伪装为空列表 |
| SQLite/PG 首次/重复迁移，可空字段从开始到终态 | 幂等、正确保留 NULL，无参数类型漂移 |
| 非法模式 / 设置读取失败 / 历史缺 log_mode | 400且同批零写入 / 保留缓存 / 显示历史未知 |
| 七天边界 / 超期仍有真实许可 / 超期无许可 | 保留 / 保护 / 查询隐藏并由后台回收 |

### 5. Scenarios and Examples

- 正常：new-api 留下响应 ID，管理员以 `correlation_id` 查到根 UUID，再读取两次 401→200 尝试；sender evidence 的 request_id 对应尝试 UUID。
- 边界：账号已选中，内部 `/internal/v3/transport/:id` 返回 503，根结果为 `local_rejected/runtime_prepare` 且尝试数为零。错误用法是将所有 `ServiceUnavailable` 归为 `account_selection`；正确处理是在失败出口记录阶段，并由终结保护保留该阶段。
- 边界：两个真实 session 借用同一上游成员时，真实散列不同、上游散列相同；目标过期后可观察新目标，诊断不能延长旧目标 TTL。
- 正常：客户端发送原始 session A，上游池映射成 B；根 original_session_id 保存 A，尝试保留 A/B 的账号域散列。错误用法：以 sender 生成的 B 填充原始字段。正确处理：入站解码后冻结 A，所有后续映射只补充原有尝试摘要。
- 正常：普通 API 缺少客户端值，网关以派生键 K 绑定账号。列表和详情均下发 `derived_session_id=K`，页面可复制同一完整值。原始字段跟随客户端提供的值，摘要分别保存。
- 错误用法：HTTP 200 且没有完整 usage 就填零并标成功，或把缓存/中间重试写入原费用表。正确处理：未知值为 `null`，结果与完整性分开判定，费用保持原语义。
- PostgreSQL 可空正整数示例：`.bind(request.account_id.unwrap_or(0))` 配合 `NULLIF($7,0)`；不能直接复用先绑定 `None::<i64>`、再绑定实值的 Any 缓存语句，也不能把未知账号持久化为真实 0。
- 正常：info 请求排队后切换 debug，该次仍保存 info 摘要且完整内容零落盘；后续请求采用 debug。错误用法是发送时重读模式或用当前设置填补历史模式。正确处理是入口冻结并读取各记录的可选字段。

- 正常：根请求最终使用账号8，各次重试分别关联账号7和8；管理员修改名称后下一次查询显示新名称。错误用法：查询完整账号凭据再交前端逐行映射，或把邮箱写入持久诊断。正确处理：管理查询只关联当前安全字段，根请求与每次尝试独立匹配实际 ID。

### 6. Tests Required

- `sqlite_diagnostics_storage_contract` 与显式执行 `postgres_diagnostics_storage_contract`：开始→终态、重复写入、迟到快照、NULL、分页/账号/关联过滤、重开连接、七天精确边界；追加跨账号名称邮箱、改名、空资料、删除后保留记录及 ID、持久摘要无邮箱与凭据的断言。PG 使用 `CC2API_DIAGNOSTICS_TEST_POSTGRES_DSN` 指向独立临时库，ignored 不等于通过。
- `retention_protects_live_requests_and_expires_stale_unfinished_records`、`migrate_request_log_mode_preserves_explicit_debug`、`log_mode_setting_validates_atomically_and_defaults_to_info`、`request_log_mode_reload_preserves_effective_cache_on_failure`：真实在途保护、结束回收、默认迁移/幂等、校验原子性与实际缓存。
- `diagnostics_preserve_bytes_and_correlate_anonymous_sessions`：最终参数、stop_reason、null token、匿名标识、头值保留/散列反查及合成秘密不泄露。
- `diagnostics_local_503_preserves_failure_stage_and_uses_generic_fallback`：四类明确阶段及无阶段的通用 503，经响应消费和实际持久化后保留正确阶段、503 状态和 `local_rejected`；响应正文保持原样，摘要不包含任意错误文本且尝试数为零。
- `original_session_diagnostics_freeze_ingress_and_validate_boundaries`、`original_session_diagnostics_survive_local_policy_rejection`：正文/单头来源、重复头、两种日志模式、本地响应和正文拒绝、冻结一次、UTF-8 256 字节边界、控制字符、列表与详情一致；存储合同追加重开连接保留原始值、换号保持原值及旧 JSON 缺字段断言。
- `v3_messages_routes_and_records_derived_sessions`、`verify_agy_gemini.py` 覆盖派生调度键与根摘要同值、工具回填继承和显式值优先。`verify_management_ui.py::verify_request_metadata` 核对列表与详情的原始值、派生标记、旧记录空态和完整复制。
- `diagnostics_record_stream_errors_and_cancellation_once`、`diagnostics_report_observation_failures_without_changing_bytes`、`diagnostics_cover_early_cancellation_and_unavailable_storage`：流内错误、读取失败、取消、超限/解码/解析、数据库故障与响应保真。
- `diagnostics_overload_and_write_failures_are_observable` 与 `diagnostics_routes_require_admin_and_expose_committed_requests`：队列立即返回、健康计数、管理员鉴权、分页错误和详情查询。
- Gateway 现有真实 HTTP 回归：`gateway_usage_records_real_responses_once_without_telemetry` 验证 JSON/SSE/gzip/取消、缓存/count_tokens 与费用次数；签名重试、OAuth 恢复、setup 换号及 `gateway_hello_probe_reuses_resolved_upstream_session` 核对独立尝试、实际画像和会话归属。
- `raw_body_header_order_and_upstream_error_survive_bridge`：sender 证据保留尝试 UUID，上游业务 headers 不泄漏该 UUID，原字节/头顺序不变。执行 `cargo fmt --check` 与完整 `cargo test --locked`；协议改写变化复用完整测试中的 CCH 回归或补定向验证。


## V2 受管直发零块拒答的诊断

### 1. 适用范围

- 同一已认领模型步骤明确报告 `refusal`，缺少可交付内容及同轮用量，账号事件源以 `502/api_error` 结束公开 JSON 或 SSE 请求。

### 2. 接口

- 受管 Mod 向会话绑定的 `POST /direct-http-reply` 回报 `{"ticket":"…","status":200}`。事件源以当前步骤、预留及一次性票据核对回包。管理详情通过 `GET /admin/request-diagnostics/:request_id` 读取同次记录。

### 3. 契约

- 已绑定事件源的私有 502 使用 `local_provider_event`，并在 `_tui_policy_evidence.stop_reason` 提供 `refusal`。经同次回包票据确认的 HTTP 200 可以写入整数 `_tui_upstream_http_status`。公开 JSON 错误信封过滤这两个私有字段。
- 根 `status_code=502`。根与尝试阶段为 `transport_error/tui_response_projection`。同一预留的一次尝试记录 `stop_reason=refusal`，模型响应确认计数增加一次。

### 4. 验证和错误矩阵

- 同次票据的实际 HTTP 200 → 尝试 `status_code=200`。
- 票据无效、旧运行件省略状态、状态值类型不符 → 尝试 `status_code=null`。可独立确认拒答时仍保留 `refusal`。
- 真实上游 HTTP 502 → 尝试 `status_code=502`，阶段 `upstream_headers`。提供方正文中同名字段无私有归属。

### 5. 观察示例

- 模型 HTTP 200 后发出零块拒答，网关公开 502，管理端分别读取根的 502、尝试的 200 和 `refusal`。缺少同轮用量时各 token 字段为空。缺少可核验的模型响应头耗时和请求 ID 时两项为空。
- 启用会话封禁后，原主体同会话重试使用既有 `400/session_policy_blocked` 和零新增模型投递。普通空 `end_turn` 通过公开失败的原分支记账，后续同会话问题仍可提交。

### 6. 回归入口

- `verify_tui_installed_direct_stop.py --reason refusal --representation json --empty-refusal-retry`，并将表示切换到 `sse`。逐一核对公开状态、同预留尝试状态、停止原因、空用量、实际投递和后续封禁。
- 响应投影与诊断 Rust 测试覆盖缺失及畸形状态、上游真 502 和没有模型证据的私有 502。


## Scenario: V2 Messages 协议头

### 1. 适用范围

V2 的 `POST /v1/messages` 调用方协议头与 V1 `services/runtime/src/control/header-policy.ts` 保持同一组九个名称。账号身份与 SDK 运行时头由已绑定的发送链组装。

### 2. 接口

- 网关在私有 prepare 提出 `x-v3-tui-model-header-policy: 1`。发送器同时收到已鉴权 Unix 源的 `model_headers_protocol: 1` 和 `model_header_policy_protocol: 1` 时才确认，并写入整数 `model_header_policy: 1`。
- 入口筛选后缺少 `Accept` 时，网关在私有 prepare 设置 `x-v3-tui-model-accept-omitted: 1`。发送器据此从模型选项移除内部 HTTP 客户端补入的 `Accept`，让 SDK 选择出站值。客户端显式传入的 `Accept: */*` 仍按流式请求的覆盖规则处理。
- `model_headers_len` 沿用独立 JSON 对象段，长度上限为 `BODY_LIMIT`。字段值为 HTTP 字节的 Latin-1 表示。未协商时，支持 `model_headers_protocol` 的旧组合沿用 ASCII 版本与 beta 两字段转送。

### 3. 数据合同

- 允许 `anthropic-version`、`anthropic-beta`、`accept`、`accept-language`、`cache-control`、`anthropic-dangerous-direct-browser-access`、`x-claude-code-prev-tool-durations`、`x-claude-code-compaction`、`x-claude-code-context-compacted`。跳过 `Connection` 点名的字段。多行 beta 按顺序以逗号合并，三个 HTTP 列表字段以逗号加空格合并。
- 账号源从本轮已认证的 CLI 模型回调取得 SDK 默认头和 `x-stainless-*`。已准入的调用方值覆盖同名非版本、非 beta 默认头。`Accept` 仅在公开 `stream: true` 时允许覆盖。公开非流式转上游 SSE 时使用 SDK 的 `Accept`，SDK 省略该头时由发送器补 `text/event-stream`，受管请求详情将该出站头标为运行时生成。
- 普通 API 选项通过本轮 SDK beta 子集校验后使用 SDK 的能力声明。原生输入或含 `system` 角色消息的输入保留非空调用方 beta。受管发送器在缺少 OAuth beta 时追加该声明。

### 4. 异常

| 条件 | 行为 |
| --- | --- |
| 单值协议头重复 | 网关返回 400 `duplicate_header` |
| 声明的 `anthropic-version` 与支持版本不符 | 返回 422 `unsupported_parameter` |
| 普通 API 请求的 beta 超出该轮原生 SDK 能力 | 在认领模型回调之前返回 422 `unsupported_parameter` |
| 私有选项出现额外名称、不可发送的字节或未知策略编号 | 账号源拒绝该次预留 |

### 5. 场景

调用方设置 `anthropic-dangerous-direct-browser-access: false` 时，协商成功后的出站使用该值。调用方提供的 `x-stainless-os` 由网关丢弃，最终 SDK 字段取自本轮回调。网关已升级且账号组件尚未升级时，新网关仍先校验入口协议头，账号侧按旧握手处理。

调用方传入 `Accept: application/json;q=0.9`，本轮 SDK 使用 `Accept: application/json`。公开流式请求出站保留 `q=0.9`。公开非流式请求出站使用 SDK 的 `application/json`，正文仍向模型请求 SSE。

### 6. 验证

`tui_model_header_policy_matches_v1_field_and_value_rules` 覆盖多值、`Connection`、合法扩展字节和错误码。`negotiated_model_headers_follow_intact_body_only` 核对长选项段与正文的独立性。账号侧 `test_tui_session.py` 核对 SDK 头来源、显式或隐式非流式的 `Accept` 选择与无效 beta 零模型投递。`verify_tui_final_tls.py` 核对流式透传、非流式转 SSE 的头和正文、对应的请求详情标记、旧协议兼容和无效版本零模型投递。

