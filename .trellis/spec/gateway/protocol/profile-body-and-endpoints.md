---
applies_to: [services/gateway/src/service/version_profile.rs, services/gateway/src/service/rewriter.rs]
triggers: [Fable body, fallbacks, Haiku thinking, 2.1.280]
---

# Claude Code Body 契约与 2.1.280 补充端点

> 承接 [claude-code-profile-upgrade.md](./claude-code-profile-upgrade.md) 的 `### 3. Contracts` 后半部分。

Fable body 契约：

- `claude-fable-5` 与 `claude-fable-5-1` 是两个精确模型画像；wire 改写不能用宽泛
  `claude-fable-*` 前缀把二者合并。
- `max_tokens=64000` 默认只在缺失时补齐，不覆盖用户已有值。
- `fallbacks` 必须来自选中的版本画像，只在缺失时补齐，不重复追加，不覆盖用户已有字段。
  - `2.1.257` 的 `claude-fable-5-1` 使用字符串 `"default"`。
  - `2.1.257` 的 `claude-fable-5` 同样使用字符串 `"default"`，不能回退为数组。
  - `2.1.260` 的 `claude-fable-5-1` 使用字符串 `"default"`。
  - `2.1.280` 的 `claude-fable-5-1` 主请求不自动补 `fallbacks`；调用方已有字段保持不变。
  - `2.1.220` 使用 `[{"model":"claude-opus-5"}]`。
  - `2.1.197` 及旧回滚画像保留 `[{"model":"claude-opus-4-8"}]`。
- `2.1.257 claude-fable-5` 缺少 thinking 时补 `{"type":"adaptive"}`，不补 display；
  `2.1.257 claude-fable-5-1` 与 `2.1.260 claude-fable-5-1` 只在缺失时补
  `{"type":"adaptive","display":"updates"}`，不得覆盖客户端已有 thinking 字段。
- `2.1.257` Fable 5.1 beta 顺序必须使用画像常量，其中包含
  `server-side-fallback-2026-07-01` 和 `thinking-display-updates-2026-08-18`，且不包含
  `redact-thinking-2026-02-12`；Fable 5 保留 redact，但 fallback beta 也必须是
  `server-side-fallback-2026-07-01`。
- `2.1.260` Fable 5.1 在 `2.1.257` 画像基础上增加
  `per-turn-control-2026-07-01`；当前没有 `2.1.260 claude-fable-5` 证据，不能套用该画像。
- `2.1.280` Fable 5.1 使用 adaptive thinking/display updates、max effort 和 64000
  max_tokens，但初始主请求未观察到 fallback；不得沿用 2.1.260 的自动 fallback。
- `2.1.220` Fable 顶层字段顺序为 `model,messages,system,tools,metadata,max_tokens,thinking,context_management,fallbacks,output_config,diagnostics,stream`；旧画像保留旧顺序。
- Fable 5/5.1 的 `fallbacks="default"` 必须发送给上游，并按上面的精确版本与模型规则
  参与 CCH；旧画像是否裁剪 fallback 由各自 `CchProfile` 决定。

`2.1.280` 主模型 body 契约：

- Opus 5.5 缺少字段时补 `max_tokens=128000`、
  `thinking={"type":"adaptive","display":"updates"}` 和 `output_config.effort=max`。
- Sonnet 5、Fable 5.1、Opus 4.8 使用 64000；Sonnet 5、Fable 5.1、Opus 4.8 使用
  adaptive thinking/max effort。Sonnet 4.5 使用 32000 与 enabled thinking 31999，不补 effort。
- Opus 5.5 不支持强制工具调用，但网关必须保留调用方显式 `tool_choice=any|tool`，让上游
  返回协议错误；不得静默改为 auto 或关闭 thinking。显式 disabled、thinking、effort 和
  max_tokens 继续遵守既有“只补缺失字段”语义。
- Haiku main 保持 `max_tokens=32000`、enabled thinking 31999/display updates；probe、title、
  non-stream aux 使用各自窄画像。

