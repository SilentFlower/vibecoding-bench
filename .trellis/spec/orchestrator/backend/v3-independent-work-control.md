---
applies_to: [services/orchestrator/**, services/gateway/src/service/account_work.rs]
triggers: [独立接单, 账号整体停用]
---

# 独立接单与账号整体停用契约

## Scenario: 独立接单与账号整体停用

### 1. Scope / Trigger

修改网关账号工作准入、编排整体启停、工程/养号运行控制或计划恢复时适用。API 接单偏好、健康资格、业务计划与整体启用各自保存。

### 2. Signatures

- 网关 `GET/PUT /admin/accounts/:id/work-control`；PUT 接收 `api_accepting?:bool`、`work_enabled?:bool`、`expected_revision?:i64`，拒绝附加字段和空增量。
- 编排 `GET/PUT /api/accounts/{aid}/work-control`、`/api/gateway-accounts/{gateway_id}/work-control`；PUT 接收 `enabled:StrictBool`，拒绝附加字段。
- 网关增量表 `account_work_controls(account_id BIGINT PRIMARY KEY, api_accepting INTEGER DEFAULT 1, work_enabled INTEGER DEFAULT 1, revision BIGINT DEFAULT 0)`，所有列非空；迁移 `gateway.account-work.7`。
- `AccountWorkCoordinator.change(account_id, enabled, *, expected_gateway=None)`、`snapshot(account_id)`、`start()/recover()/close()`。原 `app_settings` 分别以 `account_work_control:<aid>` 和 `gateway_work_control:<gateway_id>` 保存工程账号及无工程绑定的网关账号操作。保留 `id/enabled/phase`，增加原绑定 `gateway_account_id`、`retry` 和按进度写入的 `gate_closed/tasks_stopped/stop_id`。
- `EnvironmentMaintenance` 的私有字段 `work_stop` 为 32 位小写十六进制原操作号，`resume_running` 仅用于同一整体停用的过期许可对账。公开环境维护入口沿用原参数。
- 工程/养号运行控制 `ProjectsControlIn.disable_schedule:StrictBool=True`；新界面只暂停/停止当前运行时明确提交 false。

### 3. Contracts

- 网关快照返回 `api_accepting/work_enabled/revision/admitted_requests/phase/coordinated`；phase 为 enabled/draining/disabled。未保存记录默认两个开关开启、revision=0。原 status 继续表示健康资格。
- 开关保存和 `admit` 共用同步边界；请求进入账号队列前登记，许可随响应体终结或取消释放。关闭只拒绝此后登记的新请求，已有排队、JSON 和 SSE 沿原预算与活动许可正常结束。换到其它账号时重新核对目标准入。
- 整体操作在原身份锁内保存 `pending`，工程账号同事务写 `accounts.enabled=0`。停用先关闭网关工作准入，在身份锁外停止新任务，等待已接纳的请求和原工作收尾，再沿已有环境的停止流程核对实际结果。启用先准备符合资格的已有环境，再打开工作准入。账号资格、凭据状态和 `api_accepting` 保持独立。首次登记继续走原入口。
- 编排返回 `enabled/desired_enabled/phase/active_work/api/operation_id/message`。按钮按最新目标 `desired_enabled` 展示反向操作。`pending` 表示后台正在接续，`draining` 表示原请求或任务正在收尾，`reconcile` 表示需核对。占用读取失败时 `active_work=null`。完成后为 `enabled` 或 `disabled`。
- 每个账号只保留当前操作的等待。后台和重启恢复在账号锁内重读操作号和绑定，重新取得平台准入。反向选择换号，若旧操作已进入实际停机，仅沿原 `stop_id` 核对遗留许可。等待期间只读已关闭的网关。网络故障从 5 秒开始退避，最长 300 秒。完成后撤下计时器。
- SSH 停机许可来源由 `work_stop_owner(scope, generation, operation_id)` 绑定节点、工程和网关账号、分配、环境、代次和操作号。丢失回执后复核原许可和实际停机，保留原角色。重新启用且许可已过期时，节点在环境锁内确认原三角色仍完整运行才可回报 `running=true`。本机接续核对同号 `execution.json`、代次、容器及租约。
- 重复启用先核对两端目标已达成，直接只读返回，保持运行中的准入。停止重试复用原 operation_id，在单运行可重入锁内按原 quota_attempt 与 token 清理，保留 stop_requested_at；同线程清理回调的重复停止沿原 stopping 状态幂等返回，跨线程继续串行。隔离环境对账在原 environment_lock 内核对 environment_id/generation；旧代次禁止清理新环境。
- 计划到期与启动之间并发停用仍保留原触发时间；重启时为原中断计划保留下一次检查，已有未知动作、失败、额度冷却和业务阻塞保持原约束。整体恢复使用保存的独立开关与计划。
- `V3_RUNTIME_URL` 非空时，网关整体工作写入要求原内部服务身份；浏览器经原管理会话与精确 runtime bridge 白名单进入编排协调。独立 API 接单使用热更新入口。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 编排 enabled 错类型、附加字段或缺 PUT 正文 | 422，原意图保持 |
| 网关空增量或旧 expected_revision | 400，原开关保持 |
| 已关联部署直接从普通管理入口写整体开关 | 原内部身份核验拒绝 |
| 新请求到达已关闭账号 | 503 或沿原调度策略选择其它合格账号 |
| 网络瞬断或真实工作占用 | 保留同号操作并由后台接续。已完成的任务停止只执行一次 |
| 原绑定变化、环境证明冲突 | 保留现场供核对。旧重试禁止作用于新绑定 |
| 页面收到 503 且错误代码为 `system_maintenance` | 当前标签页暂存账号、目标与开关修订，账号页可见时重新核对修订并续交。反向点击撤回等待，修订变化丢弃旧操作，退出登录清除等待 |
| API 活动期间整体关闭 | 既有请求正常完成，观察实际占用后收口 |

### 5. Scenarios and Examples

- 正常：提交 `{"api_accepting":false}`，已有 SSE 完整结束；养号和工程按各自计划继续。
- 边界：整体停用跨过计划时间，恢复启用后原计划重新检查；重复启用期间运行准入保持开启。
- 错误用法：把 stopping 当成已清理成功。正确处理：沿同一操作和执行代次实际重试，隔离现场完成对账后才能宣布收口。
- 错误用法：用账号 status 承载接单偏好。正确处理：独立保存 api_accepting，原认证、额度、节点和维护资格继续生效。
- 停用后原 SSE 仍在收尾，用户改选 `{"enabled":true}`。旧计时器取得锁后发现操作号已变，直接退出。若停机已在节点执行，核对旧许可后再恢复原环境。

### 6. Tests Required

- 网关真实 HTTP SSE 覆盖 legacy/v3 下关闭接单与整体关闭、原流完整、新请求拒绝、排队许可和取消回收；热更新验证健康状态、凭据和活动租约保持。
- `test_account_work_control` 覆盖部分成功、重启、同操作重试、重复启用和未知观察；`test_account_work_recovery` 覆盖失败停止、并发单执行、旧 quota_attempt、隔离环境及环境换代。
- `test_cluster_environment_management` 验证停机回执丢失、同代过期许可、发送前断流和重新启用后拒绝迟到命令。`verify_execution_node_visibility.py` 验证维护期间撤回、页面刷新续交、修订变化和启用中的按钮方向。
- `test_project_plans.ProjectPlanTests.test_repeated_internal_stop_does_not_clean_same_execution_twice`覆盖原清理回调重入；只清理一次，原运行最终成为stopped。
- `test_projects_schedule` 覆盖整体停用跨过触发时间、预查后并发停用、重启前后恢复、独立暂停保留计划及原业务阻塞。
- 真实浏览器验证独立开关、收尾进度与恢复偏好；迁移注册和数据库定义检查覆盖增量表。

