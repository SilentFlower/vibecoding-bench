---
applies_to: [services/orchestrator/project*.py]
triggers: [schema 2, policy 3, 串行资源交接, 评审]
---

# 内容 Schema 2 多场景执行与串行评审契约

## Scenario: 内容 schema 2 的真实项目多场景任务与 policy 3

### 1. Scope / Trigger

- 修改 `project_scenario_content.py`、`project_scenarios.py`、`project_evaluation.py`、`project_scenario_usage.py`、`project_review_runtime.py`、`project_native_regression.py`、原生验证器、场景 API／页面或正式内容时适用。账号角色、租约、唯一凭据所有者仍遵守 account-runtime-v3；旧线性模式按前节版本读取。
- 当前源码内容为 `real-project-scenarios-v37-en`：保留原10项目／45场景／107任务，三个阶段分别新增30仓／126场景／244任务、30仓／134场景／192任务、30仓／121场景／183任务，合计100项目／426场景／726任务，其中689个非修改任务、37个修改任务。第三阶段新增180个非修改任务、3个修改任务；数值来自实际manifest，不是未来阶段的固定配额。本地内容通过不代表已部署。任务类型固定 `understand/consult/diagnose/plan/modify`，不要求每项目20步。内容就绪、本地模拟机制、真实模型完成及生产部署分别计数。

### 2. Signatures

```python
ProjectIterationManager.create_batch(account_id, name, project_keys=None, policy=None, scenario_entries=None)
initialize_scenario_schema(connection) -> None
normalized_scenario_policy(values, project_count, account_limit) -> dict
ProjectVerifier.verify_native(candidate, project_root, specification, environment_root, profile,
                              *, answer='', regression=False) -> dict
ProjectScenarios.finish_captured_quota(run_id) -> bool
observed_model(directory, response, session_id) -> str
serial_review_limits(memory: str, swap: str = '0') -> tuple[int, int]
ProjectReviewRuntime.pending(account_id: int | None) -> bool
ProjectReviewRuntime.serial_state(row: dict) -> dict | None
ProjectReviewRuntime.serial_layout(row: dict, cli) -> dict
ProjectReviewRuntime.prepare_serial(job: dict, cli, layout: dict) -> None
ProjectReviewRuntime.restore_serial(job: dict) -> None
ProjectReviewRuntime.clear_serial(job: dict) -> None
_suite_paths(suite: dict) -> tuple[Path, Path]
_bind_source(project: Path, import_root: Path, cleanup: ExitStack, *, console: bool = False,
             distribution: tuple[str, str] | None = None,
             executables: list[tuple[str, str, str]] | None = None,
             entry_points: dict[str, dict[str, str]] | None = None,
             license_expression: str | None = None,
             project_urls: dict[str, str] | None = None,
             console_scripts: dict[str, str] | None = None,
             metadata_fields: dict[str, str] | None = None) -> dict
_subtest_results(reports: list[dict], node_ids: list[str]) -> list[dict]
_subtest_contract(subtests: list[dict], format: str | None = None) -> list[dict] | dict
_subtest_evidence(directory: Path, subtests: list[dict]) -> dict
_process_pool_workers(workers: int) -> Iterator[None]
_fixture_aliases(baseline: Path, project: Path, suite: dict) -> list[dict]
_build_native_extension(project: Path, suite: dict, environment: dict, evidence: Path, timeout: int) -> dict
_system_libraries(specification: tuple[str, str]) -> list[dict]
source_snapshot_ignore(directory: str, names: list[str]) -> set[str]  # deploy/flower2api/manage.py
_public_source_directory_digest(root: Path) -> str  # deploy/flower2api/manage.py
restore_upstream_checkout_bytes(root: Path) -> list[str]  # deploy/flower2api/manage.py
```

受控回归 CLI 为 `project_native_regression.py --project <SUITES中的key> --baseline-root <原版> (--freeze-baseline-contract <新合同> | --contract <冻结合同> --candidate-root <候选>) --evidence-dir <空目录> [--timeout-sec 600]`，超时范围为1～1800秒。校准与候选回归互斥，不能覆盖既有合同或非空证据目录。

