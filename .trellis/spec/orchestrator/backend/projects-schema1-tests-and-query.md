---
applies_to: [services/orchestrator/project*.py]
triggers: [有界只读查询, schema 1测试]
---

# Schema 1 验证与项目/账号有界只读查询

## Scenario: legacy 内容 schema 1（示例与测试）

### 5. Scenarios and Examples

- 正常：创建 `{ "account_id": 1, "name": "本地迭代", "project_keys": ["project-001", "project-002"] }`，两个实例路径均为空。实际启动后才创建各自目录；账号有容量时两个项目真正并行，每个计划在同一个 Run 内验收两步。
- 边界：一轮 2＋2＋1 通过后轮换；第 2 步半成品超时显示 1／2，原 timeout Run 不变，恢复 Run 只补该步。暂停和额度等待保存进度，停止后目录仍可检查。
- 错误用法：每个新 Run 重新复制 seed，或直接用退出码零推进步骤。正确做法是按实例复用目录，按 schema 取得严格释放或逐步定向暂停证明，再验收冻结候选。
- 错误用法：用整个共享 cwd 的 JSONL 计作本轮 token，或把参考路线通过称为真实模型完成。正确做法是使用 run 字节边界；真实模型通过率和用量单独观察。
- 边界：决定文件重复发布保持同一inode，文件缺失则补发；另一个连接先把Run写成success时，停止请求不能覆盖成stopped或执行第二次清理。
- 错误用法：replace后才给决定文件改权限，或为处理nlink=0而接受所有链接。正确做法是发布前设置权限，仅对已打开旧inode归零有限重试，继续保留全部校验和阶段归属核对。

### 6. Tests Required

- `python3 scripts/validate-project-library.py --root <本次测试夹具目录> --all`：数量、依赖、摘要；全部 seed 真正运行；待开发步骤不能在基线通过；所有测试参考断言可达到。该命令仅用于显式 legacy 夹具；当前正式根静态校验输出 3／13／20，新内容原生校验使用 `validate-project-scenarios.py`，不将临时夹具回写为正式内容。
- `test_project_iterations.py`：同账号不同批次及不同账号基线一致、修改隔离；100 元数据零目录；两步累积、失败修复与旧能力回归；三项目阶段轮换返回；重复接受、停止竞争、额度暂停恢复及重启；认证／清理失败阻断；不可变历史、路径和主日志边界。
- `test_project_plans.py`：严格策略、实际容量 1、固定随机队列、2＋2＋1 轮换、共享容量与持久间隔；同 Run 两步、逐步 token、业务修复、停止竞争、重复决定及父链乱序；1／2 超时接续、原 Run quota_wait、检查点／会话缺失与截断、确认丢失和禁止盲发；旧结构主键／索引／序列幂等迁移。
- 文件／停止回归：发布边界实际UID1000读取、相同决定inode不变、缺失补发、普通文档0600；open与fstat间替换、持续替换上限、非法文件与fd关闭；初始终态／SQL认领前独立连接终态／新代次／清理中终态不覆盖，不重复清理、不伪造释放，局部blocked首次原因与健康补位。
- `ProjectVerifier`：独立 Docker 正例／反例、程序超时与基础设施错误区分；控制端 umask 不影响 UID 1000 读取候选。
- `deploy/flower2api/run_local_verification.py --manifest <清单> --project-iterations-only`：合成 CLI 经过真实 Scheduler、driver、会话、清理和 Docker 验收的两步闭环。不得当作真实模型能力证据。
- `deploy/flower2api/run_local_verification.py --manifest <清单> --project-scheduling-only`：真实 Docker／driver／tmux 中两个 CLI 重叠、冻结 A 时 B 继续、同 Run 两步及 60 秒真实 timeout 后只补剩余一步；Tasks 两 CLI 和既有 passthrough 长连接跨补位／清理保持。多个验收入口顺序创建独立网络，避免测试子网竞争。
- `deploy/flower2api/verify_stack.py --manifest <清单> --browser --project-iteration`：真实 UI/API/SQLite，目录等待与重启保留、XSS、SSE 状态保持、1280/390px 明暗主题。
- `--project-scheduling-only`还须验证定向局部阻塞后兄弟及原队列后续项目继续。`--project-catalog-only --evidence-dir <新目录>`为可选100×20长测，保持默认10秒稳定等待并独立对账；部分运行不能记为全库通过。中断先停止本次标签下的写入容器，再清临时目录，保留证据及精确清理结论。
- 原 `--run-boundaries`、`--topic-followups` 分别回归；新管理桥运行 `cargo fmt --check` 与 `cargo test --locked`，保留内部路径拒绝断言。


