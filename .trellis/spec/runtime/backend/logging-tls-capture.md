---
applies_to: [services/runtime/**]
triggers: [TLS旁路采集, 最后TLS写出, observer.py]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# TLS 旁路与最终写出采集合同

## Scenario: Linux x64 原生 TLS 接受边界旁路采集

### 1. Scope / Trigger

- 修改`native/tls-observer/`的探针、私有协议或平台sender接入时适用。原生运行时拥有TLS握手及唯一业务提交；该机制独立于下文终止TLS的验证器。

### 2. Signatures

- `python3 native/tls-observer/build.py`生成相邻`capture.bpf.o`。运行依赖Python 3.11+、libbpf.so.1及实际BPF/perf能力。
- `observer.py --pid <直属worker PID> --image <执行体SHA> --worker <物理代次> --capture <采集UUID>`；`CCRB_TLS_OBSERVER`由受控sender启动环境指定绝对路径。
- 私有JSONL帧`schema_version=1`；ready携带`capture_id/worker_id`。收口命令为`{capture_id,client_request_id}`，后者来自同次cc_prepared的唯一实际`x-client-request-id`。
- 平台入口为`broker.py`及固定`launch`，客户端为`client.py`；独立`observer.py`保留直属PPID模式，broker模式追加可信`--owner`及`--started`。`export_bundle.py --output <镜像输入目录> --control-policy-output <控制端策略文件>`要求canonical已提交且相关路径干净，开发快照显式`--development`。清单绑定来源revision及各文件SHA，正式镜像默认拒绝开发快照。

### 3. Contracts

- 准入集合由 `native/tls-observer/observer.py::IMAGE_WRITE_OFFSETS` 固定登记；当前280/293制品身份见[双版本来源准入](runtime-contract.md#scenario-双版本自动选择与平台内置准入)，历史已接纳身份继续保留。文件偏移280为`0x2308523`、293为`0x232d5b3`，指令`4883c4185b415c415d415e415f5dc3`；RBX=SSL对象、R14=明文指针、R15d=提交长度、EAX=实际接受长度。核验直属PPID、完整执行体SHA、指令及PID命名空间dev/inode。新映像独立重新准入。
- 探针在原生返回边界同步作一次有界副本，后续解析、收口、脱敏和持久化在后台。每事件按16KiB/64KiB/256KiB/1MiB/4MiB/8MiB六档固定容量预留，非阻塞ring16MiB，最多8条SSL连接，头128KiB、每连接正文预览2MiB。Python只复制32字节事件头和实际accepted范围。满载丢副本并累计计数，业务沿原请求继续。
- 平台加载器初始仅SYS_ADMIN/SETUID/SETGID，业务sender、worker及C监督进程为UID1001、P/E/I/A能力全零、NoNewPrivs=1；观察器附着后在ready前清零能力。Unix peer、sender直属关系、固定执行体及目标pidfd/启动时刻共同隔离归属。每worker最多一个采集器，账号至多min(max_workers,64)份诊断实例，业务并发沿原配置。
- 观察器由同UID零能力的C监督进程响应stdin挂断并回收；清理不再分配帮助进程pidfd。broker关闭stdin后最多等待2秒，socket尾部最多等待250ms，超时放弃缓冲。sender停止沿固定降权入口及既有pidfd收口，不增加KILL能力。固定seccomp按Moby profiles `6049e40058759e8a1673ac1090ec6a7e36b9c9bd`的原零能力画像展开，只补bpf/perf_event_open；制品保留其许可。
- 仅正返回实际接受量计数。事件带PID/TID、SSL对象、全采集代次sequence、accepted/requested；独立计数核对writes/bytes/dropped/read_errors/oversized。序号缺口后停止本代全部解析，继续计数用于对账。
- 仅解析唯一Content-Length的HTTP/1.1 `POST /v1/messages`（可带query）。复制和哈希前限制本实体范围，越界字节直接丢弃。不能把连接复用后的下一请求拼入当前副本。
- 最终对象`source=native_tls_uprobe`、`representation=http_entity_from_tls_accepted_write`。`complete/status/reason`区分完整与缺口；实体`observed_body_bytes/body_sha256`及整体`observed_http_bytes/http_sha256`只在完整时提供。`flushed=null`，保持TLS接受、网络刷出和上游实收的独立语义。
- 外部故障导致连续性待核对时清空头和正文预览；保留固定原因及空哈希/未知范围。Rust持久化前再次清空非HTTP_PARTIAL的不完整原文，连续HTTP前缀裁剪未闭合字符串后统一脱敏。对应平台可选快照与容量合同由`.trellis/spec/gateway/backend/settings-database.md`的“CC组装后私有采集”所有。
- 物理worker后台预备一个单次采集器。平台sender通过`NativeTlsSlot::prepare(deadline)`在新Worker初始化和复用checkout交接前有界等待同代准备，最多2秒并服从更早原截止；槽take仍即时，就绪后绑定当前业务ID。超时撤销启动代次并记OBSERVER_START_TIMEOUT，迟到启动、退役、取消及重读隔离。取消时Worker先关闭已登记槽；后继补热复用原零模型prepare及巡检路径。探针失败保持缺口，业务保持原截止和零模型重放，收口预算仍2秒。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 缺配置/未知映像/权限或帮助进程异常 | 明确OBSERVER_NOT_CONFIGURED/IMAGE_NOT_ADMITTED/受控OBSERVER原因，业务独立执行 |
| 新Worker或连续请求交接时探针准备中 | 同代有界等待；成功后交接ready，原截止或2秒先到则撤销该代并记OBSERVER_START_TIMEOUT |
| 旧sender或独立即时take在准备中 | 保留CAPTURE_PREPARING真实缺口 |
| 额外HTTP字节/未知长度或协议 | HTTP_EXTRA_BYTES/HTTP_LENGTH_UNKNOWN/HTTP_UNSUPPORTED，未知全量摘要 |
| 序号缺口或最终计数不符 | EVENT_SEQUENCE/EVENT_LOSS，清空不连续预览，哈希与范围null |
| 正文仅预览限长，事件及范围完整 | 全量实际SHA保留，正文截断单独标记 |

### 5. Scenarios and Examples

- 正常：同次原生TLS接受的实体SHA和整体HTTP SHA与隔离接收器实收一致；原生握手协议投影在采集开关两组保持一致。
- 基础边界：新worker正常探针准备在交接前完成；未配置、启动故障或截止先到保留受控原因。高负载可能丢副本或保存任务，固定原因独立于模型终态。
- 错误用法：把worker_ready直接显示为TLS ready，或取消后复用旧PID的采集器。正确处理：交接等待本PID、本代次准备，超时作废；后继零模型prepare使用独立PID和采集代次。
- 错误用法：跨缺口拼接后用完整凭据字符串替换，或把下一请求当旧请求的尾部。正确处理：先限制实体边界，缺口后冻结解析并清空不安全原文。

### 6. Tests Required

- `python3 -m unittest discover -s native/tls-observer -p 'test_*.py'`：任意头边界、部分实体、整体SHA、重复长度、连接复用分段/合并、首中尾缺口及跨事件凭据。
- `scripts/testing/cc2api-native.ts`配合CCRB_TEST_TLS_ONLY=1：交接时六PID已就绪、慢流取消后同身份补热及连续两次请求（共9次合成模型请求）、真实beta.5、独立TLS实体SHA、实际Rust保存及生产Python读取器；仅合成凭据和隔离回环。
- 强制测试ring丢副本，核对业务单次完成、EVENT_LOSS及清空预览；采集开关按完整ClientHello协议字段比较，排除真实随机及密钥材料。生产权限与资源验收由独立上线授权承接。
- `test_broker.py`覆盖六档容量、有效副本读取范围、peer/映像拒绝、目标句柄耗尽、EOF与弃读回收；`verify_container.py --image <候选> --binary <固定分发体> --output <证据目录>`在关闭外网的真实容器覆盖取消后再准备、512KiB、4MiB以上、六worker及独立TLS实收摘要。平台角色验收分别核对加载器与真实业务，不能用容器默认root身份冒充业务权限。


## Scenario: 原生模型选择与最后 TLS 本地写出采集

### 1. Scope / Trigger

- 前置模型选择和验证器观测贯通服务、私有管道、RequestTrace、持久化与只读页；保留既有五阶段，不增加数据库列或回填旧记录。
- 相关类型在 src/shared/{contracts,tls-verifier-protocol}.ts、src/control/trace.ts；运行目标与传输策略由 runtime-contract.md 所有。

### 2. Signatures

- RequestContext.modelSelection?: { requested: string; effective: string; source: 'request' | 'startup_override' }；isModelSelection(value: unknown): value is ModelSelection。
- FinalCaptureSample 保留 body、headers、httpVersion、capturedAt、verified、note；新来源可附 source='native_tls_verifier'、observedBytes、sha256: string | null、complete、flushed、status='failed'。
- decodeTlsVerifierFrame(line: string, instanceId: string, previewLimit: number): TlsVerifierEvent；RequestTrace.finalCapture(read: () => FinalCaptureSample | null): void。
- GET /api/health 增加 tlsCapture、tlsVerifier 和 upstream；日志详情继续返回 RequestDetail。

### 3. Contracts

- 原始入站模型保留在 ingress；前置有效模型写入 RequestRow.model，选择证据沿 context_json 保存。共享解码器核对 effective 与行/作业根模型相同；历史缺字段保持缺省，不从当前配置补写。
- 私有封套固定 schema_version=1、instance_id；command_id 单调，指令为 init/begin/expected/finish/shutdown。ready 核对辅助 PID 和画像；capture 绑定 request_id、worker_id、worker_pid、connection_id 和单调 sequence。重复、跨归属或非法完整性关系不得写到下一请求。
- capture 来自最后上游 TLS 写入器实际接受的明文；body_bytes/body_sha256 覆盖实体已接受范围，http_bytes/http_sha256 覆盖请求行、头和实体。complete 表示全范围已接受，flushed 单独表示刷出成功，verified 再核对同次准备值及原生 CCH 槽位；待发送缓冲区不能整体算作已写出。
- wire_final 的新 source='native_tls_verifier'、representation='http_entity_from_final_tls_write'；note 记录 worker/连接、整体 HTTP 字节及哈希、刷出和固定原因。它不等于加密网络帧、第一跳接收，也不证明上游接收或执行。
- body_preview_b64 有启动侧预览上限，增量整体计数/哈希不截断。先注册实际发送头中的秘密，再脱敏保存正文和有序头；不完整前缀省略秘密边界，UTF-8/格式化后的预览不用于重算原观测哈希。summary/off 不保存原文，采集截断独立于模型终态。
- 默认 off 未取得样本时为 unavailable，不用准备值补写。部分写出或刷出失败为 incomplete；完整但核验不符为 failed。私有通道缺证显示 failed、sha256=null 和范围未知说明，不能把未知零值当成已确认没有发送。采集失败不触发模型重放。
- final_capture_ready 只通知已存入本请求的独立样本，允许流结束前刷新日志；completed/错误收口再次检查时不得覆盖已保存证据。旧池省略新来源字段时，仍保持 local_pool_node_tls_receiver/http_entity_body_after_native_transport 的接收语义。
- 健康 nativeFinalCapture 表示配置能力，不表示每次采集成功。tlsVerifier 包含 profile、sha256、target、recipe、state；upstream 只公开 endpoint 选择来源、根模型覆盖和 ingressPolicy，不返回真实端点或凭据。辅助程序失效单独显示 failed，不能仅以日志数据库健康认定验证器可用。

### 4. Validation & Error Matrix

| 条件 | 日志行为 |
| --- | --- |
| 旧记录无 modelSelection | 可读，显示历史未注明或入口未解析 |
| 选择来源未知或 effective 与实际行/作业不符 | 解码失败，不猜测有效模型 |
| 完整写出且已刷出、预览小于整体 | truncated，整体计数/哈希保持 |
| 仅写出部分或刷出失败 | incomplete，保留实际范围及失败原因 |
| 完整实体核验失败 | failed/captureError，不修改已返回模型字节或重放 |
| 验证器未开启、无样本或通道失效 | 分别显示 unavailable、缺口说明或 failed，不从第一跳补写 |
| CCH 合法空白或正文含内部旧标记 | 正常采集；不能误报失败或拒绝业务 |

### 5. Scenarios and Examples

- 正常：调用方 model=A，启动覆盖为 B；入站仍保存 A，行及 modelSelection.effective 为 B，source=startup_override。
- 边界：8 MiB 原生正文完整写出，预览只保存 16 KiB；wire_final 为 truncated，observedBytes 和 SHA256 仍对应完整实际写出实体。
- 错误用法：用采集器第一跳样本或模型完成状态推断上游实收。正确处理：保留不同来源，并独立展示本地完整性、刷出和模型终态。

### 6. Tests Required

- tests/unit/{tls-verifier,log-api,upstream}.test.ts：帧归属/完整性、模型选择和历史字段兼容。
- tests/integration/control.test.ts：原始/有效模型分别持久化、缺证不重放、秘密中途截断不泄露而整体哈希保持。
- tests/native/tls-verifier.test.ts：对独立 OpenSSL 实收核对实体及整体 HTTP 哈希；长流提前可见、完整/截断/部分/失败、取消后重建、错误 PID 和实例隔离；CHK-001/CHK-002 均核对 captureError=null。
- tests/browser/logs.spec.ts：模型选择来源、最后写出位置和验证器 failed 健康状态可见，所有刷新零额外推理。