| API | schema 2 内容的公开契约 |
| --- | --- |
| `GET /api/project-catalog` | `content_schema,version,digest,scheduling_defaults,projects`；项目有 `scenario_count/task_count`。 |
| `GET /api/project-catalog/{key}` | 一个项目的白名单摘要，附场景及任务 `id/kind/goal/requires`，隐藏 prompt／分支／rubric；不返回目录顶层 version/digest。 |
| `POST /api/project-iteration-batches` | 原账号／名称／project_keys及严格整数策略；`scenario_entries` 为 `{project_key:{scenario_id:entry_id}}`，省略选固定默认入口。DTO `exclude_unset=True` 后依内容版本归一默认。 |
| `GET /api/project-instances/{iid}` | `content_schema=2`，场景、选中任务、结果／phase、candidate/review预算、实际Run与评测状态、逻辑plans；不复用 next_step_index 表示任务进度。 |
| `GET /api/project-instances/{iid}/scenario-tasks/{tid}/attempts` | 实际业务尝试及 candidate／review 执行；tid 是数据库任务ID，与稳定 task_key 分开。 |
| `GET .../scenario-tasks/{tid}/artifacts`、`GET .../file` | 可选 `evaluation_id` 定位固定回答；file另需清单内 `path`，有界读取；强制归属 iid/tid。 |
| `GET /api/project-instances/{iid}/usage` | `tasks` 按 candidate/review 角色累计、`by_kind` 分类；输入／输出／缓存读写分别统计，已知小计带覆盖标记，全未知为null。 |

沿用原项目资源前缀、Cookie、SSE与桥白名单，不增加鉴权豁免。新持久表均由 `init_db()->initialize_scenario_schema()` 幂等创建，不改写旧行／ID：

| 新表 | 关键身份／持久边界 |
| --- | --- |
| `project_scenario_instances` | instance＋scenario_key唯一；entry_key、独立workspace/session、seed与当前accepted checkpoint。 |
| `project_scenario_tasks` | 场景＋task_key唯一；selected、kind、phase、turn_no、attempt_count、infra_recoveries、input／accepted checkpoint。 |
| `project_task_attempts` | task＋attempt_no唯一；实际消费才创建，最多3，结束原因独立记录。 |
| `project_task_executions` | run_id唯一；task/attempt/plan、candidate/review、generation、session、delivery及review逻辑尝试。 |
| `project_execution_sources` | execution＋quota_attempt＋source唯一；逐代原生起止、start_permitted、work文件及真实released_at／execution_error。 |
| `project_task_deliveries` | task＋phase_key唯一；固定prompt摘要、真实input_key和consumed_source_id，不盲重发。 |
| `project_evaluation_jobs` | source＋response_key＋version唯一；回答／输入／rubric／candidate摘要、evidence_json、机械／语义结果、评审恢复及回答预算。 |
| `project_work_segments` | source＋segment_seq唯一；boot／monotonic、reserved／confirmed、高水位与settled／uncertain。 |
| `project_scenario_plans` | 场景至多一个未结束逻辑计划；明确task_ids／passed_ids，不按数组前缀猜范围。 |

### 3. Contracts

**内容与离线环境**：内容 schema 2 项目必须固定上游HTTPS GitHub URL、40位commit、seed内许可、seed_digest、environment及可变scenarios/tasks。entry列必要task_ids；branch只选固定披露材料／setup／同场景activate_tasks。requires精确声明answer或code依赖，首版仅同场景无环，code仅引用modify。公开materials与控制verification隔离；setup来源固定，目标仅app/。每项目源码对象上限128MiB／10000文件；环境wheel独立存放，逐制品hash、精确requirements及Python版本冻结，business/regression资源分开，不能把venv放进源码快照。

**材料与评审证据**：首问尚未消费的隐藏复现或业务决策，不能提前写成通用 rubric 的具体事实，也不能无条件放入 `source_evidence`。披露判断依据实际消费对话和公开源码。`allow_candidate_evidence=true` 不仅允许引用候选文件，还会让 satisfied／violated 判定必须给出证据；只读任务没有候选修改文件，不能以空静态 evidence 加该 flag 构造无法满足的规则。确有文件交付的修改任务仍须按冻结清单引用 `candidate:<path>`。

