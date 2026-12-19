---
applies_to: [services/orchestrator/project*.py, images/pi-agent/**]
triggers: [schema 3, Pi单目标指挥, 动态需求方]
---

# 内容 Schema 3 开发周期与 Pi 单目标指挥契约

## Scenario: 内容 schema 3 的完整开发周期与动态需求方配置

### 1. Scope / Trigger

- 修改 `project_dialogue.py`、`project_development.py`、`project_requester_settings.py`、完整任务恢复／验收、`#projects` 配置表单或 schema 3 内容时适用。
- 一个需求或 BUG 对应一个完整任务；源码调查、追问、方案确认、实施、交付和修复属于同一任务、同一开发者会话与工作区。普通交流不启动独立评分。
- 原账号身份、运行时段、额度、执行许可、严格释放和私有最终评审继续遵守既有账号契约。

### 2. Signatures

```python
ProjectLibrary(root, minimum_projects=100, minimum_steps=20, catalog_name='catalog.json')
ProjectDialogueClient(base_url, api_key, model, fallback_model='', *, timeout=30,
                      opener=None, additional_models=None, revision='environment')
ProjectDialogueClient.generate(context, preferred_model=None, timeout_sec=None)
ProjectRequesterSettings(path, environment=None)
ProjectRequesterSettings.public()
ProjectRequesterSettings.save(base_url, models, api_key=None, *, compaction_threshold_tokens=None)
ProjectRequesterSettings.reset()
```

- `GET /api/settings/project-requester`：读取脱敏配置。
- `PUT /api/settings/project-requester`：`{base_url: string, models: string[], api_key?: string|null, compaction_threshold_tokens?: integer|null}`；未知字段拒绝，Pi 阈值见下文 token 摘要契约。
- `DELETE /api/settings/project-requester`：清除页面覆盖并恢复环境初始值。
- 响应字段为 `base_url`、`models`、`api_key_configured`、`source`（`page/environment/invalid`）、`revision`、`ready`、`error`、`compaction_threshold_tokens`；不返回 `api_key`。
- `project_dialogue_jobs` 以 `evaluation_job_id UNIQUE` 绑定冻结回答，保存 `task_id/generation/status/phase/request_json/result_json/attempts_json/model/work_sec/reserved_sec/recoveries/retry_at/error` 及时间；不新增需求方 CLI 作业角色。

### 3. Contracts

**配置与请求**：

- 页面仅管理一个 HTTPS Base URL 和按优先级排列的 1～8 个不重复模型。首个主用，后续按序降级。模型使用 `MODEL_NAME` 校验；地址不含认证、query 或 fragment；地址和模型名不得混入密钥。
- 环境初始值使用 `PROJECT_REQUESTER_BASE_URL`、`PROJECT_REQUESTER_API_KEY`、`PROJECT_REQUESTER_MODEL`、`PROJECT_REQUESTER_FALLBACK_MODEL`。页面覆盖原子保存到 `BENCH_DATA/settings/project-requester.json`，文件 0600、创建的父目录 0700；保存密钥留空时沿用服务端当前值。保存不发出连通请求，`ready` 只表示配置语法完整。
- 保存成功后替换管理器的后续请求客户端；在途客户端保留开始时的地址、模型与配置版本，已生成有效消息继续复用。配置版本变化后重新按新列表选模；同一版本内当前任务沿用已选模型，避免每轮重试已耗尽的主模型。
- `POST <base_url>/chat/completions` 使用 Bearer、非流式 `messages` 和 `max_tokens=1024`；禁止自动重定向。一次生成对每个模型最多尝试一次；单模型默认网络超时 30 秒，控制端共用最多 60 秒预留及任务剩余预算。
- 402／明确额度错误、429、500／502／503／504 和传输故障可有限降级；认证、参数和无效回复错误不通过换模型掩盖。主备均失败有限等待恢复；未知在途结果保留预留并阻塞盲重发。
- 严格 JSON 只有 `action` 和 `message`；动作只允许 `reply/implement/verify`，前两种消息非空。重复字段、截断、工具调用、拒绝、额外评分字段和密钥反射均拒绝。
- 请求只含任务、可披露业务材料、真实对话和已确认方案，业务上下文不超过 512 KiB、响应不超过 64 KiB；私有 rubric、验收源码、参考补丁和凭据不进入请求。调用及配置版本、服务地址、请求／返回模型、实际 usage 分别留证，缺失统计保持未知。

**原会话与验收**：

- 先凭原生父链确认输入／回答并严格释放执行，再由外部需求方推进。有效结果先保存后应用；同一冻结回答重放不重调模型、不重复投递。
- 仅方案确认后的实施／返工阶段允许 `verify`。最终交付依次核授权范围、独立程序事实、冻结回归和必要交付审查；程序未通过不能接受代码，模型不能自行声明任务完成。
- 失败反馈提供可公开的位置与实际差异；大型回归保留失败事实而非完整收集清单，并按 UTF-8 字节有界。真实代码修复最多两次，同版本语义异议只复核一次；确定程序失败必须修复，存疑结论保留交付待处理。
- 超时仅结束执行片段；Run 保留 timeout，原会话、方案及半成品待续做。任务工作预算累计开发者、最终评审和需求方时间及未决预留；普通交流和基础设施切片不计业务修复。
- 同账号可执行的续做优先于新需求；服务等待不占 Claude 执行名额。停止、身份变化、会话／工作区缺失、消费不明、预算耗尽和严格释放失败均不能被自动恢复绕过。
- 已生成未投递复用原消息；已投递未确认先核原生消费；已消费未回复续原会话；交付待验收继续原冻结版本；程序验证已完成但结果未收口复用原验证事实。

**内容与页面**：

- schema 3 每场景恰好一项 `kind=modify`、`development_cycle=feature|bug` 的任务，具有独立原生验收，不携带旧短题 `max_turns`。`owner_materials` 只引用 `disclosure/` 中的业务材料。
- 目录可用 `project_manifest=development.json` 选择新定义，保留原 `project.json` 与 `catalog-v37.json`；冻结历史不迁移。`admission` 的 ready 集合必须精确等于可执行项目集合，blocked 必须有原因。
- 当前重审口径为 100 项目、30 就绪项目／36 完整任务、70 待准入；旧 426 场景／726 短任务和研究提案单列。生成目录不能替代准入证明，激活须由 `build-project-development-content.py --activate --validation-report <回执>` 核全部任务覆盖与内容摘要。
- 页面按完整交付计完成数，轮次、业务修复、异议复核及服务恢复分别展示；连续对话按需读取。开发者、需求方、最终评审用量单列，缓存命中以真实服务证据为准。
- 局部 `<pasted_content>` 包装只在同 ID 单层标签与已知边界换行移除后，能精确还原原输入时接受；额外正文、不同 ID 和嵌套／多重包装拒绝。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| HTTP 地址、重复或超过 8 个模型、密钥混入地址／模型 | 配置 PUT 400，保持原配置和客户端 |
| 配置字段类型错误／未知字段 | 422，固定错误不回显密钥输入 |
| 未登录／无内部服务凭据 | 沿用管理鉴权拒绝读取与写入 |
| 配置保存失败 | 500，旧客户端及私有配置继续生效 |
| 页面文件损坏 | `ready=false/source=invalid`，拒绝盲用环境供应商；可完整重填或恢复环境 |
| 新完整任务尚未配置客户端 | 拒绝新批次，历史 reader 保持可用 |
| 配置在请求中修改 | 保存原结果及来源，下一请求采用新版本 |
| 未确认方案即 verify | 阻塞提前验收，保留会话 |
| 明确程序失败或复核次数耗尽 | 不接受交付，具体反馈或保留阻塞原因 |
| 验证已完成／收口重复到达 | 复用原事实，只接受一次任务完成 |

### 5. Scenarios and Examples

- 正常：页面填写 `https://ai.flower-cli.com/v1`，模型按 `gemini-3-flash-agent`、`deepseek-flash` 排列。主模型额度不足后转备用，方案确认和实施都在开发者原会话进行。
- 边界：管理员改变地址和模型顺序，密钥留空；已生成追问仍发送原内容，之后的需求方请求使用新版本，已运行客户端保留原来源。
- 错误：普通问答每轮都要求 pass；或将 slice timeout 当作任务结束并重建 seed。正确：普通回复直接推进，超时严格释放后恢复原会话与工作区，共用累计预算。
- 错误：只凭语义 pass 覆盖程序失败、将问题改名补齐百项目数、或因结果未知盲重发 API。正确：保留独立事实、逐仓准入和未决预留，分别处理真实失败与基础设施恢复。

### 6. Tests Required

- `test_project_dialogue`：请求格式、严格动作、额度／限流／5xx／传输降级、认证不降级、总时限、重复字段与密钥反射；另核 `_NoRedirect` 是生产 opener 的实际处理器。
- `test_project_requester_settings`：私有权限、重载、空密钥沿用、恢复环境、多个模型顺序、在途客户端保持、保存失败原子性、API 鉴权与 DTO 错误脱敏。
- `test_project_development`：十轮普通交流零评审、确认方案、具体失败修复、有限异议、超时／暂停／重启／停止竞争、配置变化与缓存消息、续做优先、预算和接受幂等。
- `validate-development-content.py`：逐任务核原版失败、参考通过、授权范围、冻结回归；双试点另拒绝错误候选。来源、许可证、离线制品与交付副本摘要一致。
- `verify-project-development-pilots.py --browser`：合成开发者／语义评审、本机 HTTPS 需求方、真实 SQLite／原生交接／Docker 原生验收；Chrome 双主题与 390／1280 宽度核配置保存、三模型降级、新 Bearer、连续对话及 API 对账。
- 真实供应商最小连通、真实模型完整业务、模拟机制及生产部署分别留证；未实测的模型质量、费用与缓存收益不报通过。


## Scenario: Pi 项目与工程养号每次指挥只处理一个目标

### 1. Scope / Trigger

- 修改 `ProjectsService` 的候选排序、目标创建、交付收口或 `images/pi-agent/host.mjs` 的工具结果与循环结束时适用。
- 一次指挥按账号、空间和控制者 `generation` 区分；养号的 `cycle_no` 是完整工程池轮次，两者不能混用。

### 2. Signatures

```python
ProjectsService.state(account_id=None, *, summary_only=False, proof_metadata=False) -> dict
ProjectsService._check_round_work(account_id: int, generation: int, work: dict | None) -> None
ProjectsService.tool(account_id, generation, name, args, call_id, stop=None) -> dict
# project_submit 完整通过并成功释放原执行后的工具结果：
{"submission_id": "...", "status": "passed", "round_complete": True}
```

- Pi 沿现有 JSONL `tool_result.result` 接收该字段；只在 `project_submit`、`status='passed'|'deferred'`、`round_complete === true` 同时成立时采用 SDK `AgentToolResult.terminate`。`deferred` 表示已安全暂存，不表示目标通过，详见下方“验收反馈与自动复验”。
- 不新增 HTTP 请求参数、环境键或数据库列。`projects_*` 与 `warmup_projects_*` 分别保存各自目标、代次及通过事实。

### 3. Contracts

- 每次指挥最多绑定一个工程目标；已有未完成工作优先恢复。后端按该账号及代次查询持久工作，已结束或已绑定其他工作时拒绝创建第二项。入口及选材后发布前均在服务锁内核对，不能仅依赖模型指南。
- `available_objectives` 先排除已完成、前置未满足及冷却中的目标，再按 `digest_json([namespace, account_id, cycle_no, project_key])` 升序对项目分组作稳定伪随机排列。同项目使用相同排名，稳定排序保留目录中的原目标路线。随机单位是项目，不能把项目内多个目标拆散穿插到其他项目。
- 当前工程轮次的最后工作不为 `stopped/deferred` 时，其项目的可执行目标优先于其他项目，包含上一目标已通过后的后续迭代；该项目没有可执行目标时才进入后续项目。Pi 指南要求从候选最前的项目选材；原工作恢复、前置依赖及冷却门禁仍由后端严格执行。
- 项目排名不依赖控制代次、当前时间或目录位置。同轮重启、项目池重新排列或完成当前项目的部分目标后，项目排名及剩余组内路线保持；账号、空间及工程轮次分别进入排名输入。随机项目不保证不同账号的首项永不相同，不能把它解释为免封保证。
- `account_state` 在完整候选池排序后才按 `offset/limit` 分页，默认页长 10、最大 20；候选集合不变时翻页不漏项、不重复。读取不消耗随机状态、不写库，运行间隔的固定／随机配置与候选排序相互独立。
- 完整交付验收通过、通过事实保存且原 Claude 执行成功释放后，才返回布尔完成标志。失败返工仍属同一目标；超时、额度等待和重启按原门禁续原 work、工作区、会话与累计耗时，不重建 seed。
- Pi 先让 SDK 保存真实工具结果，再结束本次循环。混合工具批次中完成后的工具不再交给控制端；`prepareNextTurn` 阻止后续推理。新进程的结束标志重新初始化，旧会话中的完成字段不能提前终止下一次指挥。
- 可信目标完成后无需额外生成摘要或回复；此次收尾停止额外压缩／推理。同目标的 token 摘要策略见下文，模型重试和降级规则保持。SDK 因混合批次收尾生成的零用量本地 aborted 消息不计入上游调用。
- 正常收尾复用原计划排期；关闭计划不自动重启，开启时遵守各自固定或随机间隔。人工暂停、取消、控制代次变化和共享账号占用继续优先，异步收尾后须再次核取消状态。
- 两种迭代共用该边界。养号必须全部工程目标独立通过后才在后续合法认领时清理并重开工程池，不能在完成单目标时清零。项目迭代不自动重开工程池。
- 发布须同时更新共享后端和 Pi 入口，重载后保留原会话、通过事实及各空间计划；不能只更新指南或只更新单侧运行文件。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 本轮首目标已通过或停止，又请求新目标 | `status='rejected'`，不新增工作或启动 Claude |
| 并发首次选择不同目标 | 发布前复查，只允许一个工作落库并启动 |
| 验收失败、基础设施异常或执行收口失败 | 不发完成标志，按原返工／阻塞规则保留现场 |
| 其他工具携带完成字段，或字段是数字等非布尔值 | 不触发 Pi 单目标收尾 |
| 完成时人工暂停或取消 | 不重开计划，不把迟到结果覆盖新代次状态 |
| 下一次合法启动 | 可选择下一目标；未完成工作则只恢复原目标 |
| 同轮刷新、重启或调整项目池排列 | 保持项目排名与组内原路线，优先续做已开始的项目 |
| 养号全部独立通过并合法进入下一工程轮次 | 使用新 `cycle_no` 的候选排名，保留历史交付 |
| 目标前置未通过、冷却未结束或已有未完成工作 | 随机排名不提供绕过原门禁或切换原工作的许可 |

### 5. Scenarios and Examples

- 正常：目标 A 通过后结束本次指挥；原计划间隔到期且门禁放行，再开始目标 B。
- 边界：目标 A 多次片段超时，下一次指挥仍使用同一 work/session，累计耗时保留；单轮时限沿用当前配置，本契约不另设累计预算策略。
- 选材：多个账号使用同一百项目目录时各自获得稳定打乱的项目排列；同账号项目与养号空间分别排名。项目 A 的多个目标按原路线连续执行，完成后再进入项目 B，暂停重启继续原工作和累计代码。
- 错误：每次 `account_state` 都重新随机洗牌、先截第一页再打乱，或将同项目目标分别随机排名。正确：完整合法候选按项目分组排名并保留组内顺序，再分页，避免漏项、重复及项目内迭代被拆散。
- 错误：修改提示词后仍允许本轮 `claude_start` 创建 B，或为了结束 Pi 丢掉 A 的真实工具结果。正确：后端限制目标，并在 SDK 保存通过结果后结束循环。
- 错误：把“单目标已完成”当成养号全部工程已完成。正确：`cycle_no` 仅在全部独立通过后的后续认领推进。

### 6. Tests Required

- `test_projects_single_objective`：两空间第二目标拦截、并发发布、失败返工、超时保留两个会话、人工暂停竞争、执行收口失败，以及养号重开后首目标仍单独收尾。
- `test_projects_agent.test_six_hundred_objectives_are_fully_pageable_without_duplicate_payload`：600 项完整分页，分页顺序与全量视图一致，集合无遗漏或重复，单项目内保留原目标顺序。
- `test_projects_engine_cycles`：多账号／两空间项目排列不同但组内连续，同轮重启及项目池重排保持排名，已开始的项目优先续做；通过真实工具连续完成六项目标并保留累计代码，全部通过才换项目，完整工程池验收后换轮产生新排列。
- `test_projects_pi_round`：真实 Python→Node→SDK 管道中，通过结果持久化、父进程得到 settled、上游请求恰好一次。
- Pi `host.test.mjs`：单工具及混合批次、完成字段严格校验、停止后的工具不执行、原会话重开不重放工具、取消优先和本地空用量不冒充上游调用。
- 依赖、调度、命名空间和工程池回归须按真实跨轮代次构造；不能继续用同一代次连续完成多个目标的旧夹具来绕过新边界。

