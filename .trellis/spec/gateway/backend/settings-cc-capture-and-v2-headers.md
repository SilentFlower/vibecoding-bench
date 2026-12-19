---
applies_to: [services/gateway/src/service/native_capture.rs, services/gateway/src/service/tui_sender.rs]
triggers: [CC组装后私有采集, V2网关入口头部, V2发送器最终写出]
---

# CC 组装后私有采集与 V2 入口/写出契约

## Scenario: CC 组装后私有采集

### 1. Scope / Trigger

- 修改原生 `cc_prepared` 完整头/正文采集、私有文件读取和「请求记录 → 详情」时适用。复用固定二进制事件，阶段显示「CC 组装后」。最终 TLS 写出及上游实收属于独立证据。

### 2. Signatures

- 账号固化 `fingerprint_json.native_capture_enabled:bool`，缺字段默认开启，精确false保持关闭，非法类型拒绝；策略由平台`native_capture_policy`统一解释。sender 的 `native_capture_dir:Option<String>`独立缺省None，V3仅对启用采集的原生账号生成`/flows/api/cc-prepared`。布局变更空闲重建，重画像保留选择；页面生命周期与实际TLS能力归平台账号运行时规范所有。
- `native_capture::record(Option<&str>, &NativeSubmission, &Value, Option<&Value>) -> String`（async），末参为同次实际header_policy；输出 disabled/saved/dropped/failed/timeout。受信任私有观察和 `AttemptDiagnostic.capture_status:Option<String>` 保存状态，历史缺字段为 None。诊断沿已有 summary_json 保存，无追加数据库列。
- `native_capture::record_queued(Option<&str>, &NativeSubmission, &Value, Option<&Value>) -> String`同步准入初始快照，返回queued/disabled/dropped；实际文件在后台保存。`record`的250ms等待只用于后台最终收口。
- 私有 `NativeSubmission.log_mode:RequestLogMode` 缺省 info，未知枚举拒绝；只由网关冻结，调用方 headers/body/context 无法覆盖。该字段不进入进程复用 key。Python `read_capture(root,account_id,attempt_id,*,now_ms=None)` 只读验期；`cleanup_captures(...)` 以逐项计数迭代器供独立后台批次消费。
- `GET /admin/request-diagnostics/:request_id/captures/:attempt_id`：管理员鉴权，先从该请求详情验证尝试归属。经 `runtime_bridge::native_capture(i64,&str)` 服务鉴权读取调度器 `GET /internal/v3/native-captures/{account_id}/{attempt_id}`。
- 返回 `{state:"saved",snapshot:{schema_version:1,stage:"cc_prepared",account_id,attempt_id,captured_at_ms,headers:[string,string][],body:string,body_truncated,headers_truncated,original_body_bytes,original_body_sha256}}`；缺失为 `{state:"missing",message}`，过期为 `{state:"expired",message}`，其它后端为 `{state:"unsupported",message}`。响应设置 `Cache-Control: no-store`。

### 3. Contracts

