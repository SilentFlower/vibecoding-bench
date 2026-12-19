---
applies_to: [services/gateway/src/service/version_profile.rs, services/gateway/src/service/rewriter.rs]
triggers: [画像升级测试, CCH测试, profile Common Mistakes]
---

# Claude Code 版本画像升级校验、测试与反模式

> 承接 [claude-code-profile-upgrade.md](./claude-code-profile-upgrade.md) 的验证矩阵、案例与必需测试。

### 4. Validation & Error Matrix

| 条件 | 期望 |
|------|------|
| 新版本抓包 CCH 不命中旧 seed | 先尝试输入规范化差异；只有多组样本都不命中时再逆向 seed |
| 用户／工具／metadata 的 CCH 出现在 billing 之前 | 保持示例原文，只更新根级受管理 billing；刷新使用相同定位规则 |
| 唯一 billing 包含附加归因键或字段变序 | 保留字段与顺序，正常重置、封口及刷新独立 CCH 字段 |
| billing／CCH 缺失、非法、重复或编码无法可靠定位 | CCH 处理保持输入，不全文回退；其它既有 body 改写及缓存规则独立执行 |
| `cc_version` 主请求按第一个 text block 计算不命中 | 检查首条 user message 是否有多个 text block；按最后一个 text block 复算 |
| `cc_version` 在线程续轮按当前 text 复算不命中 | 检查 `thread.previous_message_id`；存在时校验三位小写十六进制形状、同 run 稳定性，并在网关改写时保留入站后缀 |
| Fable 带 `[1m]` 时 beta 顺序与抓包不同 | 先按目标版本抓包判断是否应有 `context-1m-2025-08-07`；若应有，再整理到 `oauth` 后面 |
| 2.1.257 Fable 5.1 CCH 不命中 | 确认清空 `model`、删除 `max_tokens`，但保留 top-level `fallbacks="default"` |
| 2.1.257 Fable 5 CCH 不命中 | 确认 fallback 是字符串 `"default"`、beta 使用 `server-side-fallback-2026-07-01`，并保留 fallback 参与 CCH |
| 2.1.260 Fable 5.1 CCH 不命中 | 保留 `fallbacks="default"`；不得沿用旧的“所有模型删除 fallback”裁剪 |
| 2.1.280 Opus/Fable CCH 不命中 | seed 保持不变；除顶层 model/max_tokens 外，检查 advisor 工具或 fallback 对象里的字符串 model 是否也清空 |
| Fable 5.1 被套用 Fable 5 fallback/beta | 检查 `RequestProfile::fable_model` 是否按精确模型 ID 命中，不能使用 family 前缀选择 wire 画像 |
| 2.1.260 主请求缺少 thinking display 且参数兼容 | 按精确模型补 display；Haiku 缺省输出上限时使用 `budget_tokens=31999` 和 `type=enabled` |
| 2.1.280 Opus 5.5 缺少主模型参数 | 补 128000、adaptive/display updates、max effort；显式强制工具调用保持原样交给上游校验 |
| `/v1/messages/count_tokens` 请求包含 `fallbacks` | 保留 token-counting 画像；不得加入 `server-side-fallback` 或 `fallback-credit` |
| API Haiku 缺少 thinking，max_tokens=4096 / 512 | 分别补预算 `4095` / 跳过注入，输出上限保持不变 |
| API 主模型显式 thinking.type=disabled | 不补 display、budget 或默认 effort，调用方原有配置保持不变 |
| API Haiku 指定 tool_choice=any/tool 且未开启 thinking | 保留强制工具策略，不能自动开启 enabled thinking；Opus/Sonnet adaptive 不受此限制 |
| 未观察 Haiku main 命中 2.1.260 Haiku beta | 新画像存在精确 `main_models` 时检查 `RequestProfile::main_model(model_id)`；未命中则回退版本级通用 beta |
| message beta 更新后普通 telemetry 丢失 redact | 将 base beta 与最终 message beta 分开维护，request 事件显式覆盖 |
| Haiku title 分类出现历史变体 | 保留结构化 schema 和旧 prompt marker 两条路径；没有新抓包证据时不收窄旧兼容分支 |
| 257/260 标题携带合法 fallback token | 仅保留已携带白名单 token，按抓包顺序放在 cache-diagnosis 前 |
| 标题未携带 fallback 或只有相似未知 token | 输出基础窄 beta，不主动开启 fallback |
| 已知 worker/presence/quota 路径携带主模型 beta | 输出端点专用 UA，删除 anthropic-beta |
| 未知后台子路径或旧版本画像 | 保留既有处理，不能用宽泛前缀匹配扩大修正范围 |
| 原生 280 Sonnet 4.5 未传 message-threads beta，即使正文有 thread | 不主动补 token；显式传入则保留并去重 |
| HTTP/1 casing 名称含空格、CRLF 或为空 | `from_names` 返回 InvalidHeaderName；reqwest 的 build/send 返回 builder 错误，不发起网络请求 |
| 重定向跨地址，敏感头按原策略删除 | casing 映射不能恢复 Authorization；其余保留头继续使用指定拼写 |
| 请求未显式启用 casing，或使用 HTTP/2 | 保持原网络栈的规范化行为，不能让前一个请求的选项泄漏到后续请求 |
| 上游返回 200 headers 后一直无 SSE body | 等待历史 upstream idle timeout；记录 `upstream_first_byte_timeout`，不要提前注入 keepalive |
| 已收到 SSE chunk 后长时间静默 | 记录 `upstream_stream_idle_timeout`；keepalive 可维持下游连接，但不得重置上游 idle timeout |
| bootstrap response 有 gzip | 保留上游编码、长度和响应字节 |
| 未携带 token 请求 `GET/HEAD /api/hello` | 返回 200；HEAD body 为空且 `Content-Length=20` |
| 未携带 token 请求其他 fallback 路径 | 保持原 gateway token 鉴权，不得因 hello 公开而放宽 |
| 讨论让 new-api 透传 hello | 先用目标版本探针验证是否使用 `ANTHROPIC_BASE_URL`；固定官方域名时不新增路由 |
| 老库保留旧默认 `claude_code_version_profile` | 若 `allowed_claude_code_versions` 也是旧默认范围，迁移 profile 和 allowed range 到当前默认；若 allowed range 是管理员自定义值，则保留显式回滚 |
| 远程部署后账号仍是旧版本 | 检查迁移是否执行；直接查 volume 内 SQLite/Postgres 的 `canonical_env` |
| 抓包分析需要保存到仓库 | 禁止提交完整 `http_capture.jsonl`、token、Cookie、Authorization、邮箱、完整 prompt/响应正文 |

