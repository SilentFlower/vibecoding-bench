---
applies_to: [images/worker/task_followups.py, images/worker/entrypoint.sh, services/orchestrator/main.py]
triggers: [随机时间投递, 阶段证据, 定时补充]
---

# 题库补充随机时间投递与阶段证据契约

## Scenario: 随机时间投递与阶段证据

### 1. Scope / Trigger

自然模式普通、批量和养号创建新 run 时冻结随机投递时间；修改 worker 调度、额度恢复、JSONL 证据或详情 API/UI 时须同步核对本节。旧 run 的 NULL 时间快照继续使用旧阶段规则，不回填。

### 2. Signatures

```text
runs.followup_timing_json TEXT NULL
sample_followup_timing(messages: list[str], timeout_sec: int, wrapup_sec: int) -> str
decode_followup_timing(raw: str | None, count: int) -> dict | None
process(action, state_path, project, run_id, initial, followups,
        resume=False, idle_seconds=10, allow_next=True, timing=None) -> dict
v3-task-followups init|start|tick|observe|advance --state <绝对路径> --project <主目录>
                 [--resume] [--idle <秒>] [--no-next]
```

- 时间 JSON：`{schema:1|2,offsets_sec:[整数秒],timeout_sec:整数,wrapup_sec:整数}`；新生成使用2，旧1原样保留，不增加字段或转换版本。
- 环境 `TASK_FOLLOWUP_TIMING_JSON` 为空走旧模式；非空必须为有效对象，与正文数、`TIMEOUT_SEC`、`TIMEOUT_WRAPUP_SEC` 一致。
- 新状态 schema 2 保存原 run/正文摘要、`timing_digest`、`started_at`、`session/cursor`、`completed_stages/phase` 与 `items=[{status,cursor,queue_entry,input_entry,reply_entry}]`。
- 详情 `followups` 保留 planned/completed/phase/messages；定时模式增加 `mode="timed"`、`offsets_sec`、`started_at`、`delivered/consumed`、`items: list[str]`。公开 items 仅含状态，不返回证据键。

### 3. Contracts

- 次数按前节10%/45%/45%选择候选前缀。三个创建入口在原 run 事务中保存正文与时间：新时间schema 2在 `[ceil(timeout*0.05),floor(timeout*0.3)]` 内无放回抽整数秒并排序，正文顺序不变；30分钟为启动后1分30秒～9分钟。时间schema 1继续校验原 `[ceil(timeout*0.1),floor(timeout*0.6)]`，即30分钟为3～18分钟。重复运行各抽一次，Scheduler、Runner、QuotaGuard只读原快照；不能将旧schema 1拓宽为新区间，也不能因默认策略前移而让旧快照失效。
- 有补充时冻结 `wrapup_sec=min(max(0,原设置),max(0,timeout-窗口上界-5))`，新schema 2上界为floor(timeout*0.3)，为轮询、提交和时钟取整留余量；零补充保持原收尾设置。旧schema 1使用其已冻结预算，不重新计算。
- 管理端解码和独立worker必须按相同时间版本校验，schema须为整数1/2，bool、未知值和非法类型均拒绝。阶段文件schema继续为2，与时间策略版本分开；timing_digest计算原时间对象的规范JSON，不能补默认字段、转换版本或重置时钟。
- init 捕获旧字节基线，初始需求实际投递后 start 一次固定 Unix 时钟。每轮先处理原停止/认证/额度/收尾/超时门禁，再 tick；初始主输入已确认且到点才保存 pending 并发送，不等待最终回复。首轮提前结束但仍有未来计划时继续等待。
- item 为 scheduled → pending → queued/consumed → completed。`type=queue-operation,operation=enqueue,sessionId=<主文件去后缀>` 的精确正文仅确认入队，须 include_queue=True 才读取；通用完成分类始终排除队列事件。普通主 user 或符合前节严格约束的 queued_command 附件确认消费，关联的正常最终 assistant 才确认完成；两条输入可共享同一最终回复，不要求逐条回复。
- 严格正文/整体包装、字节边界、父链、非工具/非 synthetic 和稳定窗口沿用前节。仅跟踪最多三条业务输入的祖先标记，避免平方内存增长。成功须通用分类及全部计划证据共同通过，计数和 phase 不能单独作为成功凭证。
- 恢复不重抽时间或时钟；暂停中到期的未发消息在新尝试门禁允许时依次投递，时限沿用既有尝试策略。原 CLI 内存队列无法跨进程保证保留，恢复时 pending/queued 无有效业务输入必须失败、不重发；原日志已有合格附件时先确认消费，不因缺少独立 user 而拒绝，也不重新投递。
- 已绑定主会话却找不到原初始输入时，init/observe/tick 立即拒绝并保留阶段文件原字节，不能将已消费/完成状态回退为等待。首次尚未绑定、输入未落盘时允许等待。
- 详情不扫描原生日志。已投递/消费/完成阶段的必需证据字段须为非空、非空白字符串；非 scheduled 条目须有有限正数时钟。运行后缺阶段文件为 unknown，损坏为 invalid；两者的 delivered/consumed/completed 均为 null，items 为 unknown。queued 尚未生成阶段文件可保持 not_started、投递/消费零及 scheduled。
- 前端显式展示 unknown/invalid 提示及待确认计数，不能显示成等待到点或确定完成；保留来自 DB 的目标时间及正文，继续 escapeHTML。不发送中断、不模拟人工输入节奏、不承诺降低账号限制风险。
- 同批交付管理和账号镜像，数据库无新增列或回填；旧镜像不支持时间schema 2，回退前须收口/隔离新版本运行和等待记录并保留证据，不能改写成schema 1或交旧worker盲目恢复。

