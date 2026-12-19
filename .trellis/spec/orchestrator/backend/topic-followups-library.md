---
applies_to: [resources/topics.md, services/orchestrator/topic_library.py, images/worker/task_followups.py]
triggers: [题库补充, 有限业务补充, task_followups, 600题]
---

# 自包含题库与有限业务补充契约

## Scenario: 自包含题库与冻结的有限业务补充

### 1. Scope / Trigger

600 题均为英文初始需求及两条题目专属递进业务补充；编号 1～600、21 个分类块保持。`Writing and Document Workbenches` 与 `Rule-Based Workflow Workbenches` 替换原 AI 分类，映射 engineering。初始需求必须能在空目录开始，明确自建并标注合成记录、文件和图片/音频占位材料，无上传、外部账号、API Key、硬件或服务前提；高度依赖外部材料的题目改为本地工具或模拟器。关键词扫描只作门禁，不能代替逐题语义审查。

### 2. Signatures

- 共享模块 `services/orchestrator/topic_library.py` 提供 `Topic(no,title,description,category,followups=())`、`parse_topics`、`validate_topics`、`validate_followups`、`decode_followups`、`encode_followups`、`sample_followups`；seed 与同步脚本同源解析。
- SQLite 幂等增加 `topics.followups_json`、`tasks.followup_candidates_json`、`task_batch_items.followup_candidates_json`、`runs.followup_plan_json`，均为 `TEXT NOT NULL DEFAULT '[]'`。
- `POST /api/topics`、`PUT /api/topics/{id}` 的 `TopicIn.followups: Optional[list[StrictStr]]=None`；`GET /api/topics` 返回 `followups: list[str]`。
- `GET /api/runs/{rid}` 增加初始 `prompt` 与 `followups={planned,completed,phase,messages[,stage]}`。
- driver 调用 `python3 /usr/local/bin/v3-task-followups init|observe|advance --state <固定绝对路径> --project <主会话目录> [--resume] [--idle 10] [--no-next]`。
- `images/worker/task_followups.py` 提供 `read_dialogue(path: Path, offset: int = 0, include_queue: bool = False) -> list[dict]` 与 `latest_dialogue(project: Path, idle_seconds: float, baseline_path: Path) -> dict | None`；完成分类与阶段机共用。两种 worker 镜像均复制为 `/usr/local/bin/task_followups.py`，原命令 `/usr/local/bin/v3-task-followups` 为同文件链接；嵌入式分类器显式从该目录导入。

### 3. Contracts

Markdown 子行精确为 `  - Follow-up 1: <text>`、`  - Follow-up 2: <text>`，只进入独立字段，不能拼入初始 description。历史无子行解析为零补充，正式全量校验要求两条。消息最多两条、每条非空且最多 8000 字符，无 CJK、终端控制符或同题重复；编码后必须可往返解码，原文字面内容保持。

自然模式普通任务、批次及养号在创建初始 prompt 时冻结候选正文。新 run 按0次10%、1次45%、2次45%选择候选前缀：`sample_followups` 仅抽一次均匀整数0～99，0～9/10～54/55～99分别对应0/1/2次；只有一条候选时将2次合并为1次，形成10%/90%，无候选不抽样并返回[]。在同一 run 创建事务中保存正文，独立重复运行各选一次。canonical、非空自定义输入、抓包及历史空计划保持单轮。批次后改题不影响既有候选；QuotaGuard 与 Scheduler 以原 run 的计划为准，不重新抽签，历史等概率抽取的次数也不修改。worker 环境 `TASK_FOLLOWUPS_JSON` 默认 `[]`，`TASK_INITIAL_PROMPT` 保留原初始输入，不被 resume 控制提示覆盖。

时间快照为 NULL 的旧运行保留以下 schema 1 规则；新的定时模式见下节，不能向历史运行回填时间。

helper 的状态 schema 1 保存 run_id、规范 JSON 计划摘要、初始摘要、completed_stages、phase、session、各主 JSONL 字节 cursor、input_entry 与 reply_entry。phase 为 awaiting/pending/complete；总阶段数为 1+补充数。只识别主目录 JSONL 的对应业务输入（普通 user 或下述合格原生附件）及其后稳定、非空、非 tool_use、非 synthetic/API 错误的最新 assistant；忽略 isMeta/isSidechain 与子目录。投递前落 pending 和新游标，tmux 成功不等于消费确认；observe 看到原主会话输入后才 acknowledged。pending 未确认重启必须失败，不能重发。最后阶段完成才可结束成功；完成状态也需重核最后输入/回复的原生证据。