`2.1.260` 通用与 Haiku body 契约：

- Opus 5、Sonnet 5 主请求缺少 thinking 时补
  `{"type":"adaptive","display":"updates"}`，`max_tokens` 缺失时补 `64000`，并使用
  `output_config.effort=max`；不覆盖客户端已有 thinking、max_tokens 或 effort。
- Haiku main 缺少 thinking 时，只有手动思考与请求参数兼容才补
  `{"budget_tokens":31999,"type":"enabled","display":"updates"}`；`max_tokens` 缺失时
  补 `32000`，不主动添加 `output_config`。自动补齐的预算取
  `min(31999, max_tokens - 1)`，至少为 `1024`；输出上限不足时跳过思考注入，不扩大
  调用方的 `max_tokens`。例如 `max_tokens=4096` 补预算 `4095`，`max_tokens=512`
  保持无 thinking。调用方显式提供的预算、display 和其他参数保持原值。
- API 主模型请求显式设置 `thinking.type=disabled` 时，不追加 display、budget 或
  默认 effort，避免产生 disabled+display 或 Opus 5 disabled+max effort 冲突；
  已有 `output_config` 保留。后续由管理员显式开启的 disabled 兼容改写继续独立生效。
- Haiku 的 `tool_choice.type=any|tool` 与手动思考不兼容，必须保留工具策略并跳过
  默认思考注入；`auto|none` 继续按合法预算补齐。该限制不套用到支持强制工具的
  Opus 5 / Sonnet 5 adaptive 思考模式。
- 上述兼容修正只应用于 API 模式且精确命中当前 `main_models` 的请求；Claude Code
  原生路径、旧画像及既有 probe/title/aux 分类保持原行为。此处只保护默认字段补齐，
  不负责修复调用方已经提交的非法参数组合。
- thinking 字段顺序必须保持 Opus/Sonnet/Fable 5.1 为 `type,display`，Haiku 为
  `budget_tokens,type,display`；主请求顶层字段顺序继续保持抓包顺序。

Haiku 2.1.257 子画像契约：

- 只在模型 ID 包含 `haiku` 时分类；probe 为 `tools` 空、`max_tokens=1`、非流式。
- title 为 `tools` 空、`max_tokens=32000`，并命中结构化 title schema 或历史 title
  prompt marker。结构化分支还要求流式、`thinking.type=disabled`，且
  `output_config.format` 的任一嵌套对象同时声明唯一 required `title` 和
  `properties.title`。
- 为兼容已存在的 title 变体，历史 prompt marker 分支不额外强制 `stream=true`，schema
  检测也保留递归查找；这是已接受的兼容宽度，不能在缺少新抓包回归时擅自收窄。
- non-stream aux 为 `tools` 空、`max_tokens=1024`、非流式；其余 Haiku 请求归为 main。
- main 有 `diagnostics` 时使用完整 Haiku main beta；无 `diagnostics` 时省略
  `claude-code-20250219`；probe、title、non-stream aux 各使用画像中的独立窄 beta。

标题可选 beta 契约：

- 2.1.257/2.1.260 的标题基础窄画像之外，只保留客户端已携带的
  `server-side-fallback-2026-07-01`、`fallback-credit-2026-06-01`；按此顺序去重，
  插入 `cache-diagnosis-2026-04-07` 前。没有携带时不主动开启。
- token 按逗号拆分、去空白后精确匹配；旧日期、相似后缀和父模型的其他 beta 不合入。
- 两种客户端入口共用最终规范化。旧画像的可选列表为空；probe 不保留这些 token。

后台 UA/beta 契约：

- 2.1.257/2.1.260 使用 `EndpointHeaderProfile::ClaudeCode21257`；2.1.280 使用
  `ClaudeCode21280`，继承下表并追加后面的 280 规则。下表的 12 类
  路径来自 260 原始 flow；257 JSONL 可核对其中 10 类，stream/archive 不在该索引中。
