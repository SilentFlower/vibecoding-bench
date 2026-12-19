---
applies_to: [services/gateway/src/service/request_body_codec.rs, services/gateway/src/service/response_body_codec.rs, services/gateway/src/service/gateway.rs]
triggers: [压缩请求编解码, SSE有界解码, 通用HTTP边界, 后台状态分类]
---

# 压缩编解码、SSE 观察与通用 HTTP 边界

## Scenario: Gateway 压缩请求编解码

### 1. Scope / Trigger

- Trigger：修改通用 Gateway／count_tokens 入站读体、Content-Encoding、请求正文改写与发送、signature／认证／换号重试时适用。
- 通用转发包含 Messages、event_logging 及既有其它 JSON／非 JSON 路径；不据编码新增端点、放宽 v3 路径许可或改变各端点正文校验。响应编解码与保活沿用独立链路。

### 2. Signatures

- 请求专用模块：`service/request_body_codec.rs`；`INGRESS_BODY_LIMIT: usize = 100 * 1024 * 1024`。
- AGY 接收内部请求信封的 HTTP 接口和监督器标准输入均允许 128 MiB，包含路由元数据与换行。CC V2 的 `/internal/tui-v2/prepare` 与 `tui_source.py` 入站 Messages 正文同步对齐到 100 MiB（`INGRESS_BODY_LIMIT`），CLI 组装后的出站请求正文（分段交付、签名修复、采集尾帧与回环 `/v1/messages`）允许 128 MiB（`OUTBOUND_BODY_LIMIT`）。公共 Messages 正文独立按 100 MiB 计量。TUI 响应、工具声明与诊断沿各自预算（10 MiB）读取。
- `RequestBodyEncoding` 实现 Clone／Default；`from_headers(&HeaderMap) -> Result<Self, RequestBodyCodecError>`、`is_encoded(&self) -> bool`、`content_encoding(&self) -> Option<String>`。
- async `decode(&self, body: Bytes) -> Result<Bytes, RequestBodyCodecError>`；async `encode<'a>(&self, body: &'a [u8]) -> Result<Cow<'a, [u8]>, RequestBodyCodecError>`。
- `RequestBodyCodecError` 为无字段分类：`InvalidEncoding`／`UnsupportedEncoding`／`TooLarge`／`InvalidBody`／`Internal`；Gateway 的 `request_body_codec_error_response` 映射为 Anthropic error object。
- 普通 `forward_request`、`forward_count_tokens_request` 与 `maybe_retry_signature_error` 接收同一冻结的 `&RequestBodyEncoding`；`request_headers_for_encoding(&HashMap<String, String>, &RequestBodyEncoding) -> HashMap<String, String>` 清理出站传输头。没有新 setting、环境变量、依赖、数据库或 bridge 字段。

### 3. Contracts