## Scenario: 项目与账号管理状态的有界只读查询

### 1. Scope / Trigger

- 修改项目、工程养号总览、账号卡片或 `runtime_bridge.rs` 的状态查询时适用。页面不得因复用执行准入而等待观察文件消费或执行准备长锁。

### 2. Signatures

```text
ProjectsService(..., *, namespace='projects', auto_cycle=False, view_admission=None)
ProjectsService.state(account_id=None, *, summary_only=False, proof_metadata=False) -> dict
ProjectsService._verification_progress(work: dict | None) -> dict | None
ProjectsService.work_detail(work_id: str) -> dict
ProjectsCatalog.proof_contract(work: dict, snapshots: dict) -> tuple[str, dict]
_projects_admission(account, work, *, snapshot_only=False) -> dict
_warmup_projects_admission(account, work, *, snapshot_only=False) -> dict
GET /runtime/api/projects
GET /runtime/api/projects/catalog
GET /runtime/api/accounts/warmup/pi
GET /runtime/api/accounts
```

### 3. Contracts

- 当前验收提交与详情历史均按 `created_at DESC,rowid DESC` 选择。时间相同由 SQLite 插入先后决定，随机 UUID 仅表示身份；projects 与 warmup 使用现有独立 rowid 表。响应、历史字段与数据库结构保持，旧提交迟到事件仍按当前 submission_id 排除。

- 生产两空间通过 `view_admission=partial(..., snapshot_only=True)` 提供页面判定；省略该回调时沿用当前 `admission`。实际启动、恢复及输入仍调用严格 `admission`，不得用页面允许结果授权执行。
- 快照跳过 `QuotaGuard.consume`，读取已有持久额度和当前策略；不缓存跨请求的允许结果。读取执行登记用非阻塞锁，拿不到时返回 `allowed=False, reason='unavailable', retryable=True, retry_at=None`，页面消息为“执行状态正在更新，请稍后刷新”。不伪造空闲或额度充足。
- 两空间公开 `admission.cli_capacity: {active:int>=0,limit:int>0}|null`。active从同一运行锁内的jobs按账号ID计数，limit使用 `PER_ACCOUNT_CONCURRENCY`；不额外请求Docker或改变准入。锁忙、运行时缺失或非法投影保持null，不能转成0。公开层只保留active/limit，布尔值不按整数接受。
- 完整状态保留原目标、进度、历史用量与校验信息。项目目录和自动轮次目标只在一次 `state()` 内复用；已传入当前身份时依赖检查不重复读取账号，未提供时仍读取。下一请求重新取事实。
- `view()` 单独启用 `proof_metadata=True`：页面对照当前账号通过记录、冻结项目 seed 摘要及完整目标合同；历史目录仅读取受限 catalog/项目 JSON，不构造历史 `ProjectLibrary`，不扫描源码或离线制品。按冻结路径、版本和项目复用正／负合同快照，仅在本次读取内有效，不缓存账号通过判定。当前已验证内容可复用内存合同。
- `proof_contract` 拒绝越界目录、符号链接、未登记项目、非法 schema/合同入口、损坏或重复目标。它只提供页面元数据；默认 `state()`、实际启动、恢复、输入和验收仍走原 `for_work` 及完整内容校验，不能把页面 ready 用作执行许可。
- SSE 生成器通过 `asyncio.to_thread` 读取同步事件与视图，保留原 cursor、Last-Event-ID、字段及断线行为；慢磁盘读取不得阻塞认证或其他请求所在的事件循环。
- 账号列表仅用 `state(..., summary_only=True)` 的 `status,message,controller_active,schedule,work`，包括已有工作纠错消息；该内部模式不计算卡片未使用的目标与历史统计，不改公开账号响应字段。
- 管理桥共享无默认认证头／Cookie 的 reqwest 连接池，base/token 每次读取并按请求设置，保留禁代理、禁跳转和路径／方法白名单。连接与会话验证／创建期限为5秒；验证成功读完小响应体以归还连接。
- 仅上列四个有限 JSON GET 转发具有10秒总请求期限；会话验证另计，不将10秒描述为整条浏览器请求总时限。SSE、WebSocket 和长写操作不套该状态期限；原退出与维护操作沿用自身期限。不新增环境键、数据库列或浏览器参数。

