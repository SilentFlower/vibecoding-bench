---
applies_to: [services/orchestrator/cluster_*.py]
triggers: [节点迁移额度交接, 上传续接, 历史抓包, PMTU, SSH死隧道自愈]
---

# 节点迁移后额度交接、上传续接与 SSH 网络自愈

## Scenario: 节点迁移后的额度交接、上传续接与历史抓包

### 1. Scope / Trigger

- 本机与 SSH 节点双向或连续迁移、API 额度证据重读、上传中断续接及已结束工程的抓包查询适用。

### 2. Signatures

- `register_api_quota_cursor(connection, data, account_id, identity, environment_id, *, remote) -> None`；来源仍为 `api:<environment_id>:<identity>`。
- `quota_observation_cursors` 保持原结构；交接更新 `path/file_identity/byte_offset`。额度状态 JSON 的 `auth_verified_at` 保存完整人工核验的 UTC 秒时序。
- `MigrationFiles.stage(ImportStage)` 返回 `uploaded:bool,upload_state:empty|complete|incomplete` 及原 `protocol/node_key/operation_id/transfer_id/revision`。
- `NodeMigrations.renew_transfer(operation_id, previous, transfer_id) -> dict` 保存 `checkpoints.transfer={transfer_id,previous_transfer_ids}`；初始 `checkpoints.execution.transfer_id` 保持冻结。
- Node 私有操作 `project-history-capture` 使用 `ProjectHistoryCapture(NodeLocation)`，追加 `generation:int>=0,namespace:projects|warmup,work_id:32位hex,relative:str|null`。返回 `{protocol:1,node_key,history:{reference:<原请求>,capture:<原脱敏摘要或预览>}}`。

### 3. Contracts

- API 游标仅在同账号、同身份、同环境的系统固定本机证据和中央远程镜像路径间交接。同路径保留字节进度；切换路径清空文件身份并从零消费。额度窗口及已用恢复机会仍保存在原表，禁止以迁移清空。
- 远程读后与登记事务内核对分配／代次，本机登记也核对当前本机 ready 归属。消费以已打开文件的 fstat 身份读取，提交 CAS 比较来源、身份、路径、旧文件身份和字节位置；API 消费同时核对冻结分配／代次，拒绝往返迁移后的迟到写入。
- 历史认证错误只能按真实时序进入状态。完整人工核验解除门禁后保存 auth_verified_at，较旧或同次历史错误重读不能再次收口任务。较新的真实错误保持原保护。旧允许样本不得清除较新的恢复占用。
- 上传不完整状态由有限结构化回执表达，中央按专用异常进入新尝试登记。新尝试只允许在原 exporting 阶段且没有 target／cancellation 检查点时 CAS 认领；先持久后执行，旧部分文件和原包身份保留。完整上传未知回包重读原结果；已核验／发布的包变化继续报错，禁止作为普通中断换源。 最终激活和 committed 后的协调器重建同样读取持久化 transfer 检查点；缺少该检查点的旧操作才读取 execution 初始尝试。
- 已结束工作抓包与活动执行定位分开。中央从真实工作及当前环境确定查询；历史账本保留原节点。当前资料已完成迁移时，从当前节点读取原 `flows/group-sha256(namespace/work_id)[:20]`，旧节点离线不影响已迁移资料。
- 历史查询在 Node 只读锁内核对安装、账号／环境、分配和代次，复用原 capture_summary／capture_file_preview，保持空间隔离、文件白名单与脱敏；不准备运行时或启动角色。中央读后复核归属／代次，并核对完整查询回执。
- 新 Node 操作同时进入 Agent、轻量客户端与 SSH 操作／短查询白名单。中央与 Node 按同批控制组件发布；回滚前收口活动的新 transfer 检查点操作。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 固定 API 路径迁出／回迁 | 交接游标，保留原额度及许可 |
| 其他身份、未知路径、旧归属或迟到游标 | ValueError 或拒绝提交，保留新位置和原事实 |
| 人工核验后重读旧认证错误 | 门禁保持解除；新真实错误仍触发原保护 |
| 未核验的部分上传 | 回执 incomplete，原迁移登记新尝试 |
| 新尝试已经提交，激活回包未知或协调器重启 | 继续激活已发布的新尝试，保持原归属和准备结果 |
| 上传尝试 CAS 失配、取消或已发布 | 拒绝换源，沿原操作核对 |
| 历史抓包旧代次、错环境、目录链接、越界／私有文件 | 拒绝读取，公开入口沿原 404 合同 |
| 历史资料读取期间归属变化 | 拒绝迟到结果，不准备新环境 |