user 正文只接受完整文本匹配，或去除外围空白后完整符合单层 `<pasted_content id="同一ID">\n正文\n</pasted_content id="同一ID">` 的消息；ID 为 1～128 位字母、数字、下划线或连字符，标签换行允许 CRLF。正文沿用两端 strip 后的精确比较，额外文字、错 ID、截断或并列包装不匹配。user 文本块列表仍须全部为有效 text；assistant 可混合 thinking/text，只提取有效 text，工具及 synthetic 判断独立，不能因含正文而放行。

忙碌时的补充可能以 `type="attachment", attachment.type="queued_command"` 进入原回合，不产生独立 user 行。公共解析器仅在 `sessionId` 等于当前主文件去后缀、非元/旁支、存在非空字符串 uuid/parentUuid、`attachment.prompt` 为字符串、`commandMode="prompt"`、`origin.kind="human"` 且 `humanTurn is True` 时，将该附件归一化为 user 输入；仍受正文精确匹配、工具/错误过滤及父链约束。不从 rendered、工具正文或回复复述提取输入，队列 remove 不能确认消费。`input_entry` 指向原附件字节 key，保留原 uuid/parentUuid 和时刻，不伪造 user 行；通用完成检测同样使用该解析结果，附件后没有正常回复时不能成功。状态 schema 1/2 和原时间计划无需迁移。

JSONL 落盘顺序不代表对话顺序。`read_dialogue` 仅扫描保存字节游标之后的完整行，保留原字节 key/end；通过 uuid/parentUuid 及附件/元节点父链恢复依赖顺序。父链优先于时钟；全部对话均有有效带时区时间时，以时间排列无依赖节点，否则旧格式按文件顺序排列。重复对话 UUID、父链冲突或循环明确拒绝，不回退游标、不跨主会话读取旧工作。有 UUID 的阶段回复须能追溯至匹配输入；无 UUID 的旧格式保持兼容。逐次限长读取并跳过跨块长行，每次文件扫描限 64 MiB，超限须对账。

`latest_dialogue` 使用最新主文件、稳定窗口及 `COMPLETION_BASELINE` 对应的本次执行字节基线，返回逻辑最新消息。默认投递通过 `tmux send-keys -l --` 逐行输入，Ctrl+J 插入换行，末尾一次 Enter；含 Tab/CR 的正文保留括号粘贴，避免补全或提前提交。快速按键也可能被 CLI 包装，识别不能依赖传输方式；不加入随机人工节奏。

各轮复用原账号/cwd/session 和执行 deadline。停止、认证失败、额度暂停、总超时沿用既有优先级；收尾窗口或 CLI 已退出时禁止开始下一条，未完成补充不能标成功。额度恢复仍沿用既有每次尝试时限策略。v3 阶段文件是 `runtime/runs/<rid>/followups.json`，旧 worker 为工作区 `.bench-followups.json`；原子 0600 写入，拒绝错 run/计划/非法阶段、链接、特殊文件、超过 64KiB 的状态及会话截断。阶段扫描有界，不以工具大输出占满内存。

driver 已确认收尾回复或 CLI 退出后，`advance --no-next` 缺少匹配输入、正常回复或同阶段父链时返回 incomplete，保留未完成阶段，不继续等硬超时。`init/observe` 仍只观察；pending 恢复无消费证据仍明确失败，不能据此重发。

详情阶段缺失/损坏显示 unknown/invalid，不能冒充完成。页面只从冻结计划展示正文，使用 escapeHTML；topic 编辑缺省 followups 保留旧值，显式 [] 清空。状态摘要不扫描全部原生日志；成功判定由 worker 的证据核验负责。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 正式题库少子行、错序、重复或孤立子行 | 校验/解析非零退出，不能静默漏补充 |
| Topic API 非字符串列表元素 / 文本越界等 | Pydantic 422 / 业务校验 400 |
| 老数据库或历史任务 | 迁移默认 []；不回填旧 prompt/候选/计划 |
| 快照 JSON 损坏、null 或非法消息 | 明确拒绝；不吞掉为零补充 |
| pending 重启而无对应主输入 | 明确失败并保留现场，不重发 |
| 元消息、子代理、旧回复、工具或 synthetic 回复 | 不完成当前业务阶段 |
| 同 ID 的整体输入包装 / 额外文字或错误包装 | 前者精确确认，后者等待；advance --no-next 时明确 incomplete |
| thinking/text 混合回复 / 回复先于输入落盘 | 提取正文并按父链及时间恢复顺序，不漏判或重复推进 |
| 合格 queued_command / 仅队列移除或渲染引用 | 前者确认消费、关联正常最终回复才完成；后者不能确认消费 |
| 附件来源/会话/正文错误、元/旁支或缺 uuid/parentUuid | 不作为业务输入，不允许借无关回复完成 |
| 异根回复 / 父链循环、冲突或重复对话 UUID | 异根不完成；坏链明确拒绝，不能猜测顺序 |
| 错 run/计划、非法状态、会话截断或链接文件 | helper 非零退出；详情标无效 |
| 已进入收尾、CLI 已退出且尚有补充 | 不投新业务消息，不返回完整 success |
| 认证失败 / 额度耗尽 | 原 42 / 43 优先，原计划保持 |