### 5. Good/Base/Bad Cases

**Good**：升级版本前先收集 baseline 和目标版本的 Opus/Fable/Haiku 抓包，离线复算 `cc_version` 与 CCH，确认 beta 顺序，再改 profile 和测试。

**Good**：普通正文里的 `cch=00000` 作为真实内容参与哈希并保持原文；billing 内唯一 CCH 单独占位并回填。
**Base**：重复 billing 没有唯一目标时保持 CCH 输入，不擅自合并 system 块。
**Bad**：搜索全文首个 `cch=00000` 或任意五位 CCH。应改为定位唯一受管理 billing，附加归因键仍保留。

**Good**：Fable 5 与 Fable 5.1 使用两个精确子画像，只在共享周配额判断中把已知 ID 和
`[suffix]` 形式归到 `seven_day_fable`。

**Good**：Haiku probe/title/non-stream aux 继续使用已验证的请求类型分类；Haiku main 在
新画像中只有精确模型 ID 命中时才使用新 beta，未知 Haiku 回退版本级通用画像。

**Good**：抓包分析同时核对 raw flow 与 JSONL/index；结构化索引完整不等于没有未完成的
零正文 message 或后台长连接尝试。

**Good**：标题可选 token 的三种已观察组合由脱敏 fixture 固定预期；后台端点同时断言
UA 和 beta，覆盖两种入口及无 beta 的删除行为。

**Good**：原生 Sonnet 4.5 请求带 `message-threads-2026-08-12` 时保留，未带时省略；
不根据正文 `thread` 或猜测的 feature flag 补齐。API 生成模式继续使用默认 beta。

**Base**：HTTP/1 业务请求把有序头名和 `Content-Length` 传给 `http1_header_casing`，
再按同一列表设置头值；`Content-Length` 的值由发送库计算，测试读取原始 TCP 字节。