### 5. Scenarios and Examples

- 正常：本机 10% 游标迁出后消费远程 20%，回迁消费新 60%，再次迁出消费新 70%；逻辑来源保持。
- 基础：没有 transfer 检查点的旧迁移沿初始尝试；上传已经完整时重用原结果。旧额度 JSON 缺少 auth_verified_at 时沿既有观察时序处理。
- 中断：原尝试留下 partial 文件，新尝试先登记再上传；完整上传回包丢失并重建协调器后，继续同一迁移并复用已完整文件。 激活请求必须引用新尝试；committed 后激活回包丢失时，重建协调器仍引用相同新尝试，目标准备保持一次。
- 错误用法：直接覆盖 API 游标为任意路径、删除部分上传、为历史本机工作虚构远程操作。正确处理：核对固定来源后交接、保留旧证据并登记新尝试、使用独立的历史只读定位。

### 6. Tests Required

- `test_cluster_quota`：本机↔远程连续交接、两个真实 Node 数据根、旧位置迟到消费和未知路径保护、完整人工核验后换代重读及新认证错误。
- `test_cluster_migration_files/test_cluster_migration_runner`：真实部分文件、上传完成回包未知、协调器重建、CAS／取消后拒绝、已核验包和链接保护。 节点激活替身核对实际已准备尝试，覆盖新尝试的最终激活及 `test_renewed_transfer_activation_resumes_after_committed_response_loss` 的提交后重启续接。
- `test_cluster_project_capture/test_cluster_projects_terminal`：双空间实际文件、真实迁移归档、旧节点离线、原账本保持、零运行时准备、scope 和路径拒绝。
- `test_cluster_agent.NodeAgentTests.test_history_capture_through_real_ssh_light_client_and_actor`：真实隔离 SSH→轻量客户端→UDS Actor→原文件；Docker exec 使用明确命令替身，保持零真实账号请求。


## Scenario: 全容器 PMTU=2、SSH 死隧道自愈、节点 SSH 代理与额度忙碌回退（v1.60.0–v1.60.6）

### 1. Scope / Trigger

- Trigger：跨洲 TCP PMTU 黑洞导致大包/镜像单流挂死；SSH 隧道 `.sock` 进程退出后永不自愈；客户端断连刷 ASGI 未捕获异常；远端额度共享锁或过渡态触发报错；为远端节点配置经由代理目录的 SSH 代理线路（零库迁移）。
- 实现依据：`deploy/flower2api/compose.yml`、`services/orchestrator/{account_isolation.py,cluster_deployment.py,agy_auth.py,cluster_ssh.py,cluster_transport.py,cluster_quota.py,cluster_ssh_proxy.py,cluster_nodes.py,cluster_api.py,cluster_service.py,proxy_references.py,proxy_sync.py,main.py}`、`services/gateway/src/service/runtime_bridge/node_proxy.rs`。

### 2. Signatures

- `cluster_ssh.{tunnel_alive, tunnel_pid, ensure_tunnel, invalidate_tunnel(pid=...)}`；`cluster_transport.{forward, response_body}`。
- `cluster_quota.read_api_quota(...) -> dict`（遇 `BlockingIOError` 或过渡态返回 `{'scope': ..., 'busy': True}`）；`RemoteApiQuota._pull(...)` 核对 `scope` 后抛出 `RuntimeBusy`。
- 节点代理线路管理：`GET /api/nodes/{node_id}/proxy-selection`、`PUT /api/nodes/{node_id}/proxy-selection`（载荷 `NodeProxySelectionIn`，含 64 位小写十六进制 `selection_revision`、`proxy_id: str | None`、`proxy_revision?: str | None`）；主机密钥探测携带同口径可选目录代理参数。

### 3. Contracts