- 从该账号现有二进制事件复制有序头及正文。先收集输入对象字段、`[头名,值]` 数组及出站头中的已知凭据，包含大小写不敏感的敏感头、完整 Authorization 与 Bearer 内容。统一脱敏正文和任意头值中的重复引用，覆盖 JSON 转义表示，采集对象与转发对象独立。
- 仅同次 debug 且账号配置采集目录时保存；info 在克隆前返回 disabled。模式切换保留暖进程，已保存的有效 debug 历史继续按原归属读取。
- 组装正文仅替换秘密并按完整 UTF-8 字符截断，保持其键顺序和空白。普通头名称、值及重复值顺序保留。原始正文长度和 SHA256 单独保存，展示内容脱敏后的摘要不得冒充原始摘要。
- schema1可选追加ingress、header_policy、body_changes及stages。ingress来源gateway_http_ingress，在会话映射前冻结原始逻辑字节的长度/SHA、脱敏有序头与正文；header_policy来源native_header_policy，逐项保存内核实际name/action/reason及观察/保存数量。旧记录缺字段明确显示未采集，不能按当前白名单重建历史。
- body_changes来源observed_diff，对可解析的脱敏入口与组装正文生成JSON Pointer的added/removed/changed项。最多128项、4096节点、深度16、路径2048字节；截断或解析缺失可见。所有正文预览共享2MiB，依次分配给最终TLS、组装和入口；入口最多1MiB。头部策略最多1024项/128KiB，脱敏后再次限长。最终序列化不超过6MiB，Python读取器校验可选字段的类型、动作、计数、时间和共同预算。
- stages分别标记ingress、header_policy、cc_prepared、wire_final的来源、表示和完整性；cc_prepared明确为中间值。旧记录缺独立TLS证据时wire_final保持unavailable。实际PID限定旁路证据使用可选wire_final，source=native_tls_uprobe、representation=http_entity_from_tls_accepted_write；complete/status/reason、可空实体字节及SHA、flushed=null单独核对。采集UUID与业务request_id分别记录，并由同次实际客户端请求头绑定；worker/PID、连接及binding_generation保留实际归属。
- 可选final_header_changes/final_body_changes分别保存组装到TLS的头及JSON Pointer差异，source=observed_diff，items只保存字段名/路径、动作及固定原因，status区分complete/truncated。页面显示两类分析状态；一致提示只用于complete空列表。头名差异最多128项及128KiB，正文差异沿既有预算。
- 连续性或范围未知时实体字节和全量SHA为null；非HTTP_PARTIAL的不完整证据在持久化前清空头和正文预览并标截断。连续部分前缀裁剪末尾未闭合字符串后脱敏。采集器的固定映像、ABI、事件计数及复用边界由cc-runtime-bridge的backend/logging-guidelines.md“Linux x64原生TLS接受边界旁路采集”所有。
- 正常快照保存`<attempt_id>.json`，发送前拒绝入站保存`<attempt_id>.rejected.json`；目录0700、文件0600，原子重命名发布。取消份数限制，每账号共同容量1GiB（1073741824字节），正文2MiB、请求头128KiB。容量不足优先按时间回收正常快照；正常写入不能删除拒绝证据，拒绝证据占满容量时放弃正常副本。新拒绝写入可在回收正常快照后轮转最旧拒绝证据，不能突破总量。后台仍按七天期限清理，两类文件都沿原账号/UUID归属核验，兼容历史拒绝的普通文件名。
- 有界阻塞线程写入最多2个许可，同进程串行轮转。初始快照即时返回queued，CAPTURE_PENDING表示最终证据后台待收口；CAPTURE_PREPARING表示本次到达时的探针准备缺口。后台record最多等待250ms，timeout后继续持有许可。固定原因及作业标识进入安全日志。按同请求原子合并，已有完整TLS证据优先于迟到初始或缺证写入。失败或丢弃只改变采集状态，保持模型单次提交语义。
- 调度器按网关账号找到唯一未删除账号环境，逐级无链接目录 FD 固定路径，校验标准 UUID、普通文件、6 MiB 读取上限及文件内账号/尝试/阶段归属。`captured_at_ms` 为正整数 UTC 毫秒，超过当前时间五分钟视为异常；严格早于七天边界返回410，管理桥映射为 expired。查询保持环境休眠状态。管理桥也限制 6 MiB 并核对归属。
- AccountRuntime 在启动及每小时使用独立清理线程，按持久环境32条分页、每批最多512步及2秒预算继续游标，覆盖停止/休眠环境。只处理 `flows/api/cc-prepared` 下标准 UUID 普通 JSON；复核账号/阶段/时间及删除前文件身份，保留临时文件、链接、损坏、未来异常及错归属记录。停止前核对取消标记，故障只记受控 scanned/deleted/failed 计数；租约续期资源独立。Rust 容量轮转容忍后台已删除旧文件的 NotFound。
- 界面通过既有管理 API client 读取，在 Dialog 中展示根时间/账号/最终结果/尝试数、实际尝试及按需快照。阶段、截断、缺失和失败状态分别显示；所有头及正文以转义文本展示。列表/详情分别持有取消与代次，关闭/换请求/离开组件作废旧详情，保留列表筛选、分页及焦点返回。
- queued或后台待收口快照每500ms只读重试，最多6轮；关闭或换尝试后停止调度，迟到结果先核对代次。页面提供入口、组装及最终TLS原文切换，TLS接受与网络刷出分开显示。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 显式关闭或info / 历史缺状态 | disabled / 状态缺失，保持历史摘要；不以disabled区分日志级别与账号选择 |
| 未鉴权 / 尝试属于其他请求 | 401 / 404 |
| 文件轮转、未产生或缺失 | missing，显示缺失原因 |
| 保存许可已满 / I/O 失败 / 250 ms 超时 | dropped / failed / timeout，独立于模型状态 |
| 正文或头超限 | 保留前缀并分别标记截断，原始长度及摘要保持 |
| 非唯一绑定、链接、超限文件、错归属或坏 JSON | 读取明确失败，保持环境状态 |
| 入站凭据被白名单删除后在正文或扩展头重复出现 | 仍脱敏已注册的凭据 |
| TLS事件缺口/同连接额外请求字节 | EVENT_SEQUENCE或EVENT_LOSS/HTTP_EXTRA_BYTES；清空不安全原文，空范围及SHA |
| 最终差异status=truncated且items=[] | 展示已截断，保持分析缺口可见 |
| 超期快照 / 未来超过五分钟 / 关闭或切换详情 | expired / 受控读取失败 / 取消并忽略迟到响应 |

### 5. Scenarios and Examples