**Bad → Correct**：仅调用 `.header("User-Agent", value)` 并断言 HeaderMap，不能证明
实际发送大小写；应同时启用请求级 casing，并断言线上编码中的 `User-Agent` 大写和
`anthropic-beta` 小写。不要用全局 Title-Case 覆盖所有头名。

**Base**：只升级一个 patch 版本，也必须至少验证 `/v1/messages` header、body keys、billing header、bootstrap 和 telemetry metadata 是否变化。

**Bad**：只把 `DEFAULT_CLAUDE_CODE_VERSION` 改成新版本，未同步 `User-Agent`、账号迁移、CCH 输入 profile 和 beta 顺序。

**Bad**：只迁移 `allowed_claude_code_versions`，但没有把旧默认 `claude_code_version_profile` 迁到新默认，导致启动时继续按旧 profile 刷账号 env。

**Bad**：看到 Fable 抓包里有 `flags=model`，就把它硬编码成所有 Fable telemetry 字段。

**Bad**：把 `context-1m-2025-08-07` 放进 Fable 必需 beta，导致无 1M 设置时也开启 1M beta。

**Bad**：用 `/v1/messages` 前缀匹配动态 fallback beta，导致 count_tokens 请求继承消息生成专用 token。

**Bad**：为了消除理论误判，在没有覆盖历史 title 变体的抓包和测试时收窄 Haiku 兼容
marker，导致原有标题生成请求落回通用 beta。

**Bad**：看到模型 ID 包含 `haiku` 就给所有 Haiku main 套用最新 beta，导致未观察模型
获得新 beta，却没有对应的 thinking、body 和 CCH 子画像。

**Bad**：把 200 response headers 当成流已成功；没有首个 SSE chunk 时仍可能在客户端
watchdog 前后报 `No response from API`。

**Bad**：因为模型请求链路是 `Claude Code -> new-api -> cc2api`，就假设 hello 也会使用同一 base URL，并在 new-api 中臆造渠道路由。

### 6. Tests Required

- `cch_initial_seal_preserves_user_placeholder_before_billing`、
  `cch_retry_refresh_preserves_user_hex_before_billing` 与
  `cch_placeholder_reset_preserves_system_document_and_reminder` 覆盖三处污染。
- `cch_billing_location_matches_independent_reference_and_exact_bytes` 使用合成夹具
  `cch-billing-location.json` 的独立 XXH64 期望断言五位值之外字节不变；
  `cch_billing_extra_fields_and_field_order_preserve_existing_compatibility` 覆盖附加字段与变序，
  相关回归另覆盖 API／CC、特殊路径、非法／重复目标、转义与缓存前置跳过条件。
- 280 非遥测请求头：messages 的 request-class/tool-duration 和代理关联头仅在精确 messages
  路径透传；Frame/MCP 专用头、后台 UA/beta、近似路径排除、旧版本 capabilities 均有正反例。
- Sonnet 4.5：客户端带/不带 token、重复 token、正文有/无 thread、API 默认值，以及
  分别断言 Fast Mode 授权和 1M 申请透传；不得把 API 默认画像测试当作原生客户端透传测试。
- `http1_header_casing_test` 与网关实际发送回归：混合大小写、相对顺序、自动长度、
  clone/转换、重定向删除敏感头、HTTP 代理、非法名字和未启用请求的隔离；遥测路径保持原发送行为。

- API 参数组合回归必须通过真实 `rewrite_body` 入口并指定精确模型 ID，不能只用
  空请求或只断言字段存在：
  - Haiku 输出上限覆盖 `512/1024/1025/2048/4096/8192/32000/64000` 和缺省，
    自动预算满足 `1024 <= budget_tokens < max_tokens`，显式预算和 display 保留。
  - Haiku、Opus 5、Sonnet 5 的 disabled 不增加任何 thinking 子字段或默认 effort；
    覆盖调用方已有 effort 的保留行为。
  - Haiku 的 `auto/none/any/tool` 分别组合 thinking 缺省和 disabled；Opus/Sonnet
    adaptive 强制工具继续可用；2.1.257 API 及 2.1.260 原生 Claude Code 参数不变。
