---
applies_to: [services/orchestrator/agy_environment.py, services/orchestrator/agy_runtime/**]
triggers: [AGY账号运行环境, Gemini业务接入]
---

# AGY 账号运行环境与 Gemini 业务接入（核心契约）

## Scenario: AGY账号运行环境与Gemini业务接入

### 1. Scope / Trigger

修改AGY公共Gemini路由、账号发送器、原生适配、环境维护、资源或交付时适用。实现入口为gateway的gemini/runtime_transport/agy_runtime、orchestrator的agy_environment及agy_runtime包。管理凭据的唯一所有者继续遵循[AGY凭据合同](../../archive/agy-credential-contract.md)。

### 2. Signatures

- 公共GET `/v1beta/models`，POST `/v1beta/models/:model:generateContent`及`:streamGenerateContent?alt=sse`。令牌接受x-api-key、x-goog-api-key、Bearer或query key；不同来源冲突及重复query key拒绝。
- Gemini生成可用基础模型名配 `generationConfig.thinkingConfig`。`thinkingLevel` 接受 `MINIMAL`、`LOW`、`MEDIUM`、`HIGH`、`XHIGH`，大小写不敏感。`thinkingBudget` 接受整数 `-1` 或非负值。`includeThoughts` 接受布尔值，响应保留原生 Part。
- 账号发送器POST `/internal/agy/prepare`、`/internal/agy/generate`、`/internal/agy/tools`，复用Bearer、TransportBinding、原请求ID和截止校验；只接受冻结的POST `https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent`目标。
- `AgyAccessSnapshot`为account_id、credential_generation、access_token、expires_at、email，拒绝refresh_token。`AgyToolCompletion`为request、api_token_id、previous_request_id、body；旧工具控制不携带凭据。
- `agy_runtime.tool_schema.normalize(schema, path='', changes=None)` 返回独立工具 Schema，接收 `functionDeclarations[].parameters` 与 `parametersJsonSchema`。`changes` 可记录 `{path, action}`，原工具定义保持原样。
- `AgySenderConfig`包含protocol_version、完整source_sha256、module_root、binary_path、work_root、max_workers和memory_mib。原生V1使用协议1，内部监督信封schema_version=1，命令submit/prepare/finish_tools/status/cancel/shutdown，事件持续到job_finalized。V2配置和回执见[候选登记与改选](./v3-agy-candidate-and-homoglyph.md#agy-candidate-selection)。
- AGY 1.5.20 私有 `status` 增加 `retirable: bool`、`jobs: int`、`controls: int` 和 `supervisor_rss_bytes: int | null`。RSS 采用字节，活动、已分配、可复用空闲和工具等待沿各自计数。
- AGY 监督器 `restore.failure` 和环境摘要 `criu.failure` 可包含 `{stage:string,reason:string}`。`agy_runtime.criu.read_failure` 核对允许的阶段和原因组合。历史回执可省略该字段。
- `AgyController(sender, root, criu, work_root)` 由可信入口传入 `agy.work_root`，在账号发送器容器内处理已核验的观察器与原生进程。
- `native_event.event.control_http_status` 是可选整数，记录失败终态已收到的 AGY 控制 HTTP 4xx/5xx。旧内核可省略该字段。Gemini 公开 `error.code` 使用已核对的状态码。
- 追加`bench.agy-environments.5`：platform_api_environments以唯一gateway_account_id及唯一environment_id绑定现有account_environments，platform固定antigravity。AGY环境account_id为空，名称采用`agy:<gateway-id>`；历史基线保持冻结。

### 3. Contracts

- 候选复用API令牌账号白黑名单、平台、active、凭据ready、已观测model_mappings、冷却、原队列/RPM/并发许可和维护门禁。AGY 默认使用已登记的 1.5.20 V2，现役显式选择按[登记与改选](./v3-agy-candidate-and-homoglyph.md#agy-candidate-selection)使用对应后端。公开名与原生 MODEL_* 或整数 ID 由受信目录映射。
- 待分配或执行的作业、控制命令、活跃或空闲原生进程、退出中的原生进程、模板及尚有效的内存工具回执都保护监督器。彻底清空后才回复 `retirable=true`。停止回执及按需重建的宿主约定见[AGY 跨模型进程复用与 CRIU 启动](../../gateway/backend/service-prewarm-and-criu.md#scenario-agy-跨模型进程复用与-criu-启动)。
- 发送器以 `python3 -B -P` 启动监督器并设置 `PYTHONDONTWRITEBYTECODE=1`。V1 同样用 `-B -P` 启动其 Python 子进程。V1 超 256 MiB 的非模板空闲 Python 子进程经锁外探测、锁内复核占用及最近使用时间后，锁外关闭。物理名额在真实关闭后归还。
- 公共目录把令牌可见且可用的 `gemini-*` 模型的 `low`、`medium`、`high`、`tiered`、`xhigh` 后缀版本合并为一条基础名称。相同基础名称跨账号去重。Claude、GPT 和管理端账号原生目录保留实际名称。
- 带档位的 Gemini 名称仍按完整名称匹配。基础名称显式给出有效档位时先匹配该档位，再匹配真实的同名无后缀型号。`thinkingLevel` 优先于 `thinkingBudget`，`MINIMAL` 视为 `low`，预算 `0–1024`、`1025–8192`、`-1` 或 `8193` 及以上分别对应 `low`、`medium`、`high`。省略档位时先找真实同名型号，再按 `high`、`medium`、`low`、`tiered`、`xhigh` 匹配目录。相同优先级继续按原账号负载排序。
- 基础名称和变体都只从令牌权限内账号的真实目录映射到原生执行 ID。目录存在且没有有效映射返回 Gemini 404。当前令牌无可见目录或已知模型暂不可用时沿原 503 路径。网关在原始入站采集后消费 `thinkingConfig`，通过已有私有协议发送目录型号及其执行 ID。请求诊断保留客户端模型名和实际提交的原生 ID，认证恢复和工具续轮沿用选定型号。
- 1.5.20 的 V1、V2 接收 `temperature`、`topP`、`topK`，分别记录 `policy=native_default`。V1 将 `maxOutputTokens` 映射为原生 `maxTokens`，V2 记录交互 CLI 使用原厂上限。工具、签名及其他输入继续按实际能力校验。原生V1的SSE即时交付首个 `functionCall` 前的源帧。原生确认工具轮待回填后，网关登记归属，将缓冲的后续帧聚合成一条 SSE 事件，按原顺序保留 Part、签名、终态和用量。非流式沿同一执行路径聚合 Parts、未知扩展及 usage。禁止伪造 STOP、[DONE] 或成功用量。
- 外部小写 web_search 的无属性限制空声明补字符串 query。显式字段和闭合 Schema 保留。入站采集保存实际客户端正文，原生 MCP 列表与出站参数一致。
- 数组 `items` 缺失、为 `null`、`true` 或裸 `{}` 时，规范化为 `{"anyOf":[{}]}`，使 AGY 1.5.9 出站包含 `items:{}`。`items:false` 以 `maxItems:0` 表示。`prefixItems` 与旧式 `items:[]` 投影为单个元素 Schema，闭合元组保留 `maxItems` 上限，已有更小上限优先。原生接口按统一元素 Schema 表达元组，位置约束会丢失。工具调用和结果仍使用原 JSON 值。字符串 `const` 与已有 `enum` 取交集并输出单值 `enum`。
- 已退役的 1.5.9 请求观察器保留历史审计身份。原生路由为0xa098532，channelModelResponseStream.Receive接收返回位置0x95d1e90，遥测0x89ed91f，codeassist Scanner栈检查后0x95f3212。Receive在AL给出接收结果、RCX给出已核对的GetChatMessageResponse。Scanner原块先私有归档，再解开SSE及response信封。EOF保留错误未知标记，业务成功同时要求源finishReason/安全拦截终态及真实控制RPC成功。部分文本、usage或通道关闭单独出现均不算成功。
- 管理侧锁内冻结ready状态和AT-only快照。新代采用新worker，最高代次单调，同代不同AT拒绝；旧在途及原工具轮保留归属。工具结果匹配调用方、账号、原历史和函数身份，先回填原MCP并收口，再读当前ready快照开始下一模型轮。concurrency=1复用原许可；pending/reconcile期间可独立收口旧工具，普通发布继续关闭。同结果回执仅在原截止内幂等，副作用只回填一次。
- 同轮多个 `functionCall` 可使用同一函数名。原生 ID 复用时按真实规划器和步骤位置路由结果，公开 ID 保持唯一。相同观察身份的重投只处理一次。不同源块的相同调用按原生真实步骤数核对。先为带 `functionResponse.id` 或使用已支持 ID 别名的结果保留对应位置，支持反序回填。其余结果按出现顺序与同名组内尚未匹配的调用依次配对。不同函数名的结果可以交错。要求整轮数量一致、每个调用至多匹配一次，原生回填与历史步骤按原调用顺序消费。活跃续轮继续核对完整原历史、调用 ID 与名称。带 ID 的调用接受客户端补全的默认参数：1.5.20 V2 监督器在工具等待事件声明 `native_tui_tool_client_args=true`，`_tool_results` 经 `_native_model_turn` 按原 ID 与名称还原参数后核对模型消息，热续与停放冷回填相同；未声明的内核由网关还原原参数后再回填。省略 ID 时仍核对参数。历史导入可从连续用户内容收齐同一批结果。
- 导入历史时，模型轮开头的空 `{}` 可作为一个或多个连续 `functionCall` 的占位，实际调用保留原 Part 下标。相邻用户轮以 `call_<数字>` 作为结果名回填多个同名调用时，数量须相等、整组省略显式 ID、每个别名在历史中唯一，并与函数名及已有 ID 区分。按同名组内顺序恢复调用与结果的 ID，保留原入站内容。需要交给当前等待方的异名并行结果按原回执核对。最后一条模型消息之前的工具轮视为已结束。旧单调用和单结果都省略 ID 时可按唯一关系导入。旧批次配对有歧义时按原角色、顺序和正文将调用与结果作为历史数据送给模型。回归 `test_parallel_history_placeholder_and_numeric_result_aliases` 核对原历史位置、参数、ID、结果和冲突拒绝。
- `native_history` 转换 `model.parts` 的 `[{}, {"functionCall": …}]` 时跳过首个空占位。函数调用继续在 `parts/1` 校验，缺省调用 ID 使用原始内容和 Part 索引。续轮前缀、身份比较和诊断沿用原始入站正文。
- 唯一领取原工具轮时同时登记接续轮响应。重读须使用相同鉴权令牌 ID、公开模型和完整入站 JSON，并通过原账号的当前令牌范围检查。摘要对 JSON 对象键排序，保持数组顺序。若同时匹配不同的已登记工具轮，返回 `AGY_TOOL_RESULT_MISMATCH`。
- 并发重读跟随原生成，从首帧读取同一有序响应和终态。后续工具调用的归属先于工具帧登记。重读沿选定 sender 的 120 或 240 秒生成预算，独立于原生工具等待。共享帧缓存预算为 64 MiB，到期或维护排空清理，不持有账号许可、原生作业及凭据。发送前失败释放重读登记，原 MCP 回执可按原截止复用。进入发送边界后，匹配的物理收口证明允许暂时性失败以完整历史恢复一次。状态未知时保留原发送保护。
- 结果省略 `id` 且 `name` 等于原工具轮的真实调用 ID 时，若没有同名函数，网关按该 ID 匹配。确认完整原工具轮后，向发送器提交的历史为对应调用和结果补真实 ID，并为结果恢复函数名。如果结果使用显式 ID 且客户端历史省略了对应调用的 ID，发送器历史也补入已核实的 ID。已归一化的前缀跨轮复用，公开入站诊断、网关归属和幂等回执比较使用客户端原始正文。
- 公共生成在原账号刷新锁内要求 AT 剩余有效期超过 550 秒。该值保留 AGY 1.5.9 的 310 秒断网启动实测余量和原生请求最长 240 秒预算。有效期不足时，由管理侧按原代次流程续期后再发布 AT-only 快照；在途工作继续使用自己的快照。
- 监督器将请求墙钟截止转换为单调截止，接收剩余时间范围 `(0,125]` 秒用于 120 秒准备与旧生成。双方声明支持新预算的生成可接纳 245 秒并钳制在 240 秒。1.5.20 V2 投影生成以已登记内核的 `tui_stream.TUI_STREAM_SECONDS`（1800 秒）作为 `validate_submission(generation_seconds=...)` 的上限；镜像标签 `vibebench.agy-tui-stream-seconds="1800"` 与内核文件同时存在时，绑定附 `agy_tui_stream_seconds=1800`。镜像标签 `vibebench.agy-auto-compact-protocol="1"`、V2 后端与已选内核清单中的 `auto_compact.py` 同时存在时，绑定附 `agy_auto_compact_protocol=1`，网关据此下发账号自动压缩阈值；V1 内核不附该能力位，详见 [AGY 账号自动压缩阈值](../../gateway/backend/service-agy-messages-and-websearch.md#scenario-agy-账号自动压缩阈值)。安全出站使用本次进程收到的原单调截止。`Supervisor.acquire(value, until)`在选择及创建worker前复核截止，旧代关闭后重新检查；`Worker.start(until)`在Popen前再次复核。退役计入原请求耗时，过期返回 `request_deadline_exceeded`，停止新代创建及原生启动。
- 仅源错误code=401/status=UNAUTHENTICATED且没有候选及usage时参与有界恢复；须尚未交付、无工具结果历史、原作业实际收口、同账号ready新代且AT改变，最多一次。容量/控制失败、SSE首帧后、取消或过期均不重放。
- 控制响应头已返回 4xx/5xx 时保留状态码，错误正文解析失败时同样适用。普通 HTTP 和 SSE 首帧前用该状态结束请求，已开始的 SSE 通过尾帧 `error.code` 交付同一状态。尝试记录使用真实控制状态和 `native_control` 阶段，根记录保留实际客户端 HTTP 状态。已确证的上游配额 429 优先，已保留的成功结果继续按成功收尾。
- 原生控制关闭失败时，结果保留要求同一模型调用的完整 EOF、可交付候选、可核对用量及交付链完整。`STOP` 要求可见文本和完整常规计数。`MAX_TOKENS` 可保留文本、思考文本或内联媒体。省略 `candidatesTokenCount` 时，以合法的 `promptTokenCount`、`totalTokenCount` 和正数 `thoughtsTokenCount` 核对截断结果，原用量字段按源帧交付。源错误、待续工具、未确认归属、交付失败及缺少 EOF 继续进入原错误路径。
- 保留截断结果时完成事件使用 `finish_reason=max_tokens`，并记录已知 `observed_control_http_status` 和 `control_recovery=kept`。控制失败的工作进程仍按原路径排空和退役。原生控制成功且轨迹确认 `CASCADE_RUN_STATUS_IDLE` 时，结果可按既有工作进程轮换条件复用热进程。主调用的 `STOP` 或 `MAX_TOKENS` 配合 EOF 为独立旁路调用提供隔离依据。
- 1.5.20 V1 在账号内共享已核验的封存映像，解码计数、分发大小、各进程 RSS/PSS/USS 与 cgroup 独立展示。max_workers等于账号concurrency，范围1..64，跨模型和凭据代次共用物理上限。有限sender RAM为512+256×workers MiB，network 256MiB、CLI至少512MiB，总量受原预算约束。零沿明确无限策略。
- AGY 启动快照与同身份热进程分别回收。快照占用原缓存池名额，优先复用正在运行的热进程。控制器在线时，`restore.state` 的 `waiting` 表示尚无快照，`preparing` 表示后台准备中，`ready` 以当前代次的可恢复快照为准。准备失败以 `unavailable` 和 `template_failed` 表达，普通启动继续可用。
- 文件型模板观察器使用同一个 `/proc/PID/exe` 文件描述符核对实际文件身份和完整 SHA256。通过短暂的私有不可读映射取得内核报告的背板设备号和 inode，再按该组合核对目标进程映射。封存 memfd 按原设备号和 inode 核验。启动和恢复均要求唯一零偏移基址、非可写共享映射和四个固定指令指纹。模板启动固定 `GODEBUG=multipathtcp=0`，使当前 CRIU 4.2 能保存 AGY 的监听套接字。
- 保存时从已核验内核的实际父监督进程读取 `TMPDIR`，要求其为 `<agy.work_root>/<代次ID>`。内核的 `TMPDIR` 必须是该代次下的 `state/workers/<worker ID>`。两个 ID 均为 32 位小写十六进制，worker 工作目录须为实际目录且路径解析结果一致。将该目录传给 CRIU `--irmap-scan-path`，以定位绑定挂载里的 inotify 对象。快照保存后通过原生进程的 pidfd 回收由本容器 PID 1 接管的退出子进程，使原进程组 ID 可用于恢复。
- 模板和恢复失败在原 worker 清理前记录阶段和白名单原因，普通回退继承原单调截止。仅同一凭据代次的真实失败进入监督器状态，模板成功或凭据换代清除旧诊断。管理端在环境、代次、模块根和新鲜度核验后投影白名单诊断。原始异常路径、令牌及正文留在诊断字段之外。
- cgroup v2读取memory.max、memory.current、memory.peak和memory.swap.current；v1支持memory子目录或挂载根的memory.limit_in_bytes、memory.usage_in_bytes、memory.max_usage_in_bytes，memory.memsw.usage_in_bytes减RAM占用才是swap。v1限制大于等于2^60沿既有规则按无限处理；缺失/损坏为未知，监督器与冻结RAM不一致时拒绝，不能把未知当作无限。
- 请求模块根按[登记与改选](./v3-agy-candidate-and-homoglyph.md#agy-candidate-selection)绑定。共享runtime_files位于/usr/local/bin，监督器和worker冻结所选模块根与共享搜索路径。AT HOME随worker私有发布，退役删除。采集复用账号开关与HTTP日志模式，长期有界脱敏快照位于flows/api/agy-prepared，原始执行材料沿临时worker目录和关闭清理。历史已退役采集保留七天。统一容量、内部旁路及读取合同由网关settings-database的AGY请求记录场景持有。普通输出采用有界匿名暂存，私有事件读取按帧及总字节控制背压。
- 旧工具和实际Root active纳入维护/升级排空。未知退出阻止新准备，显式对账停止本环境三角色后只清派生缓存和AT副本，保留权威凭据及身份。
- 原厂 CLI 日志：`clear_work_copies` 删除工作区前先调用 `agy_cli_logs.archive(root) -> int`，扫描 `runtime/native/agy` 与 `runtime/native/agy-tui-sessions` 下的 `.gemini/antigravity-cli/log/cli-*.log`（`os.walk(followlinks=False)`，末级以 `O_NOFOLLOW` 打开且须为普通文件），去掉 `file_watcher.go:` 行后 gzip 归档到 `runtime/agy-cli-logs/<YYYYMMDD>/<来源目录摘要16位>-<原文件名>.gz`，目录 0700、文件 0600，归档沿用原日志修改时间，同目录 `index.jsonl` 记录 `file`、`source`（相对环境根）、`bytes`、`modified_at`。单文件最多读 64 MiB、单行 64 KiB，超限写截断标记。保留 7 天、总量 256 MiB，超量先删最旧归档。归档目录不挂载进发送器；归档失败只记警告，不阻断清理。日志不含令牌，只有账号邮箱。环境维护回执核对expected_generation；读取不唤醒，UI轮询保留草稿和焦点。存在AGY映射时目标control/account都须声明agy-runtime-protocol=1。

> 校验矩阵、场景示例与必需测试见 [v3-agy-runtime-tests.md](./v3-agy-runtime-tests.md)。
