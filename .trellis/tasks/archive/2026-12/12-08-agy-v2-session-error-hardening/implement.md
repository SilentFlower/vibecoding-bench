# AGY V2 实施与验证计划

## 实施顺序

1. **R1、R4 的发送边界。** 在 Rust 网关状态机和 1.5.20 监督器对齐拒绝事实。先固定发送前缺合法历史、进度后冷导入失败、输入已提交及进展未知的测试。实现回执归还、合法 Messages 独立工作区资格和二次 MCP 就绪，核对两端现行能力协商。入口为 `gemini.rs`、`interactive.py`、`tui_supervisor.py` 和现有私有拒绝字段投影。
2. **R2 会话键和取消。** 核对同一执行键贯穿 `request_session.rs`、`gateway.rs`、选择器、回执和监督器。先覆盖主、子及辅助轮并行与真实回填，再实现档位变化的隔离工作区及带工具取消的原子收口。核对升级前已登记的回执与已绑定作业。
3. **R3 收口和恢复。** 复用热交付证明、已确认退出和可见历史证据。实施 `retry`／`orphaned` 的结算判定、持续到回收的原重读、不可读后的同文单次认领及获准换账号。以原尝试、持久账本及模型实收共同验证。保留已发布新工具及真实输入错误的原保护。
4. **R4 工具与诊断。** 在现有 SQLite 只读绑定及声明核验上改用调用 ID，覆盖交错、非连续步骤、晚落盘和伪造身份拒绝。按固定码暴露工具失配和已归属上游错误。修复 `diagnostics_store.rs` 的短窗及长窗可空聚合，测试 SQLite、PostgreSQL 的空值和真实零。
5. **R5 配套。** 确定性重建候选登记标识与归档。同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 和变更的网关、编排合同。运行制品测试后用本轮网关、sender、候选及固定原版 CLI 做断网回环。
6. **R6 退役。** 先封住发送器、候选登记和旧改选入口。用本批登记包准备默认 V2，覆盖首次创建及已有旧配置的受控重建。同步账号页、默认构建及相关说明。用旧版本配置断言零派发，用现役目录验证切换。
7. **R8 撤销新增 400。** 删除 `gemini.rs` 中同批次正文不同即 `AGY_TOOL_RESULT_MISMATCH` 的选号前检查，更新 `tui_uncertain_tool_receipt_admits_only_a_scoped_followup_with_the_original_results` 的断言为独立分叉。
8. **R7 409 清零。** `agy_messages_session` 对无计费标记的 Claude Code 请求派生「会话 + 模型」作用域；对照 `bcee2bbce` 实现 AGY V2 断流后原会话「继续」接续；整理 409 出口清单并逐条处置；在 `verify_agy_native_loopback.py` 增加线上三会话真实顺序回放。
9. **R9 长流式与保活。** 复核另一窗口中断前已接好的 `gemini/keepalive.rs`、`replay.rs`、`runtime_transport.rs`（`agy_tui_stream`）、`tui_stream.py`、`supervisor.py`、`agy_environment.py` 与 `images/v3/Dockerfile` 标签；补单测与 V2 回环；同批完成 `before_send` 范围、搜索等待超时与图片追问回环。
10. **R5 收尾。** 所有内核改动完成后重新生成登记包，更新 `agy_kernel_release.py` 与 `SYSTEM-UPDATES.md` 中的摘要（当前 `ff66d85c…` / `9ea3d3ab…` 为中断前的值，需重算）。
11. **质量检查。** 核对 A1–A9 的实际结果、回执状态及收件次数。各阶段的变更随同对应测试保留精确文件范围，以网关和候选版本配套作为回退单元。

## 接手进度

- 原实施窗口与另一窗口已停止，工作区由当前会话接手。Claude V2 部分已拆出并提交为 `bcee2bbce`、`78189fff5`。
- R3 中断后同正文重试：用户决定立即分叉生成完整回答（撤回 FBK-001 的片段重放保留）。
- R3 次数：用户决定对齐 CC V2，不限次数、同一时间一个分支；需移除失败分支上的一次性 `recovered` 限制，保留成功后过期的 410。
- 已完成：`replay.rs` 移除片段重放；`gemini.rs` 切版回收、重读判定、续轮重读条件恢复原样，删除 R8 新增 400 检查并更新单测断言。
- 另一窗口的子代理提示词功能已作为 `7d0dc71d5` 推送。本地两个提交已接到其上（`3998ba224`、`da86d95ad`），工作区只剩本任务改动；接续前的完整快照保存在 `refs/wip/agy-v2-snapshot`。
- R3：V2 结算的单次额度只保留给 V1/Gemini，恢复历史每次派发都保留；单测覆盖连续两次中断后的第三次分叉。热续回环改为收口后立即分叉、回复不含片段。
- R7：无计费标记请求按「会话 + 模型」派生键；文本续问改为同前缀后继认领（`text_history_after`），后继执行遇到同文未决、超时或已取消时转独立工作区；文本超时回环改为原样重试独立生成一次；工具历史回环新增线上顺序回放并断言零 409。409 出口处置见 PRD R7。
- R9：`before_send` 已由 `_owns_submission` 限于 submit/search，`search()` 的拒绝均在线程启动前；原轮等待搜索收尾加 `SEARCH_STOP_SECONDS` 上限；图片追问无 V2 回环覆盖，已撤回 `messages_history_followup` 的图片扩展。
- R5：登记包按本轮内核重算，V2 身份 `15ec89d6…`，归档 301142 字节、SHA-256 `497e5a5a…`，`prepare-registration` 正式入口核验通过；登记文件数断言更新为 78。