- `cargo fmt --check`
- `cargo test`
- `cargo test cch`
- 定向测试：
  - `cc_version_suffix_uses_string_indices`
  - `cc_version_suffix_source_uses_last_user_text_block`
  - `fable_messages_headers_use_fallback_beta_without_context_1m`
  - `fable_context_1m_beta_keeps_claude_code_order_when_allowed`
  - 2.1.260 Opus/Sonnet/Fable 5.1 使用 64000、adaptive display updates 和各自精确
    beta；Haiku 使用 32000、budget 31999、enabled display updates 且无 output_config
  - 2.1.260 Fable 5.1 使用 `fallbacks="default"`、per-turn beta，2.1.220 不识别该画像
  - 2.1.280 仅精确 `/v1/messages` 在非 null fallback 时动态加入 fallback beta；
    `/v1/messages/count_tokens` 带 fallback 时仍不包含两项 fallback token
  - 2.1.257 CCH 对 Fable 5 与 Fable 5.1 保留 top-level fallback，对其他模型删除
    fallback；2.1.260 对 Fable 5.1 保留 fallback
  - Haiku probe、结构化/旧 marker title、main 有无 diagnostics、non-stream aux 的 beta
    分类；保留兼容宽度的反例必须有回归断言；另需断言未观察 Haiku main 在存在精确
    `main_models` 的新画像中回退版本级通用 beta
  - `claude-code-2.1.260-header-compat.json`：标题基础/credit/server-side+credit 三种变体，
    重复、乱序、未知 token；257/260 两种入口一致，旧画像和 probe 保持窄集合
  - 后台 12 类路径逐项核对 UA/beta，传入主模型 beta 不得污染无 beta 端点；
    相似未知路径、空 session、尾斜杠和旧画像保持既有行为
  - Fable 5/5.1 与 `[suffix]` 命中 `seven_day_fable`，相似 preview 模型不命中
  - system-role 默认迁移沿其原规则，三个明确不迁移列表保持原值
  - 首字节 timeout、首 chunk 后 idle timeout、首 chunk 前无 keepalive、request ID 脱敏
  - bootstrap gzip 原样透传与退役设置过滤
  - assembled Router 中无 token 的 GET/HEAD hello 返回 200，HEAD body 为空且长度为 20，其他 fallback 路径仍返回 401
  - telemetry 中 base beta 与 request beta 分离，Fable `betas`、`model` 正确，且不无条件
    写 `flags=model`
  - TokenTester 按账号选中画像生成 2.1.260、2.1.257、2.1.220 和旧回滚 profile 的 UA、
    Stainless package/runtime 和 beta
  - 旧默认 `claude_code_version_profile` + 旧默认 `allowed_claude_code_versions` 会升级到当前默认
  - 自定义 `allowed_claude_code_versions` 下的旧 profile 作为显式回滚保留
- 抓包回归：
  - 169 baseline CCH 命中旧完整 body 规则。
  - 172 Opus CCH 命中 `model + max_tokens` 排除规则。
  - 172 Fable CCH 命中 `model + max_tokens + fallbacks` 排除规则。
  - 257 Opus、Fable 5、Fable 5.1、Haiku 样本的 `cc_version` 与 CCH 全量命中；两个
    Fable 精确模型的 `fallbacks="default"` 都保留参与 hash。
  - 260 Opus、Sonnet、Fable 5.1、Haiku 共 117 条 billing 样本的 `cc_version` 与 CCH
    全量命中；删除 Fable 5.1 fallback 的错误算法必须全量不命中该模型样本。
  - 280 Opus 5.5、Sonnet 5、Fable 5.1、Haiku、Opus 4.8、Sonnet 4.5 的 billing 样本
    全量命中“相同 seed + 所有精确字符串 model 清空 + 顶层 max_tokens 删除 + fallback 保留”规则；
    初始请求的 `cc_version` 确定性复算命中，线程续轮后缀符合三位小写十六进制形状并在同一
    run 内保持一致。
- Fable `[1m]` 抓包 beta 是否包含 `context-1m-2025-08-07`、以及包含时的顺序，与目标版本代码输出完全一致。
- 远程部署验收：
  - `docker compose pull` 后必须 `up -d --force-recreate`。
  - `curl http://127.0.0.1:<port>/` 返回 200。
  - DB 中 `accounts.canonical_env.version/version_base/build_time` 分布全部为目标默认值。

