---
applies_to: [services/orchestrator/project*.py, images/pi-agent/**]
triggers: [自然目录命名, 事件唤醒, 同代次恢复隔离]
---

# 工程目录命名、事件唤醒与同代启动隔离

## Scenario: 项目与养号工程的自然目录命名及历史接续

### 1. Scope / Trigger

- 修改 `ProjectsTerminal` 的工作区派生、注册读取、工程输入或 `cleanup_cycle` 时适用，项目迭代与养号迭代使用同一实现。
- 目录名决定真实 Claude cwd 和主会话位置，命名升级不能迁移原工程、重建 seed 或改写历史会话。

### 2. Signatures

```python
ProjectsTerminal._workspace_identity(account, row, project_key, seed_digest, cycle_no,
    *, naming_version=2, namespace=None) -> tuple[str, dict]
ProjectsTerminal._registered_identity(saved, account, row, *, namespace=None)
ProjectsTerminal.cleanup_cycle(account: dict, cycle_no: int) -> None
```

- 工作区：`environments/<environment_id>/projects/<alias>`；CLI cwd：`/home/node/projects/<alias>`。
- 私有注册：`runtime/<namespace>-workspaces/<alias>.json`；输入凭据：`runtime/<namespace>-inputs/<digest_json(receipt)>.json`。
- 新注册包含 `account_id/environment_id/project_key/seed_digest/namespace/cycle_no/workspace/naming_version`，其中 `workspace="projects/<alias>"`、`naming_version=2`。不新增 HTTP 参数或数据库列。

### 3. Contracts

- 新别名为 `<project_key>-<8位小写hex>`，后缀取 `sha256(namespace:account_id:project_key:seed_digest:cycle_no)` 前 8 位。项目标识复用 `PROJECT_KEY`，seed 为 64 位小写 hex，轮次为正整数，命名版本只接受严格整数 1/2，空间只接受服务端固定 `projects/warmup`。
- 未带 `naming_version` 的旧记录按版本 1 解释：普通首轮沿用 `workspace-<16位摘要>` 和原四字段注册；旧养号及后续轮次保留原空间前缀、轮次和相对路径字段。不为旧记录补新字段，原输入凭据摘要与字节保持有效。
- 准备时核对新旧候选，已有唯一合法注册沿用原目录及累计修改；新旧同时有效、候选无注册却已有目录、完整身份不符或链接均拒绝。无候选且原工作已有 baseline 或要求 resume 时拒绝重建源码，不以新名称绕过原证明丢失。
- 新名称仅从新建工作区生效，包括养号新轮次；项目原始中文标题、内容 key、计划、账号身份、通过事实和原会话 ID 保持原契约。
- 清理先读取两个空间的完整注册，用命名版本重算别名和身份；注册内容与文件名须完全一致，同空间同项目/seed/轮次重复注册或跨空间同名注册拒绝。兄弟空间合法注册不属于本次清理目标；自然目录和旧格式目录无可核对注册时拒绝清理。
- 早期养号的 `<32位小写hex>.json` 题库轮次 marker 原样保留，不解释为工程注册。注册目录链接、注册文件链接或硬链接，以及选中源码内的链接、特殊文件继续拒绝。
- 全部校验完成后依次删除指定轮次源码、输入凭据、工作区注册；中断仍从保留注册重入，其他空间、账号、轮次和历史会话不删除。
- `PiTerminal` 继续从选定目录生成 cwd、PYTHONPATH 与 native JSONL 位置，并通过已有 `runtime_json` 读取工作区和会话。生成版本 2 数据后，回退必须保留双格式读取能力，不能直接切回只识别旧命名的版本。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 两空间新建工程 / 已有合法旧注册 | 使用项目名加短后缀 / 原目录、原输入凭据及会话继续接续 |
| 同项目跨账号、空间、轮次或 seed | 分别派生并核验身份，禁止互相覆盖 |
| 新旧两份有效注册、短名碰撞、目录未登记 | 拒绝并保留所有既有源码，不猜最新版本或随机换名 |
| 原工作有 baseline/resume，但原工作区证明缺失 | 拒绝重建，保留原会话及进度 |
| 命名版本为 bool、未知版本或路径身份被篡改 | 校验拒绝，清理前不删任何选中目录 |
| 自然目录与兄弟空间合法注册并存 | 仅清理当前空间指定轮次，兄弟目录保留 |
| 未知自然目录、注册链接或原生执行仍占用 | 拒绝清理；无法证明归属不等于可删除 |
| 删除源码后输入凭据删除中断 | 原注册保留，下次继续清理且不触及其他轮次 |

### 5. Scenarios and Examples

- 正常：新工程目录为 `python-frontmatter-a12f34bc`；项目迭代与养号模式分别持有自己的私有注册，不在目录前缀标注内部用途。
- 历史：旧 `warmup-workspace-…` 工程暂停后继续，仍读取原目录和主 Claude JSONL；下一工程轮次新建时采用自然名称。
- 错误：只改目录前缀，随后按新 cwd 搜索原会话，或向旧四字段注册补命名版本。正确：保留原注册及输入凭据，按版本核对唯一合法目录。
- 错误：按项目名或前缀批量删除。正确：完整核对账号、环境、空间、seed、轮次、版本和实际注册路径，再按可重入顺序清理。

### 6. Tests Required

- `test_projects_workspace`：累计源码、材料补齐、原基线保持、未知工作区拒绝及原证明缺失时不重建 seed。
- `test_projects_cycles`：两空间自然名称、真实旧四字段与旧养号夹具、原输入字节保持、实际准备器 cwd/PYTHONPATH 与原生会话读取、账号/空间/轮次/seed 隔离、新旧混合和中断清理、重复注册、主动短名碰撞、未知自然目录、非法版本及链接拒绝。
- `test_projects_terminal`、`test_projects_quota`：合成原生 tmux 会话接续、隔离和额度补证；`test_projects_agent`、`test_projects_single_objective`、`test_projects_engine_cycles` 核对原任务优先、单目标边界和计划循环。
- 验证仅使用本地合成账号与进程，不调用真实模型、OAuth 或生产数据。


## Scenario: Pi 观察的事件唤醒与模型增量

### 1. Scope / Trigger

- 修改 `ProjectsService._observe`、`PiTerminal.observe`、作业 CLI 通知或 Pi 宿主工具回执时适用，项目与工程养号共用本契约。
- 终端流式正文和进度动画不应反复唤醒模型；交互仍交给 Pi 决定，控制端只等待和传递真实事实。

### 2. Signatures

```text
claude_observe({wait_sec?: integer = 30, full_screen?: boolean = false})
ProjectsService._observe(work: dict, generation: int, wait_sec: int, stop) -> dict
PiTerminal.observe(work: dict, cursor: int = 0) -> dict
ObservationView.project(result: object, full: boolean = false) -> object
ObservationView.reset() -> void
模型画面 = {observation_id, screen_mode: full|patch|unchanged,
            screen?, screen_base_observation_id?,
            screen_patch?: {start_line, delete_count, lines}, ...原观察事实}
通知 = {schema: 1, source, session_id, id, event, tool, observed_at}
```

### 3. Contracts

- `wait_sec` 是严格整数 0..30；首次、输入后及恢复执行后的观察即时获取现场，显式 0 保留即时语义。恢复仅清除旧 `observation_id`，保留完整原观察、游标、工作区和会话；重新观察后才允许输入。
- 本地每 0.5 秒检查控制代次、取消并采样；新原生文本、原生提问工具、相对上次变化的通知、退出、额度暂停及终端可读性变化优先返回。Docker/文件读取后再次校验取消和代次，不能让迟到观察推进输入授权；等待服从原本轮预算。
- 变化检测仅归一化已实测的固定 CLI 进度行、指定提示行和空白，不修改存储画面。忙碌期间合并流式正文；空闲或有编号选择界面时，有效画面稳定一秒便返回。无有效事件才等到截止时间；采样/读取及模型推理耗时另计，不能承诺所有终端形态的固定延迟。
- `projects_cli.py --config <本作业配置> --notify` 只在作业级 settings 追加 `PermissionRequest`、`PreToolUse`（`AskUserQuestion|ExitPlanMode`）和 `Stop` 通知，保留原钩子且重复安装幂等。输入至多 64 KiB，只写事件/工具名而不保存完整参数，不向 CLI 返回答案、授权或业务结论；失败退出 0，由原生记录和画面补充。
- 通知通过独占临时文件、0600、fsync 和原子替换发布。`runtime_json.interaction_signal` 须指向精确作业的 `runtime/jobs/<handle>/interaction.json`；读端拒绝链接/特殊文件及超过 4 KiB 内容，核对严格 schema、键集合、事件、32 位小写 hex 标识、有限正时间且不超当前 60 秒。`source` 必须等于 `<namespace>:<work_id>:<generation>`，同时匹配原 job 与 session；旧 runtime 无此字段时兼容。
- 原生 `AskUserQuestion/ExitPlanMode` 工具即使没有文本也返回 `interactions`；只保留工具名与标识，不把工具参数当答案。等待内游标单调前进，一旦有新文本/交互立即返回，不能越过未交付事件。通知只是唤醒提示，任何输入仍受最新观察、身份和未知投递保护。
- Python 存储及传给 Node 的结果保留完整 screen；只有宿主向模型投影。首次、进程重启、fresh、摘要成功或 `full_screen=true` 使用 full。相同画面使用 unchanged；其他画面用零基行号 `start_line`、删除行数及原始 `lines` 替换基线，按 `split('\n')`/`join('\n')` 必须精确还原。patch 的 UTF-8 JSON 字节不比 full 少时回退 full。
- patch/unchanged 必须引用上次交付的 `screen_base_observation_id`；只有合法观察推进基线，拒绝/取消不推进。状态、观察 ID、原生事件和交互提示保留。摘要成功后清空宿主基线，磁盘原文和页面快照继续读取原始完整观察，不存模型增量。镜像的 COPY 与上下文白名单必须同时分发 `observation-view.mjs`。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| wait_sec 为 bool/非整数/越界，或 full_screen 非 bool | 工具 rejected，不推进观察 |
| 进度计时或忙碌流式正文持续刷新 | 本地合并等待，不额外产生模型请求或 usage |
| 新交互标记/原生提问，或无钩子的新稳定菜单 | 事件优先返回 / 约一秒去抖后返回 |
| 相同通知、旧 runtime 无通知、坏通知或其他会话内容 | 不重复唤醒 / 兼容原生和画面；归属定位冲突则拒绝 |
| 本轮停止/换代或输入后仍引用旧 observation_id | 拒绝迟到观察/输入，不能重复投递 |
| 无基线、摘要成功或显式请求整屏 | 返回 full，不能引用模型未见基线 |

### 5. Scenarios and Examples

- 正常：Pi 调用 `claude_observe({})` 后由本地等待；原生 `AskUserQuestion` 到达即返回当前画面，Pi 根据现场决定操作。
- 边界：屏幕没有变化时返回 unchanged 与基线 ID；`claude_observe({wait_sec:0,full_screen:true})` 立即读取真实整屏。patch 将基线拆行，在 `start_line` 删除 `delete_count` 行并插入 `lines` 后连接即可还原。
- 错误：看到两秒一次的 token 动画便请求模型，或拿恢复前的观察 ID 发送按键。正确：合并无效变化，恢复后先重观察；基线不明时用 full_screen=true，不猜菜单内容或重发未知输入。
- 费用证据：固定时间轨迹回放分别记录观察返回次数和载荷字节；mock 上游核对请求与 usage，无请求等待不计量。回放不代表真实模型后续决策、收费或所有业务的固定降幅。

### 6. Tests Required

- `test_projects_observation`：可控时钟的三十秒合并、流式正文、原生文本与游标、事件/重复标记、无钩子及与忙碌共存的编号菜单、默认/零等待、停止/换代、恢复后旧 ID 和严格参数。
- `test_pi_interaction`：真实通知子进程、原 settings 与幂等、无授权/参数泄漏、错误/超大/链接/FIFO、旧 runtime、原生无文本提问及两空间来源隔离。固定 CLI 2.1.293 的真实 Stop 钩子另以回环 mock 验证，不调用外部模型。
- `observation-view.test.mjs`：增删和尾换行精确还原、相同画面、较大 patch 回退、按需 full、reset 和拒绝不推进；`host.test.mjs` 核对真实 SDK 收到的 full/patch/full 与等待期间请求/usage 不增长，复用摘要及终止回归。
- `test_projects_agent/terminal/feed/store/single_objective/cycles/engine_cycles/quota`：最新观察输入保护、菜单/多行与未知投递、完整页面事实、双空间、停止恢复和目标收尾不变。


## Scenario: Pi CLI 同代次恢复的启动尝试隔离

### 1. Scope / Trigger

- 修改 PiTerminal 的 Projects／工程养号启动、抓包监督、证明／许可／退出结果位置或原生额度补证游标时适用。
- 同一工作、同一控制代次可能恢复多次；稳定逻辑来源不能同时充当一次进程启动的文件身份。

### 2. Signatures

- PiTerminal.start(account: dict, work: dict) -> dict：返回原有 token/source/workspace/native 及交互、额度信号定位；不新增公开字段。
- PiTerminal.passive_status(work: dict) -> dict：按已核对的逻辑 source 读取原生额度补证。
- job.handle 是本次启动独立的 20 位小写十六进制标识，沿既有执行记录保存；source 仍为 namespace:work_id:generation。

### 3. Contracts

- 每次 start 独立分配 handle，runtime/jobs/<handle> 与 controls/<handle> 必须独占创建，任一路径已存在就拒绝；不得覆盖旧证明、许可、结果或设置覆盖。
- tmux socket、driver、process.json、start.json、process-result.json、交互及暂停信号都绑定本次 handle，后续读写从现有 job 定位。
- _attach_process 继续核 schema、source、PID、内核启动时刻、parent、UID 及真实进程存活；核验并登记后才发布匹配许可。新目录不能成为放宽进程校验或解除隔离的理由。
- 原工作 ID、Claude session、cwd、冻结版本／设置、累计预算、source 和额度归因不变；恢复仍依据原会话文件选择 resume。
- 原生补证游标维持 runtime/<namespace>-quota/<sha256(source)前20位>.json；启动时从原会话当时的字节末尾开始。游标不能跟随随机 handle 改名，否则 passive_status 会重读旧错误。
- Projects 和工程养号、capture 开启／关闭共用本合同；捕获模式继续使用 pi-capture 独立监督与既有 CA／Recorder 配置。
- 旧执行记录按原 schema 与已保存 handle 读取，不批量改写历史。未知启动、清理结果不确定和未对账输入继续保留原门禁，不能仅凭可写结果中的 cleaned=true 自动清除。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 同一工作同代次第二次启动，旧证明／许可／结果均存在 | 仅确认本次新进程，旧文件字节不变 |
| 同一会话已有认证或限额错误 | 从本次启动时字节边界观察，不把旧错误当新补证 |
| 随机标识碰撞已有目录 | 在创建 Docker exec 前拒绝，旧证明不改 |
| 证明来源、UID、parent、PID／启动时刻不符 | 保留原拒绝与隔离，不发放许可 |
| 新监督器尚未发布证明 | 等待本次位置的证明，不提前消费前一次文件 |
| 无法证明执行及输入已收口 | 保留现场，不能标记目标通过或重发未知输入 |

### 5. Scenarios and Examples

- 正常：同一个 projects 工作第一次结束后恢复，逻辑 source 和 session 相同，第二次 handle、证明与许可位置不同，匹配本次内核 PID 后启动。
- 边界：旧许可和新证明指向不同 PID 时，保留旧证据；新尝试只等待自己的许可。标识冲突则明确拒绝。
- 错误：把 sha256(source) 同时用于可复用的额度游标和每次启动证明目录。修正：额度游标保持稳定，运行目录按尝试独立，分别遵循各自生命周期。

### 6. Tests Required

- test_capture_settings_runtime.CaptureSettingsRuntimeTests.test_repeated_start_uses_current_proof_and_preserves_previous_attempt：两空间×两捕获模式，延迟发布新证明，确认旧 PID 不被采用、旧证明／许可／结果不被覆盖、原 session 续接且旧认证错误不重放。
- test_attempt_directory_collision_does_not_overwrite_old_proof：已有目录保持原字节，Docker exec 不创建。
- test_projects_quota、test_pi_interaction、test_projects_terminal、test_account_runtime 和运行环境／准入回归：原来源、会话、额度、交互与失败保护保持。
- 真实本地 Docker 监督器与合成 driver：重复启动的内核身份、许可、退出和定向清理均核对；测试无真实模型请求。捕获网络配置替身不能宣称验证完整生产 MITM 链路。

