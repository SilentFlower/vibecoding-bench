# 迁移目标撤销与重试

## 1. Scope / Trigger

用于 CC 和 AGY 在中央归属提交前撤销目标，以及后续新操作准备或撤销时核对既有停止副本。中央归属和停机阶段见 [人工节点集群、所属执行与停机迁移](./v3-cluster-migration-core.md#scenario-人工节点集群所属执行与停机迁移)。

## 2. Signatures

- 共用 `NodeExecution._previous_copy(root: Path, intent: dict) -> tuple[dict, list]`，输入意图中的操作、节点、账号、环境与目标 revision 为本次已校验范围。
- `node-migrations/<旧操作>/revoked.json` 是协议 1 的目标撤销收据。字段为 `operation_id, node_key, account_id, environment_id, revision, phase`，阶段固定为 `revoked`。

## 3. Contracts

- 目标原副本须有 `node-fence.json`，其版本为正整数且小于或等于新目标版本。原 fence 必须属于不同操作，并精确匹配当前节点、账号和环境。
- 版本相同时，原操作撤销收据须存在且所有字段精确匹配。远程节点的 `node-assignment.json` 还须证明同一原操作处于 `fenced`。实际角色继续核对 ID、部署、环境、角色类型及 `Running=false/Pid=0`。
- 新准备把核对后的旧资料保存在本次 `previous-environment`。已撤销操作继续依据其原墓碑拒绝迟到上传和发布。

## 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 同版本且原撤销收据、fence、归属、实际角色全部匹配 | 可以继续新准备，或取消本次尚未发布的操作 |
| 同版本撤销收据缺失或字段错配 | 返回受控的「目标同版本副本缺少匹配的原撤销收据」 |
| 原操作、账号、环境、停止证明或实际角色存在冲突 | 拒绝接管，保留现场 |

## 5. Scenarios and Examples

- 中央源 revision 1 迁往目标 revision 2。中央提交前取消并确认目标已停止。新的操作仍可使用目标 revision 2，实际环境代次递增。
- 目标版本相同且只有停止容器。须获取同一原操作的撤销收据后才能接管。

## 6. Tests Required

- `test_cancelled_cc_target_can_be_prepared_again_at_the_same_revision` 调用真实准备与撤销入口，验证下一笔撤销、新准备、旧资料和代次。测试同时断言缺失或错配撤销收据、仍有实际运行角色和迟到旧发布均被拒绝。

## 迁移终态传输回收

### 1. 范围与触发

- `MigrationOperations._work()` 释放原活动计数后尽力回收。`NodeSynchronization._watch()` 从启动开始轮转补清 `node_migrations` 与 `agy_node_migrations` 的 `completed`、`cancelled` 记录。

### 2. 签名与入口

- `cleanup_terminal_migration(service, runtime, operation_id, gate=UPDATE_GATE, *, schedule=None)` 按中央、源端、目标端处理。终态入口和巡检共享 `MigrationCleanupSchedule`。SSH 使用现有令牌认证通道的 `cleanup-migration-transfer` 动作。控制镜像以 `vibebench.migration-transfer-cleanup=1` 声明能力。

### 3. 合同

- `TransferCleanupScope` 使用原归档 `protocol=1`、操作、部署、源节点、账号、环境、源分配修订，并附执行节点 `node_key`、`direction=export|import`、终态 `phase` 与 `platform=claude|antigravity`。结果字段为 `protocol`、`deployment`、`node_key`、`operation_id`、`files`、`bytes`、`retained`。
- 中央只清理 `cluster-migrations/<op>/environment.tar` 和 `<32 hex>.download`，空操作目录可移除。源端核对 `operation.json` 后清理 `exports/<32 hex>.tar`。目标端还核对每次尝试的 `stage.json`，清理其 `environment.tar`。归档临时索引只清理 `.migration-index-*` 内的 `index.sqlite` 和 `index.sqlite-journal`。
- 保留全部 JSON、旧副本、解包资料及其它路径。固定目录描述符逐层拒绝链接，普通文件须同挂载、同属主且单链接。中央使用原门禁及节点操作锁，节点使用原门禁及非阻塞环境文件锁。
- 调度键为 `(operation_id, side)`，组件身份包含节点键、配置、登记修订、当前控制容器和批次。本侧组件身份改变时可立即重检。内存调度在重启时重建，持久事实仍取 SQLite 终态。

### 4. 校验与错误

| 条件 | 结果 |
| --- | --- |
| SQLite 终态唯一且文件身份与原节点一致 | 清理允许的普通文件，重复运行核对当前文件 |
| 在途、冲突、缺少证明、嵌套挂载或链接 | 保留相应分支或对象 |
| 已收口或本批次的旧节点 | 6 小时后再次核对，换批时按新组件身份重检 |
| 暂时失联、门禁关闭、占锁或有保留项 | 当侧按 2、4、8、15 分钟退避，其它侧与已提交的迁移状态保持独立 |

### 5. 场景

- 目标取消确认后，历史 `stage.json` 的必要字段保持可识别，多个已证明的上传尝试可回收，撤销墓碑继续限制迟到发布。巡检以 SQLite 终态为准，账号页面的近期历史只用于展示。

### 6. 验证

- `test_cluster_migration_cleanup` 核对历史 Claude、AGY 终态、旧组件能力和路径保护。测试断言未到期时 SSH 调用数保持，旧组件升级和恢复后 6 小时重检均能回收。`test_cluster_agent` 通过真实私有 UDS 核对身份、阶段、环境锁及正常回收。