### 5. Scenarios and Examples

- Normal：#257 首轮生成合成线索并评分排名；仅被选中时追加双日期窗口比较，再追加离线 HTML 对比报告。
- Base：选择零条的新 run 与历史 [] 都保持单轮；两条候选完整保存，但初始 prompt 不含后续正文。
- Incorrect：tmux paste 后重启，没找到该 user 输入就再发一次。Correct：保留 pending 并失败，人工核对原会话，避免重复业务需求。
- Incorrect：仅更新 topics.md 或在恢复时查询新题库。Correct：同步工具按 no 更新 topics 及 followups_json，历史 task/run 永远用自己的快照；同步代码须一起携带共享 topic_library.py。
- Incorrect：物理最后一条是 user 就一直等，或 thinking/text 混合就拒绝整个回复。Correct：两个消费者共用解析，按父链确认 user→assistant 的逻辑顺序，再校验正文、工具、错误和稳定窗口。
- Incorrect：enqueue 后只有 remove 和 queued_command，就始终认为没有消费。Correct：识别严格合格附件，输入键保留原字节；正常最终回复须能沿父链追溯至附件。`session.jsonl` 的合格形状示例：

```json
{"type":"attachment","uuid":"q1","parentUuid":"u0","sessionId":"session","attachment":{"type":"queued_command","prompt":"Add comparisons.","commandMode":"prompt","origin":{"kind":"human"},"humanTurn":true}}
```

### 6. Tests Required

- 600/21/1200、完整编号、所有英文及排除主题、自启动合成样例要求、补充不出现在初始正文；逐题语义审查包含改题依据。
- 枚举100个离散随机值，断言两条候选次数恰为10/45/45、一条候选为10/90、无候选不调用随机数；同事务冻结、改题后普通/批次不漂移、养号候选、canonical/custom/旧记录零补充；quota payload 与实际下发原计划保持且不调用次数或时间抽签。
- 阶段输入确认、旧回复/元/子消息排除、pending 不确定与确认后恢复、坏摘要/索引/链接/截断、收尾禁止新补充。
- 两个消费者对同一混合正文和原生乱序记录同时断言；覆盖 0/1/2 阶段、附件父链、倒序时钟、旧执行字节基线、无 UUID/时间、异根、坏链及完成后恢复复核；输入包装接受/拒绝矩阵、no-next 缺证据不空等。
- 原生附件覆盖消费先于最终回复、1/2条及与普通user混合、共享回复、原queued恢复、旧阶段兼容、乱序/倒序时钟和原字节键；错误来源/会话/正文、渲染/工具引用、重复/丢失及旧字节基线不得误认。用helper实际生成状态，经真实SQLite运行详情验证消费/完成计数。
- 实际按键多行保留空行、尾换行和字面字符，仅提交一次，Tab/CR 兼容输入不改变正文；原生 CLI 使用独立 HOME 与本地合成 SSE 核对真实格式，不能加载生产账号。
- `deploy/flower2api/run_local_verification.py --manifest <清单> [--followups-only]` 用正式 driver/tmux 与 CLI 替身断言 1/2/3 条输入、原 cwd/session、认证错误 42 且无补充、两种收尾及时以 124 退出且保留未完成。替身允许整体包装、thinking/text 混合及回复先落盘，区分 Ctrl+J 换行与 Enter 提交，并记录 keys/paste；错误样例包含结构化 error 字段。正式镜像还须核对模块/命令链接及 control driver 与被测源码一致。
- `deploy/flower2api/verify_stack.py --manifest <清单> --browser --topic-followups` 核对页面保存→API→SQLite、运行冻结正文、阶段摘要、XSS、1280/390px 明暗主题。替身和离线格式核对不能声称真实模型推理通过。