### 7. Wrong vs Correct

#### Wrong: 标题精确画像始终删除全部客户端可选 beta

```text
标题携带 fallback-credit-2026-06-01 -> 仅输出固定基础 beta
```

#### Correct: 标题基础画像加版本化的已携带白名单

```text
标题携带 fallback-credit-2026-06-01 -> 基础 beta + credit（放在 cache-diagnosis 前）
标题未携带可选 token -> 基础 beta
```

#### Wrong: `cc_version` 固定取第一个 text block

```rust
for item in arr {
    if let Some(text) = item.get("text").and_then(|t| t.as_str()) {
        return text.to_string();
    }
}
```

这样会取到 Claude Code 注入的环境上下文 block，主请求后缀会和抓包不一致。

#### Correct: 对多 text block 取最后一个 prompt block

```rust
if let Some(text) = arr
    .iter()
    .rev()
    .find_map(|item| item.get("text").and_then(|t| t.as_str()))
{
    return text.to_string();
}
```

#### Wrong: 把客户端 1M beta 追加到末尾

```text
claude-code-20250219,oauth-2025-04-20,...,cache-diagnosis-2026-04-07,context-1m-2025-08-07
```

#### Correct: 按抓包把 1M beta 放到 oauth 后

```text
claude-code-20250219,oauth-2025-04-20,context-1m-2025-08-07,interleaved-thinking-2025-05-14,...
```

#### Wrong: 用 Fable family 前缀选择 wire 画像

```rust
if model.starts_with("claude-fable-") {
    apply_fable_5_profile(body);
}
```

这会把 `claude-fable-5-1` 错写成 Fable 5 的 fallback、beta 和 CCH 输入。

#### Correct: 版本画像内按精确模型 ID 查找

```rust
if let Some(fable) = request_profile.fable_model(model) {
    apply_fable_profile(body, fable);
}
```

family 判断只用于已确认共享的 `seven_day_fable` 配额；wire profile 仍由精确 ID 决定。

#### Wrong: Haiku main 只按 family 选择最新 beta

```rust
if model_id.contains("haiku") {
    return request_profile.haiku_main_beta_tokens;
}
```

这会让未抓包的 Haiku 模型获得最新 beta，但其它主请求字段仍走通用画像。

#### Correct: 新画像的 Haiku main 先精确命中

```rust
if let Some(main) = request_profile.main_model(model_id) {
    return main.message_beta_tokens;
}
return request_profile.message_beta_tokens;
```

probe、title 和 non-stream aux 继续走各自已验证的独立窄画像；旧画像没有精确主模型表时
保留历史兼容行为。

#### Wrong: 假设 hello 跟随模型 base URL

```text
Claude Code -> ANTHROPIC_BASE_URL -> new-api -> /api/hello 渠道选择
```

#### Correct: 先按目标版本验证真实请求边界

```text
Claude Code 2.1.220 hello -> https://api.anthropic.com/api/hello
Claude Code 2.1.220 messages -> ANTHROPIC_BASE_URL -> new-api -> cc2api
```

---


## Common Mistakes

| 反模式 | 现象 | 怎么改 |
|--------|------|--------|
| 只改版本常量 | 请求 UA、账号 env、telemetry 或 access policy 仍停旧版本 | 搜索旧版本号并逐处确认 |
| 只看 CCH 不看 `cc_version` | CCH 命中但 billing header 后缀不真实 | 对每条主请求复算 suffix |
| 重新序列化 body 再算 CCH | 字段顺序或转义变化导致 hash 偏移 | 在最终 body 字节上做 top-level 裁剪 |
| Fable beta 无条件注入 1M | 未申请 1M 的客户端也带 `context-1m` | 由客户端申请 1M |
| 只迁移 allowed range | 老库仍读取旧 `claude_code_version_profile`，账号 env 被刷新回旧版本 | 旧默认 profile setting 和旧默认 allowed range 必须成对迁移 |
| 部署后只看容器 Up | 账号仍可能停旧 `canonical_env` | 查 DB 版本分布 |

---

