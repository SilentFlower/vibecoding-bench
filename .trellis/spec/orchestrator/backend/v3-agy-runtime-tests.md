---
applies_to: [services/orchestrator/agy_environment.py, services/orchestrator/agy_runtime/**]
triggers: [AGY运行环境测试, Gemini验收]
---

# AGY 账号运行环境与 Gemini 业务接入（校验与测试）

> 承接 [v3-agy-runtime-core.md](./v3-agy-runtime-core.md#scenario-agy账号运行环境与gemini业务接入)。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| CLI 日志为链接、非普通文件或读取失败 | 跳过该文件，其余照常归档，工作区照常清理 |
| 缺失/禁用令牌 | 401，账号许可不进入业务 |
| 冲突key、未知输入、当前回填写错调用方或 ID、当前回填找不到唯一归属 | 受控 400，拒绝发送或回填 |
| 活跃回填缺项、重复或未知 ID、剩余调用与无 ID 结果的工具名不能完整配对 | 400 `AGY_TOOL_RESULT_MISMATCH`，零模型提交 |
| `user` 内容含 `{}`，或 `model` 内容含其他形状的空 Part | `invalid_gemini_part`，错误路径保留原始索引 |
| 完整正文相同且响应仍在原截止内 | SSE 或 JSON 交付原响应，零额外回填和发送 |
| 已受理响应无法保留完整帧 | 重读返回 503 或 SSE 错误帧，首笔交付继续 |
| Gemini `thinkingConfig` 形状、档位、预算或字段无效 | 400 `INVALID_ARGUMENT`，零发送 |
| 字符串 `const` 不在同字段的 `enum` 内 | 400 `AGY_UNSUPPORTED_INPUT`，私有校验为 `invalid_tool_schema`，零发送 |
| 已有令牌可见目录，公开模型无对应映射 | 404 `NOT_FOUND`，提示读取 `GET /v1beta/models`，零发送 |
| pending/reconcile、旧凭据代次或无确证错误状态的原生失败 | 受控503，保留原请求归属及实际入口计数 |
| 原生终态失败，控制 HTTP 状态为 4xx/5xx | 保留原码。SSE 已发首帧时 HTTP 状态保持 200，尾帧 `error.code` 为原码 |
| 可信源 `MAX_TOKENS` 和模型 EOF 已交付，控制面返回 500 | 返回原截断内容与用量，Messages 终态为 `max_tokens`。控制 500 仍保留在诊断中，工作进程按失败路径退役 |
| 源只有文本或usage、缺少源终态 | 原生流不完整。已有控制错误码时保留原码，其他情况沿503路径 |
| v1/v2合法有限或明确无限预算 | 按冻结值准入；未知/不匹配拒绝 |
| 公共断连、原截止到期 | 精确取消原作业，活动保持到实际收口后释放 |
| 准入时、旧代收尾后或Popen前原截止已过 | `request_deadline_exceeded`，停止后续建代或启动副作用 |
| 监督器异常或旧镜像缺协议 | 待对账或拒绝升级，不自动重放未知请求 |
| 文件型映像的 `stat` 与目标映射设备号不同 | 依据已核验文件描述符的实际背板身份核对映射。无法确认背板、出现多个零偏移基址或可写共享映射时拒绝模板 |
| worker 目录越界、跨父监督代次、使用同名链接或无法核对 | 拒绝本次快照，沿原普通启动路径处理 |
| 当前代次模板保存或恢复失败 | 保留受控阶段，沿原截止普通启动。原生业务仍只提交一次 |

### 5. Scenarios and Examples

模型聚合示例。账号目录中的 `gemini-4-neon-low` 和 `gemini-4-neon-high` 对外列为 `models/gemini-4-neon`。客户端向 `/v1beta/models/gemini-4-neon:generateContent` 提交 `"thinkingConfig":{"thinkingLevel":"LOW"}`（放在 `generationConfig` 内），网关从该令牌允许的账号中查找 `gemini-4-neon-low`。如果目录只有两个带后缀的条目，`MEDIUM` 请求返回 404，客户端可选择目录实际支持的档位。

嵌套筛选数组示例。`{"type":"array","items":{"type":"array"}}` 的内层数组需经归一化补 `items`。直接补裸 `{}` 会被 AGY 序列化省略。使用 `{"anyOf":[{}]}` 可保留出站字段，`["count",">=",7]` 和 `["ready","==",true]` 的值类型维持原样。

控制错误示例。V1 的 `SendUserCascadeMessage` 失败沿控制响应状态投影。V2 内部控制接口的 HTTP 400 对外为 502。受信模型源的协议拒绝沿模型状态投影。原生流断开且缺少模型终态时按未知错误路径返回可重试状态。

正常：Gemini工具首轮返回真实functionCall并保留原许可；管理侧发布AT2后，调用方带原历史和functionResponse续轮，原AT1 worker完成真实MCP回填，下一模型由AT2 worker执行。边界：管理侧reconcile时先完成旧工具并保留原截止内回执，恢复ready后继续；资源无限必须有真实cgroup依据。

同轮调用 `Lookup(a)`、`Read(b)`、`Read(c)`、`Read(d)` 时，首条工具 SSE 的候选内容包含全部四个调用。省略 ID 时可按 `b`、`c`、`d`、`a` 回填。`Read` 组三项也要反序时，应在结果里携带真实调用 ID。混合回填时，较晚出现的显式 ID 优先领取对应调用。把真实 ID 放在结果的 `name` 时，可从已登记的工具轮恢复对应函数。重复使用同一 ID 或缺少一条结果时返回 400。

旧批次里三次调用涉及两种工具，三份结果只有各自的数字别名时，后续新问题仍可生成。模型侧能读到三组调用参数和三份原始结果，各条标明归属未知。仅在尾部工具结果后附言仍属于当前回填。

历史第 273 项为 `{"role":"model","parts":[{},{"functionCall":{"name":"Lookup"}}]}` 时，缺省 ID 为 `gemini-history-273-1`。工具续轮应保留已提交的历史前缀。客户端移除前缀中的 `{}` 会改变续轮身份，按历史不匹配拒绝。

重试边界：客户端使用同一份工具回填正文并发重试，重读原响应中的下一轮工具 ID。对象字段重排仍匹配同一响应。将同一正文转给新的模型生成会产生不同的工具轮归属，重试应在原截止内读取已登记响应。

错误用法：以HTTP 200、Go RPC返回或EOF认定部分文本成功；正确处理是同时验证源终态和控制终态。错误用法：用发送器替身的通过结果宣称原生OAuth业务已验证；正确处理是独立运行固定原版、本地TLS及真实MCP闭环。真实Google身份、目录接受性及跨实际到期仍由具备授权账号和独立预算的后续验收承接。

截止边界：旧代退役消耗剩余时间后，应使用原单调截止拒绝下一代。错误用法是收尾后重新给满预算或启动已过期进程；正确处理是继续沿用原 `until`，在建代和Popen前独立复核。

凭据边界：AT 剩余 299 秒时，固定原版断网启动报需要登录，剩余 310 秒时实测就绪。公共入口通过管理侧提前换代，首次模型提交使用新快照。

诊断示例。实际观察器未取得合格的目标映射时，可报告 `{"stage":"observer_start","reason":"execution_mapping_missing"}`。单凭 inode 或 `stat` 的设备号判断 OverlayFS 映射会产生错误准入判断。使用同一已核验文件描述符取得实际映射身份。

绑定挂载中的文件句柄无法直接打开时，将当前代次的 `state/workers/<worker ID>` 交给 CRIU 查找 inode。按平铺的 `<agy.work_root>/workers/<worker ID>` 校验会拒绝正式发送器创建的目录。恢复需复用原进程组 ID。保留已退出的原生子进程会占用原进程组 ID，退出时按保存前取得的 pidfd 回收。

### 6. Tests Required

- `test_agy_cli_logs` 核对清理前归档、去噪、链接与非日志文件跳过、权限、索引、重复归档去重、过期整天删除和总量按日志时间先删最旧。

- `test_closed_tool_batch_allows_a_new_question_and_preserves_the_caller_body` 核对旧单调用、拆行多结果及后续真实回填。`verify_closed_tool_history` 从公开入口核对原生模型实收的角色、参数、结果顺序与最新问题。
- `test_agy_runtime`、`test_agy_supervisor`、`test_agy_environment`覆盖AT-only、参数、目录、帧/签名、终态、代次/工具、v1/v2有限/无限/未知预算、环境归属与维护。
- `test_agy_runtime` 覆盖两种工具声明、嵌套缺项、两种元组、字符串常量与 `enum` 冲突及重复归一化。固定原版回环断言实际出站的内层 `items`、元组长度上限、单值 `enum`，并核对工具调用保留数字及布尔值、结果完成回填。
- `test_agy_runtime` 验证已观测控制状态、非法 JSON 响应与成功结果保留。`verify_agy_gemini.py` 验证普通 HTTP、SSE 首帧前后与尝试记录的状态，覆盖 200 和旧内核字段缺失的503兜底。固定原版回环验证非法工具正则导致的控制500及零模型提交。
- `test_model_result_survives_only_post_stream_control_failure` 覆盖文本、纯思考、无候选计数、内联媒体及非法用量的 `MAX_TOKENS`，核对源帧、单次提交、诊断及退役。`test_isolated_calls_do_not_change_completed_tool_stream` 核对主轮 EOF 后的独立调用隔离。
- `test_agy_supervisor`覆盖已过期准入、旧代关闭耗尽截止以及真实Worker.start过期；分别断言worker创建为0、新代启动为0及Popen调用为0，均返回 `request_deadline_exceeded`。
- AGY 文件型模板应在普通业务权限的隔离 OverlayFS 上实际保存并恢复，核对首笔合成请求、原生 PID 和唯一提交。另验普通 memfd、错误文件身份、恢复失败及凭据换代。`test_agy_runtime`、`test_agy_supervisor` 和 `test_native_criu_settings` 核对阶段、原请求回退及旧代或非白名单原因的投影。
- `native/criu/test_agy.py` 核对正式监督代次布局、跨代目录和链接拒绝、文件句柄失败的脱敏摘要。在 Linux 6.1 的隔离 OCI 容器中使用账号工作目录与 CRIU 目录的绑定挂载，验证基线保存失败、修复后从同一 PID 恢复，以及保存失败、恢复失败、凭据换代各自只投递一次合成请求。授权现场验收时，用正式发送器的代次布局验证快照保存成功，实际模型请求须记录 `criu_restore` 并正常返回。
- Rust的runtime_transport单测覆盖精确AGY目标及CC路径隔离；agy_sender_test、gemini_account_test、gemini_contract_test、runtime_transport_test覆盖鉴权、绑定、权限、源聚合与取消。
- `verify_agy_gemini.py` 覆盖未知模型在流式和非流式入口返回 404、令牌范围外模型和未观测目录、已知模型暂不可用时的 503、临期凭据单次续期及有效期充足时继续复用。
- 同一断网探针核对公开 Gemini 目录跨账号去重、异平台名称保持、基础名和旧档位名实际发送的目录型号及原生 ID、显式档位隔离、工具续轮沿用型号和请求诊断保留原名。
- `verify_agy_native_loopback.py --image <明确测试镜像> [--loader-root <显式glibc目录>]`使用真实网关/SQLite/account-sender/监督器/原版和本地TLS/MCP；容器network=none、UID1001、根只读、零真实外部生成。一次性CA只挂验证容器系统信任根，正式配置无测试CA或跳过校验开关。断言参数实际出站、源usage、两代AT、并发1工具回填、同正文重读、64重复帧与SIGURG、截断/容量失败、断连取消、实际许可释放和共享映像。
- `verify_agy_native_loopback.py --parallel-tools` 模拟客户端读到首条工具 SSE 后断开，断言双同名调用以及 6、4、3 个调用连续三轮均完整交付，覆盖结果名称使用 ID、显式 ID 反序及部分结果保留 ID。用 `A、B、B、B` 调用与无 ID 的 `B、B、B、A` 回填核对真实出站参数和结果，并验证并发重读、对象键重排及重读后的下一轮。签名、源终态和用量沿原契约核对。缺项、冲突归属、跨令牌与原账号授权撤销返回 400，模型提交数保持不变。
- `test_agy_runtime` 核对分两段提交的混合历史、显式 ID 晚到、重复或未知 ID 拒绝，以及原 MCP 每个调用只回填一次。`test_agy_supervisor` 断言空闲回收同时保留同身份热进程和就绪模板。
- `test_agy_runtime` 用 293 条合成历史验证五个空占位、原始索引和工具配对。工具续轮核对显式调用 ID、旧式别名及前缀一致性。用户空 Part 与非法函数对象按实际位置拒绝。
- `verify_agy_native_loopback.py --tool-deadlines` 核对生成响应到期后的回执错误与下一轮长工具等待。`verify_agy_gemini.py` 核对发送前凭据对账、单次 MCP 回填与原失败终态。`gemini::replay` 单测核对原终态、有序多读者与容量回收。
- `verify_agy_runtime.py --native-image <明确镜像> --image-package [--crash]` 使用镜像登记的 1.5.20 V1，核对零模型准备、两代、单次映像解码及正常和异常物理退出。`verify_agy_gemini.py`继续单独标记发送器替身证据。`verify_agy_environment_ui.py`覆盖1440/720/390px及实际控件边界、草稿、焦点和离页清理。制品资源须从当前受管理源码构建。
