---
applies_to: [services/orchestrator/**, images/sidecar/**]
triggers: [账号CLI版本, 迭代抓包, ClientHello私有证据]
---

# 账号 CLI 版本迭代抓包与 ClientHello 私有证据

## Scenario: 账号 CLI 版本与迭代抓包

### 1. Scope / Trigger

- 修改账号 CLI 设置、任一 CLI 启动入口、项目/养号抓包、停止收尾或历史读取时适用。账号默认值与执行身份分开：配置只影响后续新执行，已有运行、工作、会话与草稿保持原版本。

### 2. Signatures

```text
accounts.claude_code_version TEXT NULL
accounts.projects_capture_enabled INTEGER NOT NULL DEFAULT 0
accounts.warmup_capture_enabled INTEGER NOT NULL DEFAULT 0
runs.claude_code_version_source TEXT NULL
GET/PUT /api/accounts/{aid}/cli-settings
AccountCliSettingsIn.display_name: Optional[StrictStr]
app_settings.key = 'account_display_name:' + str(accounts.id)
CaptureRunIn.claude_code_version: Optional[StrictStr]
_resolve_account_cli_version(account: dict, value: Optional[str] = None) -> tuple[str, str]
GET /api/projects/work/{work_id}/capture
GET /api/projects/work/{work_id}/capture/file?path=<相对文件>
GET /api/accounts/warmup/pi/work/{work_id}/capture
GET /api/accounts/warmup/pi/work/{work_id}/capture/file?path=<相对文件>
capture_artifacts.capture_summary(base: Path, *, running: bool = False) -> dict
execution_role = pi-capture
network ACK: previous_listener_graceful: bool
capture-status.json: source, state, updated_at, recorder_graceful?, message?
```

### 3. Contracts

- 新列用 `_ensure_column` 幂等补齐，旧账号两个开关均关闭。PUT 仅写显式字段；版本为可空严格字符串，trim 后空值清除覆盖，开关为严格布尔，未知字段拒绝。GET/PUT 返回 account_id、display_name、配置版本、effective_claude_code_version、claude_code_version_source 与两个布尔开关；来源为 account/global。读或保存不准备环境、启动模型或热切网络。
- `display_name` 是显示别名，trim 后须为1～128字符且不含ASCII控制字符。省略保持，null或原name清除别名。保存在已有 `app_settings`，与同次版本修改共用事务；账号列表一次联表读取，可空别名由页面回退到name。原name参与路径、锁与授权身份，禁止随显示名修改；账号ID、profile_path、环境、凭据及历史保持。旧客户端省略此字段继续兼容。
- 精确版本解析优先级为单次显式值 > 账号配置 > 全局有效值，来源 explicit/account/global。账号页和两个迭代窗口读取同一权威版本；迭代窗口只提交本空间开关，缺失字段不覆盖另一空间。版本、安装准备、PATH 与 exec 环境必须一致，失败不能静默换版本。
- 所有 CLI 入口采用账号继承：普通/批量、抓包、项目/养号、兼容项目及 CLI 评审、登录/重授权、续聊和实际 CLI 维护命令。新 run/work/session/draft 保存版本，恢复优先已有快照；旧空 run/work/草稿只回填一次并记录 legacy-* 来源，run 优先匹配原执行证明。只读进程/身份观察不能用当前默认值冒充实际已执行版本；选择版本不升级 cc2api 画像或已验证身份来源。
- 项目和养号在新执行开始时读取账号的本空间开关，并在执行定位中记录 capture_enabled 和分代路径；既有 work 的版本快照不重写。关闭时沿共享 CLI/passthrough，兄弟作业存在时必须复用监听；开启时 `shared_cli=False, exclusive=False`，使用现有 `prepare-cli`，等待同账号 CLI 空闲，独立 API 继续可用。
- 捕获使用 pi-capture 监督角色，仍凭 source/PID/started、逐作业 tmux、启动许可和租约控制。保存并恢复 settings_override、network_inspection_mode、capture_flows；不能将独占租约伪装成 shared_cli 或 project-review。Recorder 按当前来源 ACK 后才启动 CLI，仅捕获进程显式信任 CA。
- 收尾先停止本作业，再恢复 passthrough 并释放租约。网络 ACK 返回 previous_listener_graceful；本代 capture-status.json 状态为 stopping/closed/partial/error，强制收口或未知优雅状态不能冒充完整。重启时可凭原环境行定位网络角色；不能确认收口则保留证据与 cli_reconcile，不停止健康独立 API。
- 工作读取从本空间 work、账号与固定环境派生 `group-<hash(namespace/work)>`；不接受任意宿主路径，不把 work ID 当 run ID。运行与双迭代共用脱敏聚合，保留旧平铺、分代及同账号受管续聊组链接。摘要含 files、index、index_available、sample_count、status 和 message，状态为 empty/collecting/partial/complete/error；索引缺失但已有数据仍列文件。
- `/capture/file` 只预览本组清单中的脱敏 capture_index.json、收尾摘要及 TLS 白名单；原始 HTTP、.flow、握手字节与凭据正文不公开。停止或关闭开关不删除旧数据，新代输出不覆盖原代。Recorder 的追加阶段及协议研究边界见 [正式抓包契约](../../platform/deploy/official-protocol-capture.md#35-条件标识正文归因与-tls-的采集边界)，TLS 存储与摘要遵循下方 ClientHello 场景。
- 配置和查看窗口在切账号、切空间、关闭时使旧回执失效，不覆盖新页面或未保存输入。工作抓包通过手动刷新读取，关闭不新增常驻轮询；运行详情沿原生命周期。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 账号/全局均空覆盖，旧账号无开关值 | 全局版本兜底、抓包关闭 |
| PUT 只提交一个空间开关或版本 null | 仅改该字段；null 清版本，另一空间保持 |
| 非法版本 / 非布尔开关 / 未知字段 | 400 / 422 / 422，不保存无效值 |
| 空白、超过128字符、含控制字符的显示名 / 非字符串显示名 | 400 / 422；同次版本修改一并保持原值 |
| 省略display_name / 显式null | 保留别名 / 清除别名并显示原name |
| 账号不存在或已软删除 | 配置接口 404，不启动执行 |
| 修改默认值后恢复排队运行、work、会话或草稿 | 已有非空快照保持；旧空值持久回填一次 |
| 捕获遇同账号兄弟 CLI | 等待，不能重启兄弟监听或排空独立 API |
| Recorder 强制收口、退出失败或响应中断 | 保留文件，报告 partial/error 或 interrupted，不假报完整 |
| 工作/文件不属于当前空间或路径不受支持 | 404；无环境和文件时抓包摘要为空状态 |

### 5. Scenarios and Examples

- 正常：全局 293、账号 303，抓包显式 293 只影响本次；之后未显式覆盖的执行仍用 303。清空账号配置后新执行继承全局，历史仍展示冻结值。
- 基础：项目开启捕获，养号仍关闭；保存不启动模型，下一次项目执行等 CLI 空闲后捕获，养号继续共享透传。关闭后旧抓包可查。
- 正常：`{display_name:"团队账号",claude_code_version:"2.1.303"}` 同次保存；原name为main时，其配置目录与授权仍使用main。错误：把显示名直接写回accounts.name或拼进路径。修正：只写独立别名键，显示时使用display_name/name回退。
- 错误用法：把单次版本输入放进 batch-form，只测试后端创建接口；抓包创建成功后清空不存在字段又报失败。正确处理：控件归属 capture-form，浏览器实际提交并检查请求、清空、详情和无错误弹窗。
- 错误用法：Recorder 停止后的迟到 response 把 interrupted 改回 complete。正确处理：保留单调中断事实，仅追加实际收到的字节；合成流量通过不等于正式协议画像通过。

### 6. Tests Required

- `test_account_cli_settings.py`：真实 SQLite/API 验证严格类型、增量更新、旧库幂等升级、继承组合、创建事务重读账号、旧 run 执行证明优先及登录版本稳定。
- 显示名覆盖原账号行、路径、凭据及历史快照保持，非法组合零写入、旧客户端省略保持、null恢复与列表回读。`verify_task_account_config.py`连接真实配置API，验证名称保存/取消、子窗草稿、局部路由、维护操作、迟到回执和原型计算样式。
- `test_capture_settings_runtime.py` 与 `test_account_runtime.py`：两个空间共享/独占分支、精确版本/PATH/CA、监督记录、租约/代次保护、恢复字段、文件隔离和受限预览；关闭不影响共享执行。
- `images/sidecar/test_recorder.py`：请求先落盘、索引同流去重、停止/错误为 interrupted、迟到 response 不覆盖中断；`images/account/test_network_context.py` 核对忽略 TERM 的监听器定向强停及 false 结果。
- 实际浏览器提交三种版本来源，验证表单归属、成功重置、详情、账号/全局设置保持及无错误弹窗；两个空间配置默认关闭、切账号、旧 GET/PUT 回执、明暗和窄屏均覆盖。
- 本地真实 HTTP/SSE + mitmdump 验证完整流后中断、JSONL/索引/stats/.flow 保留与新代不改旧文件哈希；真实账号和生产并行验证按发布授权单列，不以模型或 usage 请求探测配置。


## Scenario: 客户端 ClientHello 私有证据与安全摘要

### 1. Scope / Trigger

- 修改 Recorder TLS hook、任一完整抓包入口、网络 context、抓包摘要或预览时适用。普通 run／续聊、Projects 与 warmup 共用；没有完整抓包时不增加 TLS 文件或握手。
- 本契约仅覆盖客户端到 Recorder 的 TCP ClientHello；官方 CLI 归因须结合真实 HTTP。cc2api TLS 模板、JA4、无解密透传对照、DTLS／QUIC／ECH 内层及 HRR 二次事件完整覆盖另行验证。

### 2. Signatures

```python
Recorder.tls_clienthello(data: tls.ClientHelloData) -> None
parse_clienthello(raw: bytes) -> dict[str, Any]
capture_context_snapshot(raw: str, quota_source: str) -> tuple[dict[str, Any], str, str | None]
append_private_jsonl(path: Path, record: dict[str, Any]) -> None
capture_context_json(source: str, version: str, *, run_id: str | None = None,
    namespace: str | None = None, work_id: str | None = None,
    version_source: str | None = None) -> str
capture_summary(base: Path, *, running: bool = False) -> dict
capture_file_preview(base: Path, relative: str) -> dict
CAPTURE_CONTEXT = JSON({schema: 1, source, claude_code_version, ...})
```

### 3. Contracts

- 固定 mitmproxy 11.1.3 的 `data.client_hello.raw_bytes(wrap_in_record=False)` 返回 **ClientHello 本体**；不含 handshake／record 头。`raw_format=clienthello_body`、`tls_record_preserved=false`；默认 SDK 合成 record 不能当原始 wire／pcap。
- 新文件为 `Path(CAPTURE_FILE).with_name('tls_clienthello.jsonl')`，仅 `CAPTURE_FULL_HTTP=1` 时追加；沿实际分代目录，不覆盖同 source 的前次字节。逐级 `dir_fd+O_NOFOLLOW` 打开父目录，目标必须是单链接普通文件，以 `0600` 创建／追加；拒绝文件、父目录链接、硬链接和 FIFO。
- 每行 `schema=1/event=tls_clienthello/ts/direction=client_to_recorder/transport=tcp/client_connection_id`；连接键取 `data.context.client.id`。HTTP 原始记录和轻量索引使用 `flow.client_conn.id` 的同名键及同一上下文，允许一条握手对应多个 flow；不能用 server ID 或猜未来 flow ID。
- 私有原始字段 `raw_base64/raw_bytes/raw_saved_bytes/raw_sha256/raw_truncated` 表示保存本体、全长、保存长度、完整本体 SHA256 和截断事实；最多保存 256 KiB（覆盖合法本体）。超限为 `parse_status=oversize`，明确截断且 JA3 为 null。正常／结构错误／SDK 不支持分别为 `ok/error/unsupported`，固定 `parse_error` 不含异常原文。
- 保留原序 `legacy_version/cipher_suites/extensions/signature_algorithms/supported_groups/supported_versions/ec_point_formats/key_share/sni/alpn_protocols`。扩展为 `{type,length,data_base64}`，key_share 为 `{group,key_exchange_length}`，ALPN 为 `{text,base64}`；缺扩展用 null，合法空 client_shares 用 `[]`。验证长度、偶数向量、重复扩展和 key_share 边界；未知 ID／GREASE 留在原始字段，不按名字表丢弃。
- `ja3={string,md5}` 使用 legacy_version 与原序 cipher／扩展／组／点格式五字段，仅在 JA3 投影中过滤标准 GREASE。TLS1.3 的 legacy_version 仍为771；签名算法、ALPN 和 key_share 具体值不能由 JA3 推出，JA3 不作为安全身份。
- TLS 目标范围沿 `CAPTURE_SCOPE/CAPTURE_TARGETS`：all 全收；显式非目标 SNI 跳过，缺 SNI／尚不可归因保留为 unclassified，不据目录或 IP 推断官方 CLI。此策略不改变 HTTP `_should_record`。采集／解析／写入异常只写固定 TLS 诊断，不更改握手参数或取消 TLS／HTTP 转发。
- `CAPTURE_CONTEXT` 在 Recorder 初始化时冻结并逐字段筛选；`source/claude_code_version` 必需，可选真实 `claude_code_version_source`。run／continue 填原 run_id，Projects／warmup 填 namespace/work_id，不能把 Pi 兼容 job.run_id 冒充 runs.id。五个入口必须取本次实际装载的版本，并通过 network-context 环境允许列表；缺失、非法、source 冲突分别为 missing／invalid／source_mismatch，版本未知，不查当前默认值猜测。现有 ACK 只核原模式／来源，元数据另核实际环境和产物。HTTP `analysis.cc_version` 仍表示 HTTP 观察结果。
- `capture_summary.tls_clienthello` 和双空间既有 `/capture/file` 共用逐层白名单；普通 run 沿既有摘要，不新增文件路由。只公开时间、方向、连接、受支持上下文、数值 offer、扩展类型／长度、key_share 组／长度、SNI、文本 ALPN、JA3 和状态。raw_*、扩展 payload、session/ticket/PSK/binder、未知字段及异常原文不公开。
- 全组共用最多4MiB、256行、64条有效记录预算，单行512KiB、公开向量4096项。半行、坏记录、非法公开字段或向量截减、读取异常及未读完必须报告 partial／issues／truncated；不完整时 `count_exact=false,total_records=null`，不能将有界扫描数称为精确总量。旧目录无TLS正常为 unavailable。共用 `renderCaptureDetail` 展示最多8条安全记录及 HTTP 连接键；动态值经 escapeHTML，保留原切换／关闭请求失效逻辑，更新 app.js URL 版本。
- v3 COPY 整个 sidecar，旧 sidecar Dockerfile 显式 COPY helper；两条打包路径必须均可导入，不能仅本地 PYTHONPATH 通过。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 关闭完整抓包／历史无TLS | 不读握手；无新文件，读取正常为空 |
| 上下文缺失／非法／source不同 | 明确未知状态；不猜版本，不阻断业务 |
| 截断、向量错误、重复扩展／超限 | 保留可用私有证据与固定错误；不生成完整 JA3 |
| 合法空 key_share／未知组或 GREASE | 保留原事实；只在 JA3 投影过滤 GREASE |
| 文件或父目录链接、硬链接、FIFO、写失败 | 拒绝写入、固定诊断，HTTPS 继续 |
| 非清单、跨空间、绝对或上跳预览路径 | 沿既有404，不扩展原始 HTTP／flow 权限 |
| 半行、坏JSON、嵌套材料、预算不足 | 白名单丢弃私有值，明确 partial 与非精确计数 |

### 5. Scenarios and Examples

- 正常：`projects:work:3` 实际装载2.1.303，同一客户端连接两次 messages；TLS 与两个 HTTP flow 使用同一连接键和 namespace/work_id。账号默认版本随后改变，不改 Recorder 的固定快照。
- 边界：旧TLS1.2无extensions仍可算五字段 JA3；TLS1.3提供空 client_shares 合法。未知ALPN字节留私有base64，公开显示非文本协议。
- 错误用法：把 `TLSv1.3` 写成772算JA3，或把默认 raw_bytes() 的合成record当原始抓包。正确处理：独立解码已保存本体，使用本体legacy_version及原序有序扩展，另核支持版本和采集方向。
- 错误用法：将整个 TLS JSON 原样返回，或把64条扫描结果当全部握手。正确处理：逐层重建已定义字段，受预算时保留非精确计数及部分状态。

### 6. Tests Required

- `images/sidecar/test_tls_clienthello.py`：官方JA3向量、GREASE／未知ID／非文本ALPN、每字节截断、错误向量／重复扩展、合法空key_share、超限、上下文未知及私有追加／链接／硬链接／FIFO。
- `images/sidecar/test_recorder.py`：hook方向与scope、不改握手策略、同连接多HTTP及索引、固定快照、写失败继续转发、部分／中断阶段和原额度回归。
- `test_capture_settings_runtime.py`、`test_main.py`、`test_account_cli_settings.py` 与 `images/account/test_network_context.py`：五入口实际冻结版本、原run与work分离、真实子进程环境、源允许列表、关闭／收尾保留及三入口摘要权限。
- `test_tls_capture_artifacts.py`：嵌套canary、全组预算、半行／损坏／缺指纹／链接／读错误、旧数据、合法空值、共用渲染和XSS。已有账号运行生命周期定向回归覆盖独立API及历史目录。
- 将 `deploy/flower2api/verify_tls_clienthello.py` 挂入固定11.1.3隔离账号镜像，仅回环模拟上游：TLS1.2／1.3各同socket两GET，独立BytesIO／struct核全部字段和JA3，核HTTP/index连接；真实写失败后另两GET成功。此结果标 synthetic，不能充作官方CLI样本。
- 上线核同批Actions／镜像源码、真实项目新文件0600、执行版本／来源及成功Claude HTTP连接，独立复算并验证真实鉴权页面的安全展示；目标版本完整对齐仍需无解密透传对照。