**模型输入与页面语言**：正式内容的 `task.prompt`、`branches[].when`、rubric 的自然语言规则、业务材料中的指令与说明，以及候选的材料包装、quota／timeout／infra 接续、补充与修正、`review_prompt` 均使用英文。`title/category/description`、场景及任务 `goal` 是中文页面字段，`scenario_summary(..., include_tasks=True)` 的浏览项目与路线投影保持中文。固定业务字面、原始代码、报错、帮助与证据原文不翻译；例如英文首问要求 status 为 `已校对`，不能把该验收值替换成英文，也不能仅凭出现汉字拒绝原始资料。语言修正发布新内容版本与评审版本，由内容树重算摘要；不原地改写已冻结的问题、回答或历史发布。schema 2 的通用结构校验不自动推断语言，正式内容需另行逐项核对指令与业务数据边界。

**发布与状态**：新批次paused且只写元数据，首次实际启动才物化场景独立工作区／候选session。同项目至多一个候选写入；逻辑计划默认2任务、通过5任务或局部收口轮换，活动池默认3，共享并发最多2并受账号真实容量约束。任务通过、代码接受、场景收口与批次运行完成分开；只读任务不会创建代码检查点，completed可包含明确失败／耗尽／受阻。

**新任务输入与代码依赖接受来源**：未声明 code 依赖的新任务从场景已接受状态开始；尚无接受代码时使用初始基线及启动前冻结的入口材料。旧任务未接受改动封存到交接备份，不进入新任务输入；同任务 ready 标记接续保留当前半成品。code依赖必须对应前置task的passed与accepted_checkpoint_digest，并定位该摘要的passed评测作业。`project-artifacts/task-inputs/<task_id>/code-dependency.json` 保存dependencies作业ID→摘要、base_checkpoint_digest、base_checkpoint_job_id及ready／replacing状态。多依赖须沿评测evidence中的 `parent_code_job_id` 属于同一已接受父链；不能用摘要相同折叠回退后的不同分支，更不能猜测合并。工作区非所需版本时先保存原现场，再从已核对对象物化；交接中断受阻。候选evidence冻结 `parent_code_digest,parent_code_job_id,input_checkpoint_digest`；授权范围验收使用该作业冻结输入，不能使用后来变化的任务checkpoint代替。

**严格释放与接受**：真实父链／输入消费／source/generation核对后定向冻结、封存回答和候选，并先持久waiting_release与complete决定。driver正常退出，精确来源严格释放后才排机械验收；需要评审时经原Scheduler／normal额度及 `claim(shared_cli=False, exclusive=False)` 创建project_review，同账号其他CLI互斥且不排空API，候选不持名额等待评审。评审结果封存后也须严格释放，CAS核对父generation／状态、最新作业及未收口执行后才接受或披露／有限修正。重复候选／评审通知重放已落决定，不重复freeze；迟到旧代结果不推进。完整输出遇quota／重启只续验收，不再重问；旧Run终态保留。

**同实际模型评审**：场景冻结原账号身份、CLI版本、effort和配置execution_model（空串也是合法配置快照）。候选封存时从已核对主assistant精确原生位置读取 `message.model`，存evidence `resolved_model`；私有评审用该值作 `CLAUDE_MODEL_OVERRIDE`，评审结果再核实际原生模型完全一致。禁止因CLI默认／全局设置变化静默换模型，也不调用模型清单探测。评审使用独立session／PID／mount／HOME／input／日志，原账号netns、AT-only副本和唯一刷新所有者；候选无法从其共享目录读取隐藏材料。

**串行资源交接**：新环境不预留常驻评审份额；`serial_review_limits` 返回普通三角色预算中CLI剩余RAM，MemorySwap与Memory相等，额外swap只归固定CLI。旧schema1预留布局核对原固定CLI的实际限额，仍可借用原账号总预算扣除network/sender后的RAM，固定CLI配置不改写。评审CPU沿原固定CLI的有限NanoCpus，公共角色合计不得超 `V3_ACCOUNT_CPUS`（默认2）；私有容器仍为UID1000、根只读、PID128、tmpfs64MiB。