- Router API token 鉴权、count_tokens POST 检查和 Gateway 原始 UA 准入／画像快照保持既有优先级；编码解析和解码必须先于正文策略、账号选择、slot／RPM、Session 池和 Hello。
- 编码源是原始 `HeaderMap::get_all(Content-Encoding)`，不使用有损的 `extract_headers` 结果。按字段顺序及逗号列表收集，仅去 SP／HTAB，完整 ASCII token 大小写无关；容忍空项／identity，累计最多 32 个列表片段、4 个实际编码层。先验证完整声明，再逆序解码；出站省略空项／identity、小写化并保留有效顺序和 x-gzip 别名。
- 支持 gzip／x-gzip、zlib／raw-deflate 兼容、标准 br、zstd。原始字节及每层解码结果各不超过 100 MiB；标准 br 不接 large-window 扩展，zstd 首次读取前设 `window_log_max(24)`，后续 frame 同样受 16 MiB 窗口限制。窗口和输出上限不是总内存或可取消 CPU 时限。
- gzip 必须完整校验所有 member 的 CRC／ISIZE；deflate 必须 StreamEnd 且耗尽输入，zlib 格式失败才尝试严格 raw，超限不回退；br 必须严格结束且耗尽输入；zstd 支持完整多 frame／skippable frame。恰好上限仍读取并验证结尾，不能只取第一 member、宽松 EOF 或前 100 MiB。请求不复用宽松响应 helper。
- 解码后的原始逻辑字节用于客户端识别、策略、真实 Session、调度和缓存。现有身份、根键清理、池映射、有限 Session 头对齐及最终 CCH 的顺序保持；count_tokens 仍严格验证 JSON object／model，通用非 JSON 继续按原规则处理，不新增全局 schema 校验。
- 实际 codec 工作进入 blocking worker；无有效编码的 decode 保留原 Bytes，encode 借用原字节，不嗅探 magic、不根据 Accept-Encoding、UA 或画像版本主动压缩。无编码读体／非法 JSON 的原状态及错误形状保留。
- CCH 完成后，每次真正发送前按有效链正序重编码。gzip 容器可以重建，deflate 统一标准 zlib；不承诺原压缩字节、member 数量或容器参数相同。编码结果容许容器膨胀超过入站 100 MiB 读取上限，所有 encoder 完整成功后才提交。
- 出站头副本移除 Content-Length／Transfer-Encoding／Content-Encoding 的全部大小写变体，再写入唯一规范 Content-Encoding；无编码不写该头。长度由现有 transport 依据最终 bytes 自动生成，保留既有 HTTP/1 头名机制和画像顺序，不用未经抓包的新版头序替换。
- 诊断、日志、usage、缓存与 signature repair 持续使用逻辑正文；冻结编码链贯穿首次、401、signature 各阶段及换号发送，每次编码当前正文，不能复用首包压缩体。缓存不按压缩容器分裂，不新增上游 400／415 后改明文的回退重试。
- 入站拒绝没有账号相关副作用或上游请求。发送阶段本地编码失败只保证本次业务请求不提交，不回滚此前已有 admission／Hello。PreparedRequest 与 v3 sender 继续传最终原始 bytes，既有 origin／路径许可及内部接收上限不变。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 无编码／合理空列表／identity；仅 Accept-Encoding | 保留原业务及读体路径，不推断或新增压缩 |
| 已支持编码、重复头、有序叠加 | 解码后执行业务，按同一有效链发送 |
| 非法 token／不可转字符串／超过 32 片段 | 400 `invalid_request_error` |
| 未知合法编码／超过 4 个实际层 | 415 `invalid_request_error` |
| 损坏、截断、尾随内容、超支持窗口或扩展 | 400 `invalid_request_error`，不使用部分解码结果 |
| 压缩原字节或任一层结果超过 100 MiB | 413 `invalid_request_error`，先于账号副作用 |
| worker／本地编码异常 | 500 `api_error`，本次业务请求不提交 |
| 合法编码的非 JSON | 通用转发沿用原字节语义，count_tokens 保留原严格拒绝 |
| 上游返回 415 | 沿用原上游错误，不增加明文回退发送 |

错误体不回显原始编码值、正文、凭据或库内部错误；不靠不稳定库错误字符串细分窗口失败。

### 5. Scenarios and Examples

- 正常：入站 `Content-Encoding: gzip, br`，先 br 再 gzip 解码，完成身份与 CCH 后先 gzip 再 br 编码；最终长度对应双层压缩字节。
- 边界：raw-deflate 入站在 100 MiB 内，改写后按标准 zlib 包装略超 100 MiB，仍发送并使用实际长度；空项／identity 不增加压缩层。
- 错误：在 signature 修复前压缩 `final_body`，随后 JSON 修复失效；或重建头丢掉 Content-Encoding 后继续发旧压缩体。
- 正确：业务始终处理逻辑正文，在每次网络提交边界单独生成匹配的 wire body 和头；真实上游编码支持由响应决定，不用本地合成成功冒充真实推理。

### 6. Tests Required

- `request_body_codec::tests`：完整 token／多值／32 片段与 4 层边界、无编码存储保留、各 codec 与链顺序、raw 转标准 zlib、截断／尾随、每段校验、多 member／frame、窗口、原字节及各层精确大小、实际编码膨胀。
- `gateway_compressed_request_messages_match_plaintext`、`gateway_compressed_request_other_endpoints_match_plaintext`：实际 Gateway 比较 CC／API、stream 三态、过滤开关、各入口和编码的最终逻辑字节、身份／Session／CCH；通用二进制路径为合成样例。
- `gateway_compressed_request_rejections_have_no_account_side_effects`、`gateway_compressed_request_read_errors_and_count_json_boundaries`、`gateway_compressed_request_router_authentication_precedes_decoding`：实际入口错误状态／形状、零账号副作用及上游请求、鉴权／方法优先级和原无编码行为。
- `gateway_compressed_request_tcp_headers_and_near_limit`：真实 TCP 验证唯一 CE／CL、无旧 TE、实际 wire 长度与近上限膨胀；不以内部 Map 断言代替线上字节。
- `gateway_compressed_request_auth_and_account_retries`、`gateway_compressed_request_signature_stages_reencode_current_body`、`gateway_compressed_request_does_not_retry_unsupported_upstream_encoding`：401 双入口、429 换号、两阶段修复的本次正文及 CCH、不新增编码回退。
- `gateway_compressed_request_cache_and_local_intercepts_are_equivalent`：不同编码共用逻辑缓存、cache hit 无 attempt、本地 prefill／warmup／classifier 等价且不多发包。
- Rust 格式／全量／CCH 与差异检查通过；复用既有 transport 原始字节／证书／主机名回归。新增测试只证明本地合成 Gateway／TCP 与既有 transport 合同，不宣称新原生抓包、生产 v3 或真实账号推理验证。