- 正常：原生账号默认开启，debug请求的管理员详情显示 CC 组装后的多值头与正文，Authorization 为 `[REDACTED]`。
- 边界：正文超过 2 MiB 时显示截断；saved 记录轮转后显示文件缺失；timeout 的落盘结果通过详情读取核对。
- 错误用法：只从过滤后的出站 Authorization 注册秘密，遗漏入站客户端密钥在消息正文中的重复引用。正确处理：先注册原始头数组的凭据值，再对头和正文统一脱敏。
- 错误用法：把组装快照重标为最终 TLS。正确处理：固定 stage=cc_prepared，保留独立来源。
- 基础：旧schema1只有原组装字段仍可读，三块新增明细显示历史缺失。错误用法：把缺失header_policy的空数组当完整删除清单。正确处理：保持unavailable及发生时来源。
- 边界：debug旧作业后台收口期间同连接开始info请求，只保存旧实体边界内证据。错误用法：把合法JSON但丢过中间事件的预览当作安全文本。正确处理：保留固定缺口原因并清空原文，避免整串替换遗漏凭据片段。
- 边界：切换 info 后仍可读取七天内旧 debug 快照；本地拒绝且尝试数0时，弹窗仍显示根结果。错误用法是按当前模式隐藏所有历史内容，或清理时调用 ensure 唤醒环境。正确处理是按历史尝试归属读取，并只遍历持久日志目录。

### 6. Tests Required

- `incoming_header_credentials_are_redacted_across_persisted_content`：落盘全文没有客户端 Authorization/Cookie/API Key 和上游 bearer，普通多值头与正文顺序保持，原始转发对象保持。
- `snapshot_preserves_duplicate_headers_and_masks_credentials_before_clipping`、`retention_is_bounded_and_storage_failure_is_visible`及`normal_snapshots_cannot_evict_rejected_ingress`：UTF-8边界、原始摘要、超过50份保留、1GiB共同预算、拒绝证据优先、权限、关闭及失败状态；Python覆盖新文件名读取、错账号、链接、七天边界和实际清理。
- Python `test_native_capture.py`：只读、错账号、UUID、链接、缺失和超限；账号运行时冻结开关；管理路由鉴权和跨请求尝试拒绝。
- `native_real_gateway`：独立模拟 TLS 核对实际账号凭据、输入客户端密钥重复出现、快照及管理读取链脱敏、请求一次提交；完整 `cargo test --locked`、包级格式检查与前端构建。
- `services/runtime/scripts/testing/cc2api-native.ts`通过实际Python read_capture读取Rust落盘；`verify_native_diagnostics_cpu.py`覆盖三块诊断、动作筛选、历史兼容、HTML安全文本及390像素。
- `info_short_circuits_before_creating_capture_files` 与 `native_real_gateway`：默认 info、未知私有模式拒绝、排队后模式切换仍零完整落盘、debug 脱敏及暖 PID 复用。Python覆盖七天边界、过期只读、未来/错账号/链接/替换/停止保护、启动无流量与512步游标/故障恢复。浏览器覆盖弹窗即开、关闭/卸载/快速切换、焦点、长正文、筛选分页、模式失败恢复和无尝试根摘要。
- `tls_discontinuous_previews_are_withheld_before_persistence`、`tls_final_is_redacted_bounded_and_monotonic`、`tls_partial_and_shared_budget_preserve_unknown_ranges`：真实私有文件排除凭据片段、单调合并、null范围与共享预算。原生槽位测试覆盖慢启动、取消及运行时关闭。Python核验wire_final可选字段、空范围及历史兼容；浏览器覆盖最终变化的完整空/截断空/截断非空列表、390像素及后台重读归属。



## V2 网关入口和头部处理

### 1. 适用范围

V2 直发请求的管理员诊断沿用调试日志和账号内容采集设置。该路径从网关取得入站预览及头部处理决策。

### 2. 接口

鉴权 prepare 携带 `x-v3-tui-ingress-capture: 1`。发送器冻结本轮支持的采集模式。有既有提交证据时沿用其协议；仅有入口证据时消费原 send 信封，在工作区绑定结束时立即为本次尝试排入后台写入。写入许可随写任务释放，等待模型首帧期间不占用该许可。入口入队的私有应答标记为 `x-v3-tui-capture: ingress_queued`。

### 3. 数据合同

管理员按原有账号和尝试 ID 读取 `stage=tui_ingress`。正文及头部预览在 `ingress`；头部决策来源为 `gateway_header_policy`。阶段依次为 `ingress`、`header_policy`、`wire_final`，末阶段状态为 `unsupported`。该记录不携带出站字节。入口正文在裁剪前按 JSON 字段边界遮蔽整个敏感值，敏感容器内的字符串叶值按既有凭据规则用于遮蔽其他位置的副本。原字节摘要基于未脱敏实体。