## 验证矩阵

| 验收 | 必核对的路径与证据 |
| --- | --- |
| A1 | 直接预检拒绝及收到进度再拒绝。正文、历史和超时重发标记决定是否分叉。检查原回执、同一公开请求唯一派发与已发送轮仍受保护 |
| A2 | 主轮与两个子代理并行、重复及工具回填，同会话不同令牌，无标记的真实辅助及普通纯文本，完整历史与合法新对话切档，取消后重试及新问题，旧格式待回填记录 |
| A3 | 进程退出与换版，首帧前、已有可见正文、重读过期，冷／热两条续轮，恢复后新工具精确归属，合格账号换号，同文多请求、重启、迟到终态、已发布批次及额度耗尽 |
| A4 | 首进程旧标记与新进程事件顺序，实际写入点，工具执行记录晚落盘、非连续及混合、不同轨迹及参数，429／503 与受控日志码，SQLite 和 PostgreSQL 的短窗／长窗核对 |
| A5 | 正常成功重读、原轮热续追加文本、权限和原工具 ID、防重、现役 V1／Gemini 协议行为，确定性归档和回环使用的实际候选身份 |
| A6 | 首次创建默认 V2、旧内核配置排空重建、现役显式选择保留、缺登记归档、退役的待切及新派发拒绝、V2 独立及关联搜索 |

## 验证命令

在 `services/gateway` 中运行以下命令。回环前重新构建本轮网关和发送器。

```bash
cargo fmt --check
cargo test --locked --lib service::gemini
cargo test --locked --lib service::gateway::tests::agy_messages
cargo test --locked --lib service::request_session
cargo test --locked --lib service::diagnostics
cargo test --locked --lib store::diagnostics_store
cargo test --locked --test agy_sender_test
cargo test --locked
cargo build --locked --bin claude-code-gateway --bin account-sender
```

用临时 PostgreSQL 验证双库存储合同。启动隔离实例后，将 `CC2API_DIAGNOSTICS_TEST_POSTGRES_DSN` 指向该实例的专用测试库。

```bash
cargo test --locked --lib store::diagnostics_store::tests::postgres_diagnostics_storage_contract -- --ignored
```

在仓库根用项目 Python 环境核对监督器、固定候选和确定性登记包。登记包的输出目录使用独立临时路径。

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_agy_artifact.py'
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s services/orchestrator -p 'test_agy_kernel_selection.py'
.venv/bin/python -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$AGY_REGISTRATION_TEST_DIR"
```

`AGY_OFFLINE_IMAGE` 指向经本机核验的固定原版测试镜像。回环在断网容器使用本轮网关、发送器及候选。同文恢复与签名校验复用现有监督器和回环夹具。进程异常、维护取消、两类重读窗口和新进程 MCP 就绪的断言并入对应场景。若镜像需要单独的 glibc 目录，按现有参数传入。

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --text-timeout-recovery --capture-off
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --tool-history-timeout-recovery --capture-off
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --tui-search --capture-off
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --continuation-modes
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --parallel-tools
npm --prefix apps/web run build
```

## 本地验证记录

- 网关全量通过 951 项。Gemini 定向通过 44 项，发送器通过 7 项。独立 SQLite 和 PostgreSQL 核对了短窗空值、源用量未知与真实零。`cargo fmt --check` 的报告和改动前基线对比，移除了一个格式差异，新增差异为零。
- 部署测试通过 401 项，编排 AGY 测试通过 151 项。最终登记包的两个模块通过本机断网镜像的启动探针。现役发版探针用镜像制品核对两代准备、零模型提交及正常和异常退出。
- V2 两条回环确认完整文字历史分叉、子代理隔离、热续追加、进程异常及切版取消后的原片段重读、一次恢复和恢复成功后再次提交返回 410。搜索回环确认独立和关联查询、域名过滤、原调用单次回填及取消收口。V1 四种续轮及开流边界、并行工具和防重、搜索与 Read 截断前缀、内核切换在隔离回环通过。
- 前端构建、账号页和运行环境页的浏览器验证通过。发送器旧配置的状态可读，旧配置的新作业在发送前返回退役提示。

## 实施准备

- 先核对任务评审状态，再用 Trellis 工作流进入实施。相关合同为网关的「反重力工具续轮与开流失败边界」「AGY多平台请求记录与受控阶段采集」，编排的「AGY 1.5.20 候选登记与改选」「AGY 1.5.20 V2 账号提示词和请求兼容」以及各自测试规范。
- 现有编译环境有 Cargo、项目 Python 和本机 Docker。回环镜像的具体执行体和 PostgreSQL 隔离实例在实施验证时核对。验收记录保留实际运行命令与输出。