## Scenario: 响应观察的 SSE 与有界解码

### 1. Scope / Trigger

- Trigger：修改 `UsageCapture`、`ResponseBodyDecoder`、SSE 用量解析、压缩响应观察或诊断摘要时适用。
- 观察器不改变客户端收到的响应字节、响应头和重试；已完成诊断可按下方 v3 合同回灌健康与首输出延迟。

### 2. Signatures

```rust
UsageCapture::observe(&mut self, bytes: &[u8])
UsageCapture::configure_codings(&mut self, codings: &[String])
UsageCapture::observation(self, complete: bool) -> MessageObservation
ResponseBodyDecoder<W>::configure(&mut self, codings: &[String])
ResponseBodyDecoder<W>::finish(&mut self) -> Result<(), ResponseDecodeError>
```

### 3. Contracts

- SSE 识别前的空格、制表、CR、LF 逐行消费，不把任意长度的初始空白存入单行缓冲；JSON 观察仍按原始字节总长执行 `USAGE_BUFFER_LIMIT`。
- 初始空白后的首个非空白字节决定 SSE／JSON；JSON 前出现非 JSON 空白或控制字节时标记 `invalid_payload`，不把正文强行当作合法 JSON。
- SSE 的单行和组合事件仍各受 `USAGE_BUFFER_LIMIT` 限制；事件只有在空行派发，多 `data:` 行按 LF 拼接。压缩链先增量解码，再使用同一解析器，不因压缩率改变完整性结论。
- 编码层、CRC、尾随字节、窗口和结束帧必须完整验证；观察失败只标记 `partial`／`observation_error`，不得把缺失数据记成精确零用量，也不得阻断响应转发。

### 4. Validation & Error Matrix

| 条件 | 结果 |
|---|---|
| 初始大量空行后为合法 SSE | 明文、gzip、br、zstd 与不同分块得到相同 usage，`partial=false` |
| 初始空白后 JSON 总字节超过上限 | `sampling_limit`，不解析部分 JSON |
| JSON 前出现非法控制字节 | `invalid_payload`，不宣称完整用量 |
| SSE 单行／事件超过上限 | 丢弃当前行／事件，后续事件仍可观察，最终标记 `partial` |
| 压缩流截断、校验失败或缺结束帧 | 保留已观察摘要并标记部分，响应原字节继续透传 |

### 5. Scenarios and Examples

- 正常：首帧前有较长合法空行，明文与压缩响应都能观察到 `input_tokens`、`output_tokens` 和 `message_stop`。
- 边界：超大事件之后仍有合法事件，超大事件不污染后续事件，但整次观察保留部分标记。
- 错误用法：把初始空白全部放进 JSON 缓冲，导致明文触发上限而 gzip 因压缩率较小正常。
- 正确处理：初始空白按 SSE 行消费，JSON 另计原始字节预算，所有编码共享同一完整性状态机。

### 6. Tests Required

- `long_initial_blank_lines_preserve_usage_across_codings_and_chunks`：LF／CRLF／CR、是否有 `event:`、明文及所有支持编码、1 字节／中等／整包分块，断言 tokens、`partial` 和错误均一致。
- `initial_whitespace_preserves_json_limit_and_validation`：恰好上限、超过上限、非法控制前缀及全空白响应，断言不使用部分 JSON。
- 响应解码器继续覆盖多 member／frame、截断、尾随和窗口边界；完整 `cargo test -- --test-threads=4`、`cargo fmt --check` 与 `git diff --check` 必须通过。



## Scenario: Claude 生成和通用 HTTP 的边界

### 1. Scope / Trigger

覆盖 Messages 后端选择、客户端探针、启动接口、额度和通用 SSE。首次匿名 Hello 探测随旧 Claude 生成器退役。

### 2. Signatures

- 生成入口为 `POST /v1/messages`。Claude 账号使用 V1/V2。Gemini 模型沿 AGY 路由。
- `POST /v1/messages/count_tokens` 使用专用计数处理。公开 `GET/HEAD /api/hello` 是本地健康检查。启动协议 `GET /api/claude_cli/bootstrap` 使用现有客户端画像发送。
- 通用 HTTP 使用 `proxy_client_pool_enabled`。通用 SSE 使用 `stream_keepalive_enabled`、`stream_keepalive_interval_secs`、`stream_upstream_idle_timeout_secs`。