### 4. Validation & Error Matrix

| 条件 | 预期行为 |
| --- | --- |
| 历史时间字段 NULL | 保留 schema 1，不回填、不重抽 |
| 旧时间schema 1的860秒 / 新时间schema 2的90/540秒（1800秒预算） | 各按原版本接受；不改时间对象、摘要或时钟 |
| 时间schema 1的90秒 / schema 2的860秒、未知或非整数schema | 管理端和worker均拒绝，不借版本转换放行 |
| null/数组、时间数量/顺序/范围或执行预算不符 | 明确拒绝，不降级旧模式 |
| 到点仍忙 / 首轮提前结束 | 原队列投递 / 等待未来时刻，不中断、不提前成功 |
| 两条排队输入共同消费并得到一条正常最终回复 | 两条均可完成 |
| 原生附件已消费 / 只有 enqueue 或 remove | 前者关联最终回复后完成；后者仍不确认消费 |
| 重启只有 enqueue/remove、无普通 user 或合格原生附件 | 失败并保留现场，不重发 |
| 已绑定会话删除/截断/替换，原输入不可见 | 立即报错，原阶段字节不变 |
| 首次输入尚未落盘 | 正常等待 |
| queued 缺阶段文件 / 运行后缺文件 | not_started、零投递/消费 / unknown、全部计数 null |
| 空或空白证据、已执行阶段缺时钟 | invalid，不能冒充完成 |
| 停止、认证、额度、收尾、退出及硬超时 | 原门禁优先，禁止继续新增业务需求 |

### 5. Scenarios and Examples

- 正常：1800秒的新时间schema 2冻结 `[300,480]`，第5/8分钟投递，原cwd/session保持；两条可以共享正常最终回复。
- 边界：零条保持单轮；短预算给最后计划点保留轮询余量；旧 NULL 运行仍按原回复边界执行。
- 兼容：原运行490232362377的时间schema 1 / `[860]`仍在原第14分20秒投递，恢复不前移、不重抽。错误：直接把所有解码范围改为5%～30%。正确：新生成schema 2，两个消费者继续分版本校验旧1及新2。
- 错误：enqueue 就算已完成，或缺文件显示默认零值和等待到点。正确：分开传输、消费、完成证据，缺失显示未知。
- 错误：恢复时原输入已消失仍覆盖 phase=awaiting。正确：拒绝并保留原状态，不盲目重发。

### 6. Tests Required

- SQLite核对三个创建入口、0/1/2、历史NULL、新schema 2窗口及短预算余量；管理端和worker对新旧边界、未知版本、非法类型、重复/乱序/收尾冲突均作一致断言，拒绝时不创建阶段状态。复现旧860秒快照，断言恢复不改阶段字节/摘要/时钟且仍在原时刻投递；双版本quota恢复payload与原时间JSON一致，不调用抽签。
- helper 覆盖忙碌入队、提前空闲、共同回复、乱序/异根、初始落盘延迟、pending/queued 重启；对已消费/完成注入日志删除/截断/替换，断言 init/observe/tick 报错且原阶段字节保持。
- API 覆盖 queued/running/quota_wait/success 缺文件，空输入/回复/入队证据和缺时钟；正常分离计数、未知/无效空计数。真实浏览器覆盖文案、明暗/窄屏和 XSS。
- 正式driver/tmux保留旧时间版本单条/两条/认证先停，并覆盖新时间版本0/1/2条及认证先停；可用 `--timed-followups-only` 定向执行，验证较早目标、忙时入队和共同回复。浏览器使用新90/540秒计划核对实际目标及分离进度。原生CLI在独立HOME、断网和localhost合成SSE下只证明输入/队列，不冒称真实模型推理。
- driver替身同时保留普通user与原生附件消费模式，时间1/2各覆盖原生单条/双条：必须观察最终回复前的consumed，确认input_entry实际指向queued_command字节、双条共享回复且退出0。不能仅用普通user夹具证明忙碌原生队列消费；扩展矩阵时同步核对外层等待预算，不能缩短产品deadline掩盖等待不足。
- 通过后端 unittest、Python 编译、shell/JS 语法；正式镜像的 helper/链接/driver 与源码一致。生产迁移和历史保留在发布后验收，不主动发起真实账号模型探测。
