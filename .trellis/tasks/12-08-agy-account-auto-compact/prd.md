# AGY 账号级自动压缩阈值配置

## Goal

让管理员在 AGY 账号上配置 AGY CLI 的自动压缩阈值。V2 交互终端按账号设置启动 AGY 进程；未配置的账号保持 AGY 原厂默认行为（新模型约 512K 触发压缩）。

## Background（已核实事实）

- AGY CLI 1.5.20 二进制内置按模型的自动压缩配置 `CASCADE_USE_EXPERIMENT_CHECKPOINTER`：若干新模型的 `max_token_limit` 为 `512000`，其余为 `256000`、`840000`（1M 上下文的 Claude 变体）或 80K～160K 的旧模型档。压缩使用同模型（`CHECKPOINT_STRATEGY_SAME_MODEL`），单次最多输出 32768 token。
- AGY CLI 支持环境变量 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 覆盖阈值，可填 token 数（`700000`）、`K`/`M` 简写（`800K`、`0.5M`）或百分比（`80%`），上限为模型上下文窗口；`/context` 会显示当前生效的阈值。二进制中未见可完全关闭自动压缩的开关。
- gemini-4-neon 对应的内部模型编号依赖账号运行时拉取的模型映射，本地无法确认，因此「neon = 512K」尚未实证。
- 断网回环实测：AGY 1.5.20 在 `AGY_CLI_AUTO_COMPACT_OVERRIDE=5M`（超过 1M 上下文窗口）时 V2 进程正常启动并应答，无需网关上限。
- V2 启动 AGY TUI 的进程环境只包含固定变量，没有压缩覆盖：`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/interactive.py:632-641`。进程环境在启动时固定，热会话进程跨多轮复用。
- Claude 原生运行时已显式设置 `DISABLE_AUTO_COMPACT=1`：`services/gateway/src/service/native_runtime.rs:876`。
- 现有可复用模式是 `agy_progress_prompt`：网关 `accounts` 表独立列（`services/gateway/src/store/account_store.rs:381`）、管理接口局部更新省略时保留原值、私有绑定能力位 `agy_progress_prompt_protocol=1`、请求私有信封 `system_prompt_policy.progress_prompt`、监督器在会话中冻结 `effective_progress_prompt`（`tui_supervisor.py:596-626`）。合同见 `.trellis/spec/gateway/backend/service-architecture.md:2268-2317`。
- `AgySenderConfig` 使用 `deny_unknown_fields`（`services/gateway/src/service/agy_contract.rs:178`），在冻结发送配置中加字段会让旧发送器拒绝新配置，需要能力位协商。现有能力位做法：账号镜像标签 `vibebench.agy-progress-prompt-protocol=1` 且内核含对应文件时，编排器在绑定中写入 `agy_progress_prompt_protocol=1`（`services/orchestrator/agy_environment.py:358-360`），网关读取于 `services/gateway/src/service/runtime_transport.rs:381`。
- 监督器复用热进程的判定在 `tui_supervisor.py:1554-1561`：不可复用时关闭旧进程；若该会话有必须由原进程接收的待回填工具批次（`required_actor`），不可复用会直接返回 `agy_tui_session_uncertain`（409）。空闲进程回收在 `tui_supervisor.py:1012-1020`，凭据换代即按此方式让旧进程失效。
- 非热会话由 `Conversation(..., previous)` 以原生 `--resume <session>` 起新进程接续，读取 AGY 自身会话库，不经调用方历史冷导入：`interactive.py:953-989`。

## Requirements

- **R1 账号设置**：AGY 账号新增独立字段（暂名 `agy_auto_compact_override`）。空值表示使用 AGY 原厂默认；非空值只接受 AGY 支持的三种格式：正整数 token 数、`K`/`M` 简写、`1%～100%` 百分比。创建缺省为空，局部更新省略时保留原值，非 AGY 账号受控拒绝。SQLite 迁移与 PostgreSQL 初始化同步增加该列。
- **R2 管理页**：AGY 账号编辑页提供该设置，带格式校验与说明（默认 = AGY 原厂阈值）；账号卡片或详情可回读当前值；390px 布局可用。
- **R3 下发**：网关按实际选中的 AGY 账号把设置放入 V2 私有请求信封；V2 监督器启动 AGY TUI 进程时，有值则设置 `AGY_CLI_AUTO_COMPACT_OVERRIDE`，无值则不设置。账号镜像或内核不支持该能力时省略字段，行为与现状一致。
- **R4 立即生效（用户已确认）**：修改阈值后，同账号会话的下一轮请求即按新值运行。监督器复用热进程前比较该进程启动时的阈值与本次请求的阈值；不一致时关闭旧进程，用原生 `--resume` 起新进程接续同一会话，会话 ID 和对话历史不变。例外：热进程正挂着待回填的工具批次时（`required_actor`），本次工具回填仍交给原进程完成，下一轮再换进程，不能因此返回 `409`。在途请求不打断。
- **R5 可观测**：请求诊断记录本次 AGY 进程实际生效的阈值（空 = 原厂默认）以及是否因阈值变化换了进程。
- **R6 制品同步**：改动 `agy-candidates/tui-1.5.20/` 后按 `c6c64304b` 的流程同步内核登记摘要、归档哈希与规格文档。

## Acceptance Criteria

- [ ] **A1（R1）** 管理 HTTP + SQLite/PostgreSQL：两个 AGY 账号分别保存不同值、清空恢复默认、非法格式（如 `0`、`120%`、`abc`）受控拒绝、局部更新不丢值、非 AGY 账号拒绝；迁移重跑幂等。
- [ ] **A2（R2）** 浏览器验证账号页保存、重新编辑回读、非法输入提示与 390px 布局。
- [ ] **A3（R3）** 断网回环：配置 `800K` 的账号，AGY TUI 子进程环境含 `AGY_CLI_AUTO_COMPACT_OVERRIDE=800K`；未配置账号的子进程环境不含该变量；能力位缺失时请求照常成功且不带该字段。
- [ ] **A4（R4）** 断网回环：同一会话先以默认值完成一轮，改为 `90%` 后下一轮由新进程（`--resume` 原会话）应答且环境变量为新值，会话 ID 与历史连续，零 `409`；热进程挂着待回填工具批次时改值，工具回填由原进程完成一次，随后的新一轮换为新进程。
- [ ] **A5（R5）** 诊断详情可见实际阈值与换进程标记，不含凭据或正文。
- [ ] **A6（R6）** 内核登记摘要、归档长度与 SHA-256 一致，既有 V2 工具续轮、文本续问、热续追加文本回归保持通过。

## Out of Scope

- AGY 1.5.20 V1（language server 单轮桥接）与已退役的 1.5.9。
- 全局默认值或按模型分别配置。
- 线上发布与换批。

## Dependencies

- 前置任务 `12-08-agy-v2-session-error-hardening`（含 1.5.9 退役）已提交为 `ce05235ea`，回归测试修正为 `ed58c3d41`；本任务在其之上实施，上述行号均按该提交核对。
