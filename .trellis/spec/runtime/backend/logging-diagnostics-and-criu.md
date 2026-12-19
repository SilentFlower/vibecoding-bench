---
applies_to: [services/runtime/**]
triggers: [原生发送器安全异常, CRIU失败诊断, criu_failure]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 发送器异常摘要与 CRIU 失败诊断合同

## Scenario: 原生发送器安全异常摘要

### 1. Scope / Trigger

- 原生 worker、共享私有协议及平台 sender 的错误诊断必须保留可检索证据。异常信息保持独立于失败进程 HOME 的清理。

### 2. Signatures

- src/shared/native-error-diagnostics.ts：nativeErrorDiagnostics(error: unknown, stage: NativeErrorStage): NativeErrorDiagnostics；isNativeErrorDiagnostics(value: unknown): value is NativeErrorDiagnostics。
- RuntimePayload.error 可选 diagnostics: NativeErrorDiagnostics 与 diagnostics_state: 'invalid'。validateRuntimeEvent、decodeWorkerFrame、scripts/testing/local-pool-protocol.ts 的 decodeLocalDriverFrame 消费规范化结果。
- services/gateway/src/service/native_error.rs：project(payload: &Value) -> NativeErrorProjection，state 为 available / unavailable / invalid，details 为已校验摘要或 None。

### 3. Contracts

- 摘要固定 schema_version=1、stage、causes、chain_truncated、cycle_detected、inspection_failed 六字段。stage 为 input / context / construction / dispatch / response_headers / response_body / unknown，来自实际操作边界。
- causes 含根错误在内最多八层，每项仅 name/code。两个字段按固定白名单投影，未知值为 unknown。忽略任意 message、stack、URL、聚合 errors 数组及扩展属性；getter 失败标 inspection_failed，访问集合检测环，超限标 chain_truncated。
- TypeScript 先校验基础错误及请求归属，再重建白名单 error 载荷。非法摘要移除并标 diagnostics_state=invalid，原 code/status 保留；所有解码消费者必须交付返回值，不能只验证再转交原帧。
- 旧事件缺省诊断保持原形状，Rust 显示 unavailable。显式失效标记或不合法摘要显示 invalid；Rust 独立校验字段、枚举及规模后才复制摘要，业务响应与单次提交语义保持原合同。
- account-sender 默认 info、JSON、无 ANSI，支持 RUST_LOG；native_error_event 记录 job/attempt、worker/PID、account_id、generation、diagnostics_state、error_stage、安全摘要及原错误 SHA。网关提交日志提供根请求到 attempt 的关联。worker stdout 仅传私有协议，sender 日志沿 Docker 既有轮转保存。
- TS/Rust 的枚举目录和实际摘要用 services/gateway/tests/fixtures/native-error-diagnostics.json 交叉验证。完整新摘要需构建并接纳配套内核，固定 SHA、签名及 TLS 探针准入仍沿发行合同。

### 4. Validation & Error Matrix

| 条件 | 诊断与业务行为 |
| --- | --- |
| 已知系统或 TLS 错误及 cause | 记录实际阶段与受控 name/code |
| 未知类型、未知 code、抛异常 getter、环或超长链 | unknown 或对应边界标记，最多八层 |
| 旧事件省略诊断 | 请求继续按原错误处理，Rust 记 unavailable |
| 原 422 附非法或未知版本摘要 | 保留 422 和原 code，移除摘要，标 invalid |
| 错请求/worker 归属或基础状态非法 | runtime_protocol，沿既有隔离收口 |
| 进程退役或目录清理 | 先记录普通日志，沿原规则清理私有目录 |

### 5. Scenarios and Examples

```json
{"schema_version":1,"stage":"dispatch","causes":[{"name":"TypeError","code":"unknown"},{"name":"Error","code":"ECONNRESET"}],"chain_truncated":false,"cycle_detected":false,"inspection_failed":false}
```

- 正常：管理员用网关根 request_id 找到 native_job_id，再查询 sender 的该 job、PID、阶段和 cause。
- 边界：旧内核没有摘要，明确显示 unavailable，保留原错误状态。
- 错误用法：因诊断损坏把 unsupported_parameter/422 改为 runtime_protocol/502，或只校验后转发原帧。正确做法：保留基础业务错误并交付规范化后的失效标记。
- 错误用法：将任意 error.message/stack 或原 cause 对象写入普通日志。正确做法：在提取和消费两个边界分别作有界白名单投影。

### 6. Tests Required

- tests/unit/native-error-diagnostics.test.ts：秘密、getter、撤销代理、环、八层边界、真实 fetch 超时、共享目录、新旧事件、失效标记跨边界保持、基础状态及归属拒绝。
- tests/integration/control.test.ts：实际共享解码器到控制 API 及日志库，非法摘要保留 422/code、一次调用且私有扩展不落盘。
- tests/native/native.test.ts：实际固定原版在离线回环复现构造失败、代理拒绝、连接拒绝、提前关闭和 TLS 错误；核对阶段、错误码与发送计数。
- gateway 的 native_error、native_runtime 定向测试及 tests/sender_logging.rs：独立拒绝非法摘要、记录关联字段、旧内核降级、真实入口 JSON 日志和 RUST_LOG 过滤。


## Scenario: CRIU 模板与恢复失败诊断

### 1. Scope / Trigger

- `native/criu/controller.py`与`supervisor.py`的模板建立、恢复及交接失败需要在原清理前保留受控证据。复用`/var/lib/ccrb-criu`原root私有持久挂载，诊断不改变原IPC、唯一业务投递、截止、预算或回退合同。

### 2. Signatures

- `diagnostics.FailureDiagnostic(root:Path, operation:str, template:str|None=None, worker:str|None=None, instance:Path|None=None, stage:str='unknown', criu_returncode:int|None=None, log:Path|None=None)`跟踪实际操作边界。
- `FailureDiagnostic.report(error:BaseException, *, supervisor:bool=False)->None`尽力保存受控摘要；supervisor模式写本实例副摘要，controller模式聚合并留存。
- `Controller.run(arguments:list[str], timeout:float, diagnostic:FailureDiagnostic|None=None)->None`为异步内部方法，可将实际CRIU退出码写入上下文，原非零退出错误保持`RESTORE_CRIU_FAILED`。
- `log_evidence(path:Path)->list[dict]` 读取固定操作日志并生成白名单摘要。AGY 控制器在真实 `dump` 或 `restore` 非零退出时调用同一解析器。

### 3. Contracts

- 摘要字段精确为`schema_version/at_ms/operation/stage/exception_type/errno/reason/template/worker/instance/criu_returncode/process_returncode/source/log_status/log_evidence/upstream_status/upstream`。`schema_version`严格整数1；`at_ms`为0至2^63-1的严格整数；`operation`为template或restore。
- `stage`、异常名称及reason按`diagnostics.py`中的`STAGES/EXCEPTIONS/REASONS`白名单投影；未知阶段为unknown，未知异常为UnknownError，非白名单原因为RESTORE_OPERATION_FAILED。标识仅接受规范UUID，其余为null。errno仅接受严格整数1至4095，其余为null；两个退出码字段为null或严格整数-255至255，非法副摘要拒绝。
- `source`仅为null或`{module,line}`，模块来自`PYTHON_MODULES`，行号为1至10^7严格整数。禁止复制异常原文、命令、stderr、traceback正文、完整路径、环境、配置、凭据及业务正文。
- 固定当前操作的dump.log或restore.log只读取最多16KiB尾部。`log_status`为not_applicable/available_tail/missing/invalid；`log_evidence`最多8项，精确字段为`{level,category,module,line}`。level为error/warning，去重后错误优先；category来自`CATEGORIES`或unknown，模块来自`CRIU_MODULES`或null，未知模块的行号为null。分类只表示日志线索。
- AGY 固定输出 `{layer:'agy_criu_controller',stage:'dump'|'restore',criu_returncode,log_status,log_evidence}`，在临时快照目录回收前写一条日志。原 `AGY_CRIU_DUMP` 或 `AGY_CRIU_RESTORE` 仍沿私有连接投影。`fsnotify.c` 的 `Can't dump that handle` 归类为 `file_handle_unresolved`。
- supervisor在原异常继续传播前排他写`<instance>/failure.json`。controller在原finally清理前读取并验证副摘要，记录自身阶段与异常，并以`upstream`保留首个上游摘要。`upstream_status`为not_applicable/available/missing/invalid；最多一层，必须为同instance的restore摘要，内部upstream_status必须为not_applicable；拒绝额外字段、重复JSON键、跨实例及递归嵌套。
- controller留存至`/var/lib/ccrb-criu/failures/<UUID>.json`，最多32条、每条8192字节。写前验证既有记录，满32条时先删除at_ms最旧的受控记录。目录0700、文件0600且归当前受信任UID，生产为root；逐级O_NOFOLLOW打开目录，文件要求常规、单链接、受控名称与有效内容。外来或损坏内容使本次留存失败，保留原文件。
- 发布使用同目录排他临时文件、完整写入和排他硬链接，随后清理临时文件。controller普通日志为`{layer:'criu_failure',persistence:'saved'|'DIAGNOSTIC_STORE_FAILED',diagnostic:<摘要>}`；提取失败仅输出固定`DIAGNOSTIC_CAPTURE_FAILED`。正常成功路径保持原流程。

### 4. Validation & Error Matrix

| 条件 | 诊断与原流程 |
| --- | --- |
| CRIU非零退出后报告EOF | 上游criu_restore、CRIU_EXIT_NONZERO及实际退出码与控制器report_decode分别保存 |
| dump/pipe/namespace/映像核验失败 | 记录实际stage、受控异常及可用errno，原异常继续传播和清理 |
| 日志不存在/非法权限、链接或归属 | log_status为missing/invalid，原异常继续处理 |
| 副摘要缺失/损坏、超限或实例不符 | upstream_status为missing/invalid，保留控制器自身摘要 |
| 留存目录不安全、记录损坏或写入失败 | DIAGNOSTIC_STORE_FAILED，原异常与finally继续 |
| 诊断提取或普通日志输出失败 | 固定故障标记或尽力结束诊断，原清理与回退继续 |
| asyncio.CancelledError或精确ValueError('RESTORE_CONNECTION_CLOSED') | 跳过失败摘要，沿原取消和连接关闭清理 |

### 5. Scenarios and Examples

```json
{"level":"error","category":"unexpected_eof","module":"protobuf.c","line":72}
```

- 正常失败：CRIU4.2的`Unexpected EOF`在protobuf.c:72归类为unexpected_eof；控制器report_decode摘要保留upstream.criu_returncode=1，实例清理后全局摘要仍可读。
- 边界：日志尚未创建时明确标missing；第33份摘要触发受控轮换，保留数量仍为32。
- 错误用法：把控制器JSONDecodeError直接作为底层根因，或保存原始异常和日志行。正确处理：分别核对upstream和派生错误，只输出白名单源码位置与分类。
- 计时：后台spare总耗时包含失败恢复及普通exec回退。有空闲worker时checkout直接取用；空闲耗尽后等待spare的时间计入checkout/prepared。后台CPU竞争按实测评估。

### 6. Tests Required

- `native/criu/test_diagnostics.py`：敏感消息、路径、命令与输出过滤，未知值/严格整数范围，真实CRIU EOF分类、16KiB尾部与最多8项、32条轮换和权限、排他副摘要、损坏/重复键/嵌套/跨实例、链接/硬链接/FIFO/归属、父目录链接、写入失败与FD清理、正常取消及日志输出故障。
- `native/criu/test_controller.py`：模板失败、部分管道/launch失败、报告EOF与监督进程首错关联、诊断写入失败后原errno和FD清理、模板撤销及实际退出收口。
- `native/criu/test_agy.py`：真实子进程非零退出时保留阶段、原退出码、`file_handle_unresolved` 和白名单行号，日志中的合成秘密不进入输出。
- `scripts/criu/test_build.py`：新增模块进入导出、镜像source-manifest及打包画像，正式源码与分发输入逐文件摘要一致。
- 隔离链路：真实CRIU非零退出与空报告，实例清理后仍有上游摘要；后续成功恢复、独立会话/TLS、取消、控制器强退与重启清理，以及普通exec回退每笔一次模拟POST。生产部署后核对自然故障事件及私有摘要。