### 3. Contracts

- 完成入口鉴权和通用会话政策检查后，`GatewayService::preprocess_claude_messages` 按入口输入和全局设置处理 Claude Messages。标题、Suggestion、Haiku、后台状态分类、Auto Mode 两阶段与 assistant prefill 的本地决定独立于账号内核。入口返回本地响应时尚未创建调度请求、选号或准备运行时。真实工具结果、进度查询和压缩轮沿既有会话归属。
- 前置命中写入请求的策略名与动作。同输入、同设置由同一逻辑处理。本地结果为 `local_policy`，透传为 `passthrough`。实际上游证据仍从发送尝试读取。
- OAuth、模型列表、遥测和其它现有 HTTP 业务使用原授权和连接池规则。Bootstrap 的上游菜单、查询与正文编码沿原路径透传。独立的非流探针缓存和 429 正文捕获键退役。实际 429、准入等待、重试、额度和用量继续由转发及诊断记录。
- 通用 HTTP 的可配置流控制作用于响应类型 `text/event-stream`。首个上游分块到达后才可插入心跳。压缩和固定长度响应保留原表示。原生 Messages 分别沿 V1/V2 发送路径。

### 4. Validation & Error Matrix

| 调用 | 结果 |
| --- | --- |
| 已识别且配置本地处理的 V1/V2 辅助请求 | 相同本地响应，零选号、零 sender 准备、零模型发送 |
| 设置透传的真实判定 | 按所选账号内核处理。返回原生真实回复或实际准入错误 |
| 旧生成路径或非规范 Messages 路径 | 网关拒绝，零旧生成发送 |
| Bootstrap gzip 响应 | 原上游字节及编码、长度头 |
| 公开 Hello GET/HEAD | 本地 200，HEAD 正文为空 |

### 5. Scenarios and Examples

- 正常。客户端启动查询的模型菜单来自其账号上游。该账号能够用 V1 或 V2 处理后续模型请求。
- 向旧路径提交 Messages 批处理会被拒绝。使用精确 Messages 与受支持的原生后端发起生成。

### 6. Tests Required

- `claude_kernels_share_preprocessing_before_admission` 对同一套 V1/V2 请求核对零准备、无已选号、本地动作及透传。发行联测用相同入站轮次对照老标题、普通建议相似词、带工具的 Haiku 和实际权限判定。
- `bootstrap_passes_upstream_catalogue_and_wire_bytes` 核对启动菜单与 gzip 字节。
- `common_http_stream_delivers_each_delta_before_source_continues` 和 `native_v1_stream_delivers_deltas_before_next_frame` 按两次放行核对文字和工具增量，确保每请求一次实际提交。


## Scenario: Claude Code 后台状态分类模拟

### 1. Scope / Trigger

覆盖 Claude Code 后台 Agent 状态分类识别、模拟响应和脱敏诊断。

### 2. Signatures

- `intercept_cli_bg_status_classifier_mode=passthrough|mock`，默认 `passthrough`。用 `intercept_cli_bg_status_classifier_models` 配置精确模型集合。
- `is_cli_bg_status_classifier_request(path, headers, body, client_type, models)` 识别窄模式。`detect_claude_code_status_classifier_request` 提供已观测的形状摘要。
- 模拟返回 Anthropic Message。`content[0].text` 包含 `state/detail/tempo/needs/output` JSON。

### 3. Contracts

- 窄模式匹配精确 Messages、Claude Code、`x-app=cli-bg`、配置模型、非流、3072 tokens 及单条状态提示。V1 和 V2 共享此模式。本地结果记录为 mock，模型额度和 CLI 位占用均为零。
- 透传沿真实原生请求。专用于旧生成器的身份补齐键由迁移 17 清除。运行时身份依据其已支持的 Claude Code 入口构造。
- 明确的认证与基础设施错误优先为 blocked。明确的自动复查优先为 working。等待用户、已失败或已完成沿状态模板处理。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 窄模式及 mock | V1/V2 均返回 HTTP 200 模拟状态 |
| 透传或不符合窄模式 | 原生请求语义 |
| 旧身份注入设置 | 过滤旧键 |

### 5. Scenarios and Examples

- 只有配置允许的后台状态分类可以模拟。通用检测输出用于诊断，状态模拟使用窄模式。

### 6. Tests Required

- `cli_bg_status_classifier` 用例验证合法模型、四态、详情、原生旁路和默认设置。