### 4. Validation & Error Matrix

| 条件 | 处理 |
| --- | --- |
| 两次提交 created_at 相同且后一次 UUID 更小 | 当前进度与历史首项均为后一次；旧提交事件不进入当前进度 |
| 后台持有额度消费锁 | 页面读持久快照；真实执行仍消费新观察 |
| 执行登记锁正忙 | 页面明确未知且不可放行；真实执行仍等待原锁 |
| 登记为空 / 有其他账号登记 / 运行时未启用 | 当前账号active=0 / 仅计当前账号 / cli_capacity=null |
| 后续请求额度发生变化 | 重新判定，不复用此前允许结果 |
| 历史合同缺失、越界、链接或元数据损坏 | 不承认该前置证明；失败只在本次页面读取内复用，修复后下一请求重读 |
| 历史源码损坏但已有通过合同仍可读取 | 页面保留已接受合同事实；默认状态及真实执行继续完整校验，损坏内容不能因此启动 |
| 管理会话校验失败／网络超时 | 沿既有401／503错误，不泄露内部地址或凭据 |
| 有限 JSON 上游超过期限 | 响应头前沿既有503；已开始响应体时终止流，不声称可以改写已发送状态码 |
| SSE、长写操作或相似但未列入的路径 | 不加状态总期限，原鉴权及白名单继续生效 |

### 5. Scenarios and Examples

- 正常：同一工作连续提交时读取后一次验收进度。边界：时间完全相同仍由插入顺序决定。错误：用随机 UUID 大小判定新旧。修正：最新提交与历史列表同步使用时间、rowid 倒序，保持 submission_id 事件过滤。

- 正常：页面读取 projects 和工程养号时不扫描消费日志；真正开始下一轮时继续消费观察并复核互斥与额度。
- 边界：执行准备正在持锁，页面及时显示暂不可读取；释放后刷新重新判断。两个账号引用同项目时本次只展开一次目录，下次仍读取新目录。
- 正常：同账号登记一个CLI时两个空间均显示1/实际上限；额度拒绝时仍可显示该容量观察。错误：把null当0，或用页面容量代替执行准入。修正：未知单独展示，真正执行继续原锁和准入检查。
- 冷启动：首次打开历史较多的项目页，只核对冻结合同元数据；真正申请目标时再完整校验原冻结内容。不能让 SSE 在事件循环内同步扫描历史库。
- 错误：给全部管理请求统一设置10秒，截断事件订阅，或把快照允许结果用于启动。修正：仅限定四个普通 GET，执行保留原严格准入。

### 6. Tests Required

- `test_equal_timestamp_uses_submission_order_in_both_namespaces` 固定同时间戳并生成递减 UUID，项目和养号均断言当前进度归后一次、旧迟到事件被排除、历史顺序与真实提交顺序一致。

- `test_projects_admission`：真实线程持有额度／执行锁时快照及时完成且锁忙不可放行；严格执行等待并消费，后续请求看到新额度。
- `test_capacity_snapshot_is_account_scoped_and_keeps_zero_and_unknown`及`test_projects_feed`覆盖两空间真实0、账号隔离、锁忙/运行时缺失未知，以及非法类型过滤和额外字段脱敏。
- `test_projects_feed`：真实页面使用快照回调；卡片五字段等价；多账号目录请求内复用、跨请求重读，进度与历史读取保持。
- `test_projects_catalog`、`test_projects_dependencies`：真实跨版本目录的合同元数据与完整合同等价、请求内复用、修复后重读、越界／链接／坏合同拒绝；破坏冻结源码后页面事实仍在，默认状态和真实启动拒绝。
- `test_projects_feed.test_sse_slow_reads_keep_the_event_loop_responsive`：同步事件和状态分别阻塞时，真实流生成器仍允许事件循环解除门闩，事件内容和游标保持。
- `runtime_bridge::tests`：本地 TCP 两次请求复用同一连接且无默认凭据；仅有限状态 GET 设置期限，SSE、长写及相似路径排除；既有路径白名单回归。