- `{id}` 必须是非空单一路径段，后缀精确匹配；相似路径、未知子路径、额外尾斜杠
  不自动套用。旧画像使用 `Legacy`，保留既有行为。
- 两种客户端入口都在通用 header 处理后应用下表；“无”表示删除传入 beta。

| 路径 | User-Agent | anthropic-beta |
| --- | --- | --- |
| `/v1/code/sessions`、`/v1/code/sessions/{id}/bridge` | `claude-code/<version>` | 无 |
| `/v1/code/sessions/{id}/worker`，以及其 `/events`、`/events/stream`、`/internal-events`、`/heartbeat` | `claude-code/<version>` | 无 |
| `/v1/code/sessions/{id}/client/presence` | `axios/1.15.2` | 无 |
| `/v1/sessions/{id}`、`/v1/sessions/{id}/archive` | `claude-code/<version>` | `ccr-byoc-2025-07-29` |
| `/api/claude_code/notification/preferences` | `claude-cli/<version> (external, cli)` | `oauth-2025-04-20` |
| `/v1/ultrareview/quota` | `claude-cli/<version> (external, cli)` | 无 |

以上契约只覆盖 UA/beta，不代表 worker JWT、完整请求头顺序、响应或长连接代理已实现。

2.1.280 非遥测补充契约（本地与正式抓包对照）：

| 路径 | User-Agent | anthropic-beta / 专用请求头 |
| --- | --- | --- |
| `/api/frame/contract/latest` | `claude-cli/2.1.280 (external, cli)` | 精确 oauth；保留 `X-Frame-CP`、`X-Frame-Surface`、`X-Frame-Platform`、`X-Frame-Client-Version`、`X-Frame-Session-Id`，版本来自所选画像 |
| `/v1/mcp/{id}` | `claude-code/2.1.280 (cli)` | 无 beta；保留 `X-Mcp-Client-Session-Id`、`mcp-method` |
| `/api/organizations/{id}/model_selector/cc` | `claude-cli/2.1.280 (external, cli)` | 无 beta |
| `/api/oauth/organizations/{id}/marketplaces`、`plugins/list-plugins`、`skills/list-skills`、`skills/{id}/download` | 同上 | 无 beta |

- 新端点规则仍按非空路径段和精确后缀匹配，近似路径不放宽；旧版本 UA/beta 不套 280 规则。
- 原生 `/v1/messages` 的分类、工具耗时及 agent/prompt 关联头按下方「原生 Messages
  代理关联头透传」合同处理；其它端点不继承这些消息调用字段，API 请求不伪造工具耗时。
  Frame/MCP 新增专用头也只在对应端点放行。
- `/v1/mcp_servers` 的 280 capabilities 为 Base64 编码的
  `{"roots":{"listChanged":true},"elicitation":{}}`；旧画像仍为 `roots:{}`。访问策略独立，不自动放行 axios。
- HTTP/1 大小写必须检查实际 TCP 字节。`ordered_anthropic_headers` 给出顺序和拼写，业务
  forwarding/count_tokens 再通过 `http1_header_casing` 显式传给固定版本的 reqwest/hyper
  补丁；Content-Length 只指定名称拼写，长度由最终 body 自动生成。遥测 event_logging/eval
  不启用，默认请求行为不变；HTTP/2 仍使用规范要求的小写名字。
- 依赖补丁与来源见 `services/gateway/vendor/README.md`。升级不得仅修改 HeaderMap 或使用全局
  Title-Case 冒充精确混合大小写；克隆、重定向、代理及敏感头删除必须回归。

Bootstrap 保留客户端启动协议，按现有画像发送查询，沿通用 HTTP 转交上游模型菜单与正文。gzip 等编码和长度随原响应。旧的 `configured` 及 `hide_fable` 菜单改写已随迁移 17 退役。

`/api/hello` 边界契约：