### 4. 校验与错误

普通日志模式返回摘要，账号关闭时显示已关闭。读取器拒绝归属不符、阶段次序或来源错误、伪造出站证据及超预算的记录。旧端未协商新标记时沿其原有能力运行。

### 5. 示例

入站协议字段按实际选择结果显示保留、运行时处理、提取上下文或删除，并提供原因。某个调用方字段被删除仅描述网关行为。管理员可在「原始数据」筛选动作；最终 TLS 写出显示「不支持」。历史 TLS 阶段使用持久化的状态；缺少写出样本时显示「未采集」，完整写出仍显示「完整」。

### 6. 验证

`verify_tui_installed_direct_stock.py --case default-opus --debug-capture` 在断网夹具核对两笔实际尝试；`test_native_capture.py` 验证归属和伪造阶段；`verify_request_detail_design.py` 验证动作筛选、默认页签、TLS 状态及历史详情。


## V2 发送器最终写出

### 1. 适用范围

管理员开启调试且账号允许内容采集时，受管 V2 的详情页能读取这一次模型 POST 已被上游 TLS 接受的 HTTP/1.1 明文。有序请求头、正文预览、完整摘要和发送尝试归属可以分别核对。

### 2. 接口

Gateway 与发送器在已鉴权的 prepare 和 send 上协商 `x-v3-tui-final-capture: 1`。发送器按已提交预留的账号绑定和尝试 UUID 一次性取走观察作业。文件凭据的私有控制帧在观察范围之外。

`TuiReservation::observe_ingress` 向 `TuiCaptureInput::encode` 提供网关实际采用的归属头名称。`header_policy` 复用已有的动作、原因和数量结构。受管组装声明只走已认证的账号内控制请求。

### 3. 数据合同

- 受管提交阶段为 `request_to_account_sender`。最终写出的 `source=tui_sender_tls`、`representation=http_entity_from_tls_accepted_write` 和 `request_id` 必须同时匹配。HTTP 和正文的计数与 SHA-256 针对完整原始字节。预览沿账号快照共享的 2 MiB 预算脱敏裁剪。
- 普通写和向量写只复制本次成功接受的前缀。发送线程尝试向有界队列入队，后台解析、计算摘要、脱敏并保存。受管模型沿用原 TLS 配置和连接池，`flushed` 保持空值。
- 显式本地提供方使用 `http_request_written_to_loopback_provider`。向旧控制端写入时保留其接受的 `http_request_to_local_provider`，在同一阶段用可选 `submission_format` 保留真实提交去向。历史记录缺少该字段时显示通用「提交快照」。两个提交阶段均可读取，最终 TLS 按实际证据呈现。

- 请求详情使用 V1 的动作筛选、统计和徽标，逐字段列出入口、提交及最终 TLS。动作以实际选项、提取的上下文、受管组装及发送器决策为依据。旧记录只有阶段预览时显示「逐字段处理原因未记录」。

### 4. 异常

| 情况 | 管理员看到的结果 |
| --- | --- |
| 阶段缺失或头预览截断，指定字段未被记录 | 该阶段显示「未知」；完整列表中缺少的字段显示「未出现」 |
| 写入前 TLS 失败 | `REQUEST_NOT_OBSERVED`，无完整摘要 |
| 短写后提前终止，或后台队列丢失副本 | `HTTP_PARTIAL` 或 `EVENT_LOSS`，不完整证据清空正文与完整摘要 |
| 完整写出后上游返回 429，或者调用方先断开 | 按原尝试保留完整写出，独立记录业务结果 |
| 受信账号端报告 503 `oauth_file_before_model` | 已排队尝试变为 `not_submitted`，详情显示模型提交前结束 |

### 5. 场景

同一个账号以文件凭据或旧令牌发起请求，均使用各自预留的实际模型写出。下一次复用连接时重新绑定观察。关闭采集后该次模型请求按原通道发送。

子请求实际采用 `x-claude-code-agent-id` 时显示「提取上下文」。会话头按本轮会话选择优先级记录。普通代理头若被网关丢弃，显示「删除」。同名出站身份头由组装器生成时，记录其运行时来源。

### 6. 验证

`deploy/flower2api/verify_tui_final_tls.py` 使用真实网关、发送器、合成账号、回环 HTTPS、私有读取器与浏览器，核对两种凭据、开关、ClientHello、HTTP 摘要、连接复用、并发、取消、证书失败、上游 429 和大正文。Rust 的 `tui_wire` 用例覆盖分段、队列拥塞和不完整实体。编排的 `test_native_capture` 覆盖新旧格式及归属。

`tui_capture_records_only_consumed_context_headers` 覆盖相同入站字段被采用与被跳过的两条路径。`verify_request_detail_design.py` 验证新旧快照、动作筛选、三阶段状态和三个屏宽。

