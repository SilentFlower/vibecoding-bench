---
applies_to: [services/orchestrator/agy_environment.py, services/orchestrator/agy_runtime/**]
triggers: [AGY 1.5.20候选登记, 改选, 系统文本同形体策略]
---

# AGY 1.5.20 候选登记改选与系统文本同形体策略

<a id="agy-candidate-selection"></a>

## Scenario: AGY 1.5.20 候选登记与改选

### 1. Scope / Trigger

- 修改账号「请求内核」、平台换批与角色重建、候选配套构建、镜像恢复、发送器执行配置或 V2 回执时适用。唯一现役请求内核为 `1.6.1-v2`（`backend=agy_tui`），由 `/usr/local/bin/agy-1.6.1` 统一承担全部请求执行与 OAuth/刷新/核验/额度管理；`1.5.20` 与 `1.5.9` 执行体、`agy-runtime-build` C 编译层、`agy-criu` 及 `1.5.20 V1` 均已物理清理（仅保留最小历史盘面/回执只读兼容）。

### 2. Signatures

- `python3 -B deploy/flower2api/agy_artifact.py prepare-registration --directory <目录>` 从共享 V2 源码以 `{"backend":"agy_tui","source_version":"1.6.1"}` 重建唯一 `1.6.1-v2` 单内核登记归档，返回 `{path:string,sha256:string}`。`manage.py build --agy-candidate-version 1.6.1` 仅暂存官方 `1.6.1` 执行体并打包单 `1.6.1-v2` 登记归档，产出纯 `1.6.1` 清单（省略 `agy_native_candidate`）；读侧 `auth_asset_identity`/`inspect_images`/`system_release` 保留历史 `1.5.20`/`1.5.9` 清单只读兼容。
- V2 在就绪事件声明 `agy_subagent_prompt_protocol=1`。编排器同时核对账号镜像的 `vibebench.agy-subagent-prompt-protocol=1` 标签和所选内核的 `subagent_prompt.py` 才在传输绑定声明该能力。V2 将 `effective_subagent_prompt` 写入 `session.json`，续问、冷恢复和热工具回填复用它。
- 宿主管理员运行 `sudo python3 -B deploy/flower2api/manage.py stage-agy-kernel --env <部署配置> --environment-id <环境> --source <agy_runtime目录>`，返回 `{environment_id:string,kernel:string}`。仅允许登记现役 `1.6.1` V2 包（`protocol_version=2`、`backend=agy_tui`、`source_version="1.6.1"`），写入 `bench/environments/<环境>/runtime/sender/agy-kernels/<摘要>`。
- 管理入口 GET／POST `/runtime/api/environments/{environment_id}/agy-kernel` 桥接到编排 `/api/environments/{environment_id}/agy-kernel`，环境标识为 32 位小写十六进制。摘要改选必填 `expected_generation:StrictInt`、`expected_kernel:StrictStr|null`、`kernel:StrictStr|null`。生效目标为 64 位小写十六进制的现役 `1.6.1` V2 登记；`kernel:null` 或历史 `1.5.20` / V1 摘要返回 409 与退役提示（`RETIRED_KERNEL_ERROR`）。预设仅接收 `1.6.1-v2`（提交 `1.5.9`、`1.5.20-v1` 或 `1.5.20-v2` 返回 422）。
- GET 与成功 POST 返回 `generation:int`、`kernel:string|null`、`candidates:string[]`、`candidate_implementations:Record<string,{backend:"agy_tui",source_version:string}>` 和 `tool_continuation_supported:boolean`。中央边界（`filter_active_catalog`）对本地及旧版远端节点返回结果统一过滤仅暴露现役 `1.6.1` V2 候选；`current` 仍经 `KNOWN_TUI_SOURCES` 保留历史 `1.5.9`、`1.5.20 V1` 或 `1.5.20 V2` 的只读身份供界面提示退役状态。
- 已建环境的选择读取原 `runtime/sender/sender.json` 的 `agy.module_root`。未首启的选择读取本环境 `runtime/agy-kernel-startup.json`，核对 `account_id` 与 `generation`，沿用历史 `release` 和 `module_root` 字段格式。
- `GET /api/environments` 的 `agy_kernel.current` 提供已选身份。`agy_runtime.version`、`source_sha256`、`loaded_kernel` 为可选运行观测。观测到 `loaded_kernel: null` 对应原内置 1.5.9。

### 3. Contracts

- 唯一现役内核绑定 `/usr/local/bin/agy-1.6.1`（369959912 字节，SHA-256 `93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57`）；历史 `/usr/local/bin/agy-1.5.20` 已从账号镜像物理移除，常量仅留作历史盘面/账本只读识别。模块根 `/run/v3/agy-kernels/<摘要>` 与工作根 `/native/agy/kernels/<摘要>` 必须成对，且 `adapter.json` 纳入 `installed_revision` 摘要校验。
- V2 清单固定使用 `backend=agy_tui`、协议 2 与 `source_version="1.6.1"`（`_inventory`/`_receipt` 经 `KNOWN_TUI_SOURCES` 兼容只读历史 `1.5.20` 清单）。将清单按键排序、用紧凑 JSON 序列化后计算登记 SHA-256；发送器校验 `binary_path` 并拒绝 `1.5.20` 新派发。
- **阶段 2 纯 `1.6.1` 能力标签与跨二进制清理**：账号镜像仅发射 `vibebench.agy-runtime-161-candidates=agy_tui`，并将 `vibebench.agy-auth-source-sha256` / `vibebench.agy-runtime-source-sha256` 切至 `1.6.1` 摘要（移除 `vibebench.agy-runtime-1520-candidates` 与 `agy_environment.py` / `agy_kernel.py` 过渡 `allow_transitional_1520` 放行）；`system_release` 在 `candidate_161` 存在时继续纳入 `REGISTRATION_SHA256`。`1.6.1` 启动追加 `--no-server` 与 `AGY_CLI_OSC94=off`/`AGY_CLI_GRAPHICS=off`；有工具的新进程须等待 `Experiments refreshed after login`（8s 上限）。`_preserve_conversation` 与 `transport` 统一按 `source_sha256 == CANDIDATE_161_SHA256` 交接 `upgrade.db`，确保 `1.5.20 → 1.6.1` 跨二进制物理不留旧库。跨节点迁移前端默认提交 `version='1.6.1'`（共享 Schema 与 `AgyMigrationCoordinator.begin` 放行 `('1.6.1', '1.5.20', '1.5.9')`），`_preflight` 固定携带 `kernel_source_version='1.6.1'`。
- 首次创建及原 `1.5.9` / `1.5.20 V1` / `1.5.20 V2` 角色下一次唤醒、重建、跨节点导入或平台滚动更新时，`request_kernel` 自动从目标镜像核验并登记唯一现役的 `1.6.1 V2`。现役 `1.6.1 V2` 选择保留原摘要。
- 请求发送器在建立新作业控制器前经 `if !native.is_tui() || !is_active_tui_source(&native.source_sha256)` 统一拒绝 `1.5.9`、`1.5.20 V1` 与 `1.5.20 V2`（`AgySenderConfig::validate()` 仍允许解析历史配置供 `/internal/status`、取消及对账）。已保存的 `1.5.9`、`1.5.20-v1` 与 `1.5.20-v2` 待切记录由后台对账先释放原网关排他许可再落盘 `RETIRED_KERNEL_ERROR`。中央 `select_kernel` 在持租和派发 `kernel-apply` 前先核对目录实现并拒绝退役目标。
- V2 监督事件沿 `protocol=agy-account-supervisor`、`schema_version=1` 核对原账号、环境、代次、来源、后端、协议和适配修订。就绪核对环境登记摘要。配置受信账号目录后，只有带具体作业 UUID 的 `native_event`、`job_finalized` 或 `rejected` 可报告该作业的其他有效修订。诊断只按合法修订建立执行身份。缺少该证据的尝试保持未知。
- 待切记录由后台对账强制收口。`reconcile` 先在 `environment_lock` 内完成 `revision`/过期校验、`kernel-stage`、`recover_switch_lease` 与短时网关排他许可 `prepare`（堵住并发改选的旧 `owner` 竞态），随后通过 `force_switch_lease(..., before_drain=...)` 立即释放 `environment_lock` 再进入排空等待（`FORCE_DRAIN_SECONDS=30`，允许排空前已接纳的在途网关请求完成 `transport` 准备，消除 ABBA 死锁）。仍有活动时在回调内短持 `environment_lock` 复核最新环境行与 `revision` 一致后向所属节点发 `kernel-interrupt`（节点重启原发送器容器），释放锁再等 `FORCE_SETTLE_SECONDS=60`，认领后同样短持 `environment_lock` 复核 `revision` 再提交 `kernel-apply`。仅在 `force_switch_lease` 于 `finally` 成功释放网关排他许可返回后，再重获 `environment_lock` 复核 `revision` 删除待切记录或落盘业务错误（租约释放失败时保留记录供下一轮凭原 `owner` 对账，防止永久门禁）。网关已无活动且发送器仍持有工具等待（`kernel-apply` 回 `busy`）时，在同一排他许可内中断，取最新租约后重新提交一次。两处中断都在开始前续租，阻塞期间每 10 秒续租。`kernel-interrupt` 在节点上重启后最多等 30 秒，直到新发送器能回报活动才返回。超时或旧节点不认识该操作时按 `KernelBusy` 保留待切。管理 POST 只试一次空闲切换；按精确摘要切换（`AgyKernelSelection`）经 `select_kernel` 统一由中央持有网关排他许可并派发 `kernel-apply` 到所属节点，远端节点不直连网关，忙时释放许可返 409，节点回执失联保留许可至到期并返 503。
- 工具回填的原监督器缺失、已关闭或报告 `previous_tool_turn_missing` 时，发送器返回 `AgyToolTurnMissing`。网关据此标记原工具轮已收口，并按持久历史恢复。
- **ToolSearch 零缓存丢失动态工具热增（`1.6.1-v2`）**：`DeferredToolPlaceholder` 强制归入 Lazy（不占 `19,000` Eager 预算且首轮激活 `call_mcp_tool`/`read_resource`），首轮 `definitions.json` / `lazy.json`（`listed_names`）永久冻结且不发 `notifications/tools/list_changed`；配合 `permissions.allow=["mcp(flowercaller/*)"]`（内置工具全 `deny` 与私有 stdio/监督器双层白名单拦截），仅在 Messages 续轮/停放恢复满足「首轮含 Lazy 工具 + 工具集单调增量 + 新增工具均具备 `tool_reference` 发现证据」时经 `extra_definitions.json` 热增白名单，并在回包（含热续、停放恢复与冷导入）中展开完整 Schema 与 `call_mcp_tool` 指引；后续空闲复用、普通重启与影子克隆按已解锁工具集合（容忍顺序变化）沿用首轮冻结表。删/改旧工具、纯 Eager 首轮扩容或无 `tool_reference` 发现证据的新增工具均 fail-closed 走既有冷重建/重启注册，杜绝模型不可见。
- 启用 AGY 的构建输出 `runtime-build/agy-registration`，向账号镜像交付 `/opt/v3/agy-registration/agy-1.5.20-registered-candidates.tar.gz`，仅含唯一现役 `1.6.1-v2` 模块目录及 `kernel.json`（273943 字节，SHA-256 `6d3d92c33e59d301ac2872111d1e275a033832a010c4a1f96218993e1d5242c8`，由 `services/orchestrator/agy_kernel_release.py` 固定）。镜像离线验收（`verify_agy_runtime.py`）须在断网容器对 `1.6.1-v2` 提取完整 `<id>/`（含 `kernel.json`），核验全部 V2 能力、写前拒绝、真实 `/memfd:agy-native-runtime` 原生子进程拉起与 `shutdown`/`SIGKILL` 物理回收，并拦截零提交门禁。恢复流程见[系统更新 SOP](../../../../deploy/flower2api/SYSTEM-UPDATES.md)。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 改选时有在途请求、待工具或运行中发送器活动 | 管理 POST 只试一次空闲切换，忙时保存待切并释放许可；后台对账强制收口 |
| 强制切换时节点不认识 `kernel-interrupt` | 视为 `KernelBusy`，保留待切和原配置，下一轮继续 |
| 环境代次或原选择过期，本环境缺目标登记，清单或实际配套不符 | 管理 POST 返回 409，沿当前目录重新读取或登记 |
| 目标账号镜像缺少对应 1.5.20 后端标签 | 管理 POST 返回 409，使用声明该后端的同批镜像 |
| 换批目标缺少已选内核能力或原候选配套失效 | 滚动账号进入待核对，受证重建返回 409，原角色和配置保留 |
| 发送器尚未报告已加载内核 | 账号页读取已选身份，环境页显示运行版本未观测 |
| 选中 F4 的二进制路径、两个摘要目录或 V2 修订错配 | 发送器配置校验返回 503，拒绝启动该配置 |
| 使用旧配置发起 1.5.9 或 1.5.20 V1 请求、预热或搜索 | 请求发送器在派发前统一返回退役错误（`!native.is_tui()`），模型收件为零 |
| 旧版 V2 候选 `9fab3eae` 显式指定输出上限 | Gemini 显式传入 `generationConfig.maxOutputTokens` 时返回 HTTP 400，`error.details` 中的 `ErrorInfo.reason=AGY_MAX_OUTPUT_TOKENS_UNSUPPORTED`。Messages 显式传入 `max_tokens` 时返回 HTTP 400，`error` 对象仅含 `type=invalid_request_error` 和原错误说明 `message`。两条路径的本次原生生成计数均为 0 |
| 同批登记归档缺失、链接、长度或摘要不符，或普通归档生成时识别到 9492 | 镜像验收或归档生成退出非零，按对应已核验配套处理 |

### 5. Scenarios and Examples

- 正常。先验证同批签名发行并拉取或离线加载账号镜像，提取归档并核对 SHA-256，再向同一环境分别登记。若 GET 返回代次 `3` 和当前 `null`，排空后用下列正文选择 V2。

```json
{"expected_generation":3,"expected_kernel":null,"kernel":"2e46eb4739331af1e1ec6a3f946fd771b81230313607200f1bff2089c6a49b3b"}
```

- 缺省与换批。首启及原 `1.5.9` / `1.5.20 V1` 环境唤醒、重建或跨节点导入统一收敛为现批 `1.5.20 V2`。已选择 `1.5.20 V2` 的环境重建后，`binding.release_id` 使用新账号镜像批次，`agy.adapter_revision` 继续使用原摘要。
- 错误用法。用镜像批次是否与账号上次保存的批次相等判定选择是否有效。正确处理。读取原环境选择，按目标镜像实际能力验证配套。
- 错误用法。待工具时直接改选会收到 409。先按原调用归属完成工具回填，再重新 GET 并提交当前代次和摘要。旧候选 `9fab3eae` 遇到显式输出上限会返回 400，已更新候选沿用[请求兼容规则](./v3-agy-v2-compat-core.md#scenario-agy-1520-v2-账号提示词和请求兼容)。

### 6. Tests Required

- `test_agy_artifact`、`test_agy_images`、`test_system_workflow` 覆盖固定归档重建、校验失败保全既有输出、账号镜像内执行体与归档探针及发布构建接线。用产品 Dockerfile 实际导出 `agy-registration` 两臂，核对候选归档的当前固定摘要及缺省目录为空。
- `test_agy_environment` 与隔离的宿主管理登记核对两份模块的清单和内容摘要、退役登记、缺标签拒绝、在途与待工具保护和排空改选。用同批镜像离线提取后复验两个登记摘要。
- `test_agy_kernel_selection` 核对初次唤醒和旧配置重建默认 V2、现役已有选择、目标能力不足时保护原角色及旧待切许可收口。`test_reconcile_forces_switch_after_bounded_drain` 核对排他许可下中断后切换；`test_forced_switch_interrupts_sender_held_tool_wait_inside_the_lease` 核对发送器持有工具等待时在已认领许可内中断；`test_forced_switch_waits_when_the_node_cannot_interrupt` 核对旧节点保留待切与原配置。`verify_agy_environment_ui.py` 核对 1.5.20 选型和旧观察的退役显示。
- Rust `agy_sender_test`、`agy_runtime`、`diagnostics::agy` 及 `gemini` 的 Messages 用量和工具回执测试核对错配配置拒绝、V2 来源标识、旧修订回执归属、未知执行身份、原作业终态和取消释放。用旧 V2 参数探针核对旧候选的私有拒绝及公开 400 映射。真实源 STOP 和缺少可信回执时的同流源错各按实际源回执验收。


## Scenario: AGY账号系统文本同形体策略

### 1. Scope / Trigger

- 修改账号字段`agy_system_prompt_homoglyph_enabled`、Gemini准入/恢复、AGY私有提交、系统文本解码或策略记录时适用。开关按账号独立保存，缺省false；CC、工程任务和养号保持各自合同。

### 2. Signatures

- Rust `AgySubmission.system_prompt_policy: AgySystemPromptPolicy`：`schema_version=1`、`enabled:boolean`、`rule_version="new-api-homoglyph-v1"`。历史信封缺省关闭，关闭时省略扩展序列化；显式策略拒绝未知字段和版本。
- Python监督信封和`gemini_request`携带同名快照；公开Gemini正文无策略覆盖字段。`transform_system(system, policy)`返回提交文本及策略回执。
- `verify_agy_native_loopback.py --image <明确镜像> [--loader-root <显式glibc目录>] --homoglyph`验证真实固定原版系统段；`--capture-off`独立验证采集关闭。

### 3. Contracts

- 账号准入读取当前账号后冻结策略。同HTTP的有界OAuth恢复复用该快照；新HTTP工具续轮先收口原工具，再采用新请求的账号配置。策略排除在worker key之外，单独切换开关复用暖worker。
- 唯一字符表位于`agy_runtime/resources/system-prompt-homoglyph-v1.json`，固定26个ASCII到同形Unicode映射，构建纳入`admission.json.resource_hashes`。镜像及组件内容身份包含受管理规则资源，运行不依赖外部Worker目录。
- 只处理解码后的独立`system`，经Cortex自定义prompt section提交。多Part按既有换行合并；未命中码点原样，输出确定、幂等、Unicode码点数量保持一致。UTF-8字节数可改变。用户/模型历史、工具、参数、结果、ID和签名继续既有映射；原始`gemini_body`深拷贝保持转换前数据。
- `request_accepted.system_prompt_policy`含`schema_version/enabled/rule_version/rule_sha256/source/changed/replaced_codepoints/system_codepoints`。source固定`cortex_custom_system`，描述独立系统段处理来源；该事件产生于原生RPC提交前。`rule_sha256`标识规则资源字节，计数表示Unicode码点，均不换算token。开启但空文本或已转换文本可有`changed=false`。
- 网关按本HTTP和实际attempt身份核对回执的开关、版本、来源、摘要形状及计数一致性。启用请求收到匹配回执后才交付Gemini源帧；每次认证恢复重新等待回执。历史关闭请求兼容缺失回执。
- 临时执行材料中，`gemini-input.json`为转换前已解码Gemini视图，`input-mapping.json`记录策略，`rpc.ndjson`包含提交的系统段。长期采集使用独立有界脱敏快照，区分decoded_gemini_input及native_cascade_prompt_sections；原始HTTP由独立入站旁路保存。采集关闭沿匿名暂存与收口清理，公共日志仅记录策略元数据。
- 上游`usageMetadata`、缓存及思考扩展沿源帧交付。真实分词、缓存命中和计费效果使用授权账号及独立预算验收；本地TLS合成usage只验证来源保真。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 缺省关闭、显式关闭 | 目标文本原样处理；旧默认私有发送兼容 |
| 启用、空系统文本、已经转换 | 确定性处理；无替换时changed=false |
| 畸形策略、未知规则或资源摘要失配 | 在模型发送前拒绝；旧严格消费者拒绝未知启用扩展 |
| 启用请求缺失或错误回执 | 公共请求受控失败，拒绝交付源帧 |
| 超出固定原版上下文预算 | 保留原生失败边界，公开状态与 `error.code` 一致。零模型提交，后续预算内请求可用 |
| 关闭账号开关 | 后续HTTP恢复原文；同HTTP恢复和旧工具归属继续冻结合同 |

### 5. Scenarios and Examples

- 正常：开启账号将系统`ABC system 中文 {x: 3}`转换为`ΑΒС ѕуѕtеm 中文 {х: 3}`。同样内容作为用户文本仍按原历史映射；再次经过保持同一系统文本。
- 边界：请求开启后收到明确401，此时管理员关闭账号开关；该HTTP认证恢复仍开启，下个HTTP采用关闭配置。
- 错误用法：对完整Gemini JSON做字符替换，或以替换字符数宣称真实缓存收益。正确处理：只转换独立system，保留原始入站与结构字段，缓存及计费单独用供应商来源验收。

### 6. Tests Required

- `test_agy_system_prompt`核对26字符参考向量、幂等、Unicode/空文本/大文本、原始正文与历史/工具/签名保护、严格策略及公开覆盖拒绝。
- Rust `gemini_contract_test`、`agy_sender_test`核对缺省关闭省略、错误规则在启动前拒绝及回执计数/版本/来源；完整`cargo test --locked`继续覆盖CC回归。
- `verify_agy_gemini.py`单独标记真实HTTP/SQLite与合成发送器证据，覆盖两账号隔离、认证恢复策略冻结、下一HTTP读取新开关及缺失/错误回执。
- 本地TLS的`--homoglyph`覆盖普通/SSE、工具新HTTP、实际系统文本及用户历史对照、幂等、预算内大文本/超限零提交、暖PID、源usage/cache和策略账本；`--capture-off`核对转换生效且收口后无请求正文归档。容器保持断网、UID1001、零真实外部模型费用。
- 前端构建及`verify_agy_accounts_ui.py`覆盖原账号控件默认值、两账号差异载荷、草稿、授权回执归属及390px；迟到保存反馈继续受editorGeneration约束。