- cc2api 必须在管理路由和鉴权 fallback 之前注册公开的 `GET/HEAD /api/hello`。
- GET 返回精确 JSON `{"message": "hello"}`；HEAD 返回相同 representation 的 `Content-Type` 和 `Content-Length: 20`，但 body 必须为空。
- 该端点是无状态连通性端点，不读取 gateway token，不选择账号，不占用 RPM/并发，不生成 telemetry，也不代理到上游。
- Claude Code `2.1.220` 的 hello 预检固定访问 `https://api.anthropic.com/api/hello`，不使用 `ANTHROPIC_BASE_URL`；模型请求才使用配置的 base URL。
- 因此当前不得为 new-api 添加同名本地响应、渠道选择或故障转移。只有后续版本抓包证明 hello 开始使用 `ANTHROPIC_BASE_URL` 时，才重新评估透传策略。
- session hello 代理探测的 UA 必须来自请求账号副本的有效版本画像：2.1.280 使用 `Bun/1.4.3`，
  2.1.260 与 2.1.257 使用 `Bun/1.4.1`，2.1.220 回滚画像继续使用 `Bun/1.4.0`。

Telemetry 契约：

- `env.version`、`env.version_base`、`env.build_time` 必须跟本次请求的有效版本画像一致；客户端模式下无法从原始 UA 匹配版本时使用配置的默认画像。
- `model`、`preNormalizedModel`、`betas` 应来自最终请求 profile。
- `2.1.260` 与 `2.1.280` 继续使用既有 `ClaudeCode2185` telemetry shape；只迁移 env、build time 和
  UA，不因版本号新建 shape。
- `tengu_api_query` / `tengu_api_success` 等 request 事件的 `betas` 使用最终 message
  profile；普通启动和内部事件使用独立的窄 base beta，允许继续包含
  `redact-thinking-2026-02-12`。message beta 去掉 redact 时，不能同步改写 telemetry
  base beta。
- 非 Opus 启动时，在模型解析前短暂出现默认 `claude-opus-5[1m]` telemetry 不代表 wire
  主模型变化；以最终 request 事件和 `/v1/messages` 为准。
- `flags=model` 只表示 CLI 使用了一次性 `--model` 覆盖，不是 Fable 协议字段；不要因为模型是 Fable 就无条件写入。

账号迁移契约：

- 启动迁移必须把已有账号 `canonical_env.version/version_base/build_time/node_version` 更新到当前默认画像。
- 启动迁移必须同时迁移旧默认 settings 组合：当 `settings.claude_code_version_profile` 仍是上一个默认 profile，且 `settings.allowed_claude_code_versions` 仍是对应旧默认范围时，必须把二者升级到当前默认画像。
- 显式回滚 profile 只能在管理员自定义过 `allowed_claude_code_versions` 时保留；否则旧默认 profile 会让远程老库继续发送旧 UA / env 画像。
- `allow_system_role_models` 默认包含 `claude-fable-5-1`；一次性迁移必须按逗号列表精确
  去重后追加，并保留管理员自定义模型。
- 历史 bootstrap 选项由迁移 17 清除，启动返回上游菜单。
- 不迁移 `allow_1m_models`、`rewrite_disabled_thinking_models` 或
  `intercept_assistant_prefill_models`。
- 远程部署后必须查 DB 版本分布，不能只依赖日志判断。

流式超时诊断契约：

- `stable_upstream_stream` 必须接收脱敏后的 upstream request ID，优先取 `request-id`，
  再取 `x-request-id`；超过 128 字符或包含非 `[A-Za-z0-9_.-]` 字符时只记录短 SHA256。
- `chunk_count=0` 超时记录 `upstream_first_byte_timeout`，错误文本为
  `upstream first byte timeout`；已收到真实 chunk 后超时记录
  `upstream_stream_idle_timeout`，错误文本为 `upstream stream idle timeout`。
- 两类日志都记录 account、upstream request ID、`wait_ms`、`chunk_count` 和
  `max_gap_ms`，不得记录请求正文、Authorization、Cookie 或账号邮箱。
- keepalive 只能在 `first_chunk_seen=true` 后注入，不能用伪造 SSE 掩盖上游首字节卡死，
  也不能重置真实上游 chunk 的静默超时。