评审在环境锁内认领非共享CLI并确认无未知进程，先持久意图再停止固定CLI，reload确认为exited/dead/created后才能创建私有容器。清理始终先停止并核验私有容器，再恢复同一固定CLI并核验画像／公共角色，最后退租、删除交接记录及执行记录。网络和sender全程保持，API可继续使用原发送连接。普通CLI从串行状态检查、画像探针到认领连续持同一环境锁，版本安装在锁外；共同认领边界对全部同账号活动批次的当前generation、evaluating且review_ready/review_queued工作优先，paused和旧代不阻新作业。

`runtime/execution.json` 保存非共享评审及 `resource_mode='serial-v1'`；历史无mode评审仍按旧清理路径读取。root私有0600的 `runtime/project-review-serial.json` 用atomic_json/fsync发布：

| 字段 | 归属与边界 |
| --- | --- |
| schema、environment_id、environment_generation、container_id | schema=1，绑定原固定CLI及当前环境代次 |
| source、run_id、review_intent | 绑定本次执行；intent为64位十六进制摘要 |
| phase、cli_was_running | prepared/cli_stopping/cli_stopped/review_running/review_stopping/cli_restoring；本次负责恢复为true |
| cli_limits | 原Memory、MemorySwap、NanoCpus、PidsLimit有限正整数快照，恢复前核对实际配置 |
| review_limits | 本次Memory及MemorySwap有限串行预算 |
| review_container_id | 创建ACK可用时写入；ACK丢失按原intent标签找回 |

有效交接期间 `ensure` 只提供原API环境，不唤醒固定CLI；CLI准备返回RuntimeBusy等待。恢复失败、未知running孤儿、代次／限额冲突或缺少执行登记保留记录和占用；串行执行仍登记但交接记录丢失时，只有原CLI实际运行且私有容器停净才允许退租。回退前必须停净私有评审并完成原CLI恢复；旧版缺少串行协议，不能删记录或在回退后承诺普通布局仍可评审。

评审包冻结完整已消费当前任务对话、回答、rubric、真实源码事实、程序结果及实际交付candidate_files（逐对象摘要核对），总上限512KiB，超限受阻不截断。输出最多64KiB的单JSON，身份字段为 `job_id/task_id/turn_no/response_digest/basis_digest`；decision限disclose/pass/fail/uncertain，逐criterion恰好一次，证据必须在冻结清单且candidate引用获显式许可，反馈限白名单。程序失败不能被语义覆盖；合法uncertain直接受阻，不重抽。modify仅在native及适用regression通过后接受；声明semantic的交付要求还须评审。共用解析器的展示与冗余规则字段兼容边界见[验收反馈与自动复验](./projects-review-feedback.md#scenario-验收反馈与自动复验)。

原所有者刷新待办位于 `project-review-owner-refresh/<account_id>.json`，绑定 request_id／原身份／environment_id与generation／被拒AT摘要。旧身份、旧环境或原所有者已发布不同且未过期AT的请求不阻新准入；新请求把旧记录归档为superseded并保留previous_status。当前被拒AT的error仍阻断；双参数 `refresh(account, request)` 在原owner锁内重读身份／环境／request_id，迟到写回用request_id CAS，不能刷新或覆盖新请求。私有作业未停净时保留holder及创建意图，未知running孤儿阻止第二评审。

**预算与恢复**：policy3候选 `timeout_sec=600`、`task_budget_sec=1800`；业务首轮加最多2次继续／修正，实际输入消费才扣，正常澄清与额度接续不增业务尝试。`review_timeout_sec=180` 限同一逻辑评审跨Run/source累计；同回答最多首次＋1次错误重评且回答总上限为其2倍；`review_budget_sec=720` 限任务全部回答轮次累计。单次领取三层剩余量最小值，infra恢复对业务任务／冻结回答各最多2次，不重置余额。候选及任务累计、任务review累计公开范围60～86400秒；review单次60～600；实际剩余不足公开最小值也不能向上补发。boot＋monotonic片段启动前预留，退出按真实高水位结算，尾段不明保留预留且受阻，不伪造耗时或清零。token按精确source字节区间、session/message去重，统计complete与任务passed不同。

> 原生验证与套件校准契约见 [projects-schema2-native-verify.md](./projects-schema2-native-verify.md)；错误矩阵、案例与必需测试见 [projects-schema2-verification.md](./projects-schema2-verification.md)。