- **容器网络与 CRIU 权限**：`compose.yml`（`gateway`/`orchestrator`）、`account_isolation.py`（账号共享 `network` 容器，由 `sender`/`cli` 继承同一 netns）、`cluster_deployment.py`（远端节点控制容器）及 `agy_auth.py`（临时认证容器）统一设置 `sysctls={"net.ipv4.tcp_mtu_probing": "2"}`，新连接直接从 `base_mss` 起步避开低 MTU 黑洞。Debian 13 下账号容器补充 CRIU 所需 AppArmor 权限配置。
- **SSH 隧道自愈与转发异常边界**：`cluster_ssh.py` 在 `_forward` 清理已退出原进程组，`ensure_tunnel` 建连失败保留 `targets`，`invalidate_tunnel` 按事前 `pid` 隔离防止误杀已重建的新隧道。`cluster_transport.py` 在归属锁外检活隧道、发送前自愈重建（失败返回 `502` / `before-send`）；发包后遇 `RequestError` 坚持单次提交返回 `502`（不重试）并快速失效旧隧道，发前输出脱敏 warning。`response_body` 捕获 `RequestError` 释放 `upstream`/`client`/`account_streams`/`UPDATE_GATE` 并保留 `CancelledError`；`forward()` 消费请求体阶段捕获 Starlette `ClientDisconnect` 返回 `499` 且**不**失效健康隧道。
- **额度读取共享锁与过渡态**：`read_api_quota` 捕获非阻塞共享锁 `BlockingIOError` 以及 `fencing`/`fenced` 过渡态返回 `{scope, busy: True}`，调用方转 `RuntimeBusy` 顺延后台巡检，准入/收尾保持 fail-closed。
- **节点管理 SSH 代理线路（零库迁移）**：通过 `cluster_ssh_proxy.py`、`cluster_nodes.py` 与网关 `runtime_bridge/node_proxy.rs` 及 `proxy_references.py` 协同管理节点 SSH 代理绑定、引用保护与代理目录同步；直连模式不传 `proxy_revision`，目录代理模式使用乐观锁 `selection_revision` 与 `proxy_revision` 校验，不新增数据库迁移版本。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 隧道发送前已死且重建失败 | 返回 `502`（`before-send`），保留目标定义供下次恢复 |
| 隧道发送后遇 `RequestError` 或流中途断开 | 记录脱敏单行 warning、按 PID 失效死隧道并释放计数，单次提交返回 `502` 不重试 |
| 请求体消费期客户端断开（`ClientDisconnect`） | 收口发送任务返回 `499`，不刷 ASGI 栈、不误杀 SSH 隧道 |
| `api-quota-read` 遇共享锁冲突或过渡态 | 返回 `{scope, busy: True}` → `RuntimeBusy`，巡检顺延 |
| 删除仍被节点 SSH 代理引用的目录代理，或 `selection_revision` 过期 | 代理目录删除拒绝 / `PUT proxy-selection` 冲突拒绝 |

### 5. Scenarios and Examples

- 正常：远端 `de` 节点容器重启或隧道静默断连后，下一笔请求发前 `ensure_tunnel` 自动重建新隧道并正常 200 转发。
- 边界：所有运行中 `flower2api-*` 容器内 `/proc/sys/net/ipv4/tcp_mtu_probing` 均为 `2`；`agy-auth` 返回 503 前仅按严格白名单记录脱敏字段，绝不输出凭据、授权码或代理账密。
- 错误用法：在 `forward()` 捕获客户端断连后调用 `invalidate_tunnel()`，导致同节点其余健康请求被误杀。正确处理：仅区分 `ClientDisconnect -> 499`（不失效隧道）与上游传输 `RequestError`（按 PID 失效旧隧道）。

### 6. Tests Required

- `services/orchestrator/test_cluster_ssh.py`、`test_cluster_transport.py`、`test_cluster_quota.py`、`test_agy_auth_api.py`：验证死隧道自愈、PID 隔离、发前/发后 502、`ClientDisconnect -> 499`、`BlockingIOError -> busy` 及脱敏日志金丝雀断言。
- `services/orchestrator/test_cluster_ssh_proxy.py`、`test_cluster_nodes.py`、`test_proxy_references.py`、`test_proxy_sync.py`、`test_cluster_main.py`：验证节点代理线路 CRUD、乐观锁、引用保护与代理同步。

