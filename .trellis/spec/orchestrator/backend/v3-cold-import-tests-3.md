---
applies_to: [services/orchestrator/**, services/gateway/src/service/tui_*.rs]
triggers: [V2冷导入测试三, 四项局部准入兼容]
---

# V2 冷导入测试（三）与四项局部准入兼容

> 承接 [v3-cold-import-tests-2.md](./v3-cold-import-tests-2.md)。

### 6. Tests Required（续二）

- 同用 `--tool-receipt-outer-cache 5m|1h|default` 核对当前结果整块及外层断点位置。三种账号动作和冷恢复均检查实际 CLI 正文与模型实收。与 `--history-cache-markers --history-cache-ttl 1h` 同用时核对平台关闭改写后，原回执仍应用根轮的 `1h`。同用 `--tool-receipt-text-blocks explicit-success --tool-receipt-nested-cache 5m --tool-receipt-outer-cache 5m` 核对同一回执两个断点。分别让原 CLI 活跃及同用 `--recover-pending-tool`，两组模型实收均按同一工具 ID 保留原位置和 `5m`。可与并行工具及实际签名组合。
- `verify_tui_cold_history.py --history-tool-images` 核对嵌套图文的四种内嵌格式、重复 PNG、多行文字及原工具 ID。包括三种账号动作、显式成功及 `implicit-success`、在线续轮及丢进程恢复。交换原历史图像顺序的工具回执返回 422，合法回执仍由交互 CLI 投递。可与已确认的直接、嵌套缓存标记组合。
- `verify_tui_cold_history.py --explicit-custom-tool-type` 和 `--receipt-explicit-custom-tool-type` 分别核对显式到省略、省略到显式。热续、双工具、丢进程恢复及断线重读均核对原工具 ID、实收声明和单次投递。实际改类型、改名、改说明、改 schema 或移除声明返回 422、零新增，错主体、错会话及已消费回执按原合同拒绝。
- 重启用例可同用 `--prior-custom-source <旧源码目录>`。先由该目录的旧账号事件源写入待恢复回执，再由当前账号代码读取并消费同一修订。
- `verify_tui_cold_history.py --tool-receipt-images` 核对本轮实际回执的四种内嵌格式、文字、重复项及原工具 ID。三种账号动作覆盖原 CLI 活跃时的恢复路径，`implicit-success` 与 `--recover-pending-tool` 对照显式成功和原进程丢失。混合图文错误与纯图片错误各返回 422、零尝试和零新增投递。同一修订随后接受合法回执，重复及异主体／异会话结果均被拒绝。可用 `--parallel-new-tools` 核对两项工具的逆序回执。
- 图文回执摘要的 `standard_continue_count_by_model_post` 按模型实收顺序统计 `user` 角色中完整相等的标准继续文本块。首轮及一次图文恢复的公开夹具断言 0／1，同时独立核对原工具结果块。
- `--current-images --history-cache-markers` 核对同轮图文与直接、嵌套历史断点。首轮和合法回执各由交互 CLI 投递一次，保留图文业务块及断点位置，附件来源没有 CLI 自动断点。改写历史标记或交换图片顺序返回 422。与 `--recover-pending-tool` 同用时核对原图文行和断点同时恢复。
- `verify_tui_cold_history.py --stock-client` 让未修改的固定 Claude Code 2.1.293 从公开 V2 入口执行 `Read`。三种账号提示词策略各用独立客户端 HOME，隔离模型实收正文与客户端逻辑正文逐字节一致。按相同调用 ID 核对工具参数、原回执、客户端读到的便签与最终答复。当前六次投递在管理记录均归属旧账号发送器，并分别关联新进程与热续轮。此结果是完整 CC 的退役前基线。最终 TLS 写出未采集。
- `verify_tui_cold_history.py --cancel-and-change-question` 在公开首轮交付工具 ID 和部分参数时断开读者，隔离模型继续保留尾段。确认原请求终态为取消后，沿同一公开会话从客户端确认的历史改问。新轮走交互 CLI，已取消问题和工具不会进入模型正文，原绑定和会话档案按原字节保留。迟交被取消的工具回执返回 400、零尝试。两轮各一次模型实收。
- `verify_tui_cold_history.py --parallel-new-tools` 从公开入口核对同一模型响应的两个不同 Schema 的工具。客户端执行返回的调用并按原 ID 逆序回传。模型实收恢复调用顺序，成功文本逐字保留，失败保留 `is_error` 和原文本及原生 token 提醒。缺少结果、用重复 ID 代替缺项、齐全后追加重复项均返回 400，模型零新增收件。随后合法组完成一次。
- `verify_tui_cold_history.py --oauth-rotation live|restart` 将固定 OAuth 和 Messages 目标映射到同一隔离 HTTPS 接收端。公开首轮收到工具后经真实管理入口强制刷新，旧 RT 使用一次，刷新回包的两项凭据与账号返回的已落库值相符。模型回环收件只报告凭据代次，首轮与原样回执分别使用旧 AT、新 AT。核对两个请求及尝试、CLI 正文及模型实收摘要、原调用 ID、回执隔离和两次模型投递。重启用例保留原档。两份调试快照检查刷新前后的 AT、RT 均已脱敏。
- `verify_tui_cold_history.py --provider-quota sse|json` 从公开入口分别发一次成功请求和一次真实模型 429 请求。核对公开响应、有效 `Retry-After`、预留与单次尝试、CLI 正文及隔离模型实收摘要。管理详情读回 5 小时、7 天及 Fable 周额度，429 省略的 Fable 周额度保留原值。隔离上游主动额度查询计数为零。
- `verify_tui_cold_history.py --auto-tool-choice [bare|explicit-false]` 核对根轮字段形状、等价回执、完整工具声明与实际模型正文省略 `tool_choice`。省略选项值时沿用 `explicit-false`。分别与 `--parallel-new-tools`、`--recover-pending-tool` 组合，核对双工具正常续轮与单组丢进程恢复各投递两次。四种非等价改写均拒绝，随后切换等价形状的回执成功。与 `--reconnect-tool-stream` 组合时，两个重读以另一形状接回同一回复并验证模型零新增投递。`--auto-tool-direct-text` 以 bare auto 带两项工具声明验证一次模型投递、零工具执行及公开文本 `end_turn`。
- `verify_tui_cold_history.py --disable-parallel-tool-use-contract` 使用相同的两项客户端工具，在三种账号动作下分别提交 `auto` 加显式 `true` 或 `false`。核对策略更新、详情和列表的现有可用性字段，按公开 ID 和预留核对入站 SHA-256、CLI 认领、模型实收、工具 schema 及实际策略落点。三种 `false` 均由交互 CLI 投递一次，实际模型正文省略 `tool_choice`。追加的 `true` 直接答复以 `end_turn` 结束，单工具往返保留原字段、调用 ID 和两项工具声明，重复回执为 400 且模型零新增。替换、用户提醒的 `true` 均为 422 且零尝试、零投递。独立 `verify_tui_tool_choice_input.py` 以受支持的 `--append-system-prompt` 核对串行指令只出现在提示词中。
- `verify_tui_cold_history.py --split-history-tools` 核对分行的两对旧工具及结果、原顺序和单次新工具执行。
- `verify_tui_cold_history.py --current-text-blocks` 核对本轮两个独立文本块的模型实收，合并边界的回执返回 422。与 `--recover-pending-tool` 组合时，另核对重启后原始文本块、记录和工具结果仍被保留。
- `verify_tui_cold_history.py --signed-tool-history` 从公开 SSE 重组签名块，核对同进程和 `--recover-pending-tool` 的合法回执、原档及模型实收。用 `--adaptive-thinking-model <模型>` 和 `--adaptive-thinking-display default|updates|summarized` 区分省略 `thinking` 与两种显式模式。`--signed-tool-response signature-only` 模拟带签名的空思考块，`--signed-tool-response missing-model` 保留签名而省略模型响应里的助手模型，验证冷恢复 422 和零尝试。源检查点只登记实收模型，恢复档只在对应的已验签助手行携带该事实。 改写签名的用例由公开响应观察器保留异常 HTTP 状态、请求 ID 和拒绝正文，再按该请求读取预留与失败阶段。预期 422 的诊断在原样回执的公开响应完成后读取。缺响应模型的原样回执另外记录其拒绝原因。
- `--signed-tool-history --signed-tool-response missing-model --empty-tool-receipt omitted|array|string` 核对活跃 CLI 的空回执拒绝。合法归属的各形状返回 422，原进程与档案保留，账本无响应模型，诊断无尝试。加 `--recover-pending-tool` 可核对原进程丢失时的同一限制。用非空字符串热续对照观察模型实收的签名块数。
- 同一夹具用 `--signed-tool-history --signed-tool-response redacted --recover-pending-tool --adaptive-thinking-model <模型> --adaptive-thinking-display summarized` 验证在途不透明思考块。`<模型>` 分别取 `claude-sonnet-4-6` 和 `claude-opus-5-5`。首轮从公开 SSE 取回完整 `redacted_thinking.data` 和客户端工具调用。结束旧 CLI 并重启发送器后，改写 `data` 返回 422，零尝试、零新增投递。原样回执成功，原工具只执行一次，模型实收与恢复档中的不透明块均保持原值，原档字节保持。


## Scenario: 四项局部准入兼容

### 1. Scope / Trigger

- 仅处理数据目录名称、原生安装标签顺序、健康回执附加字段和 V2 既有安装回执摘要。

### 2. Signatures

- `manage.preflight(values: dict) -> Path`、`native_sender.installed_versions(labels: dict) -> tuple[str, ...]`。
- `NodeDeployment._prepare_control(...)` 沿原接口读取健康回执；V2 `_open_program(version=None)` 沿发行已有 `_program_install(version)` 选择打开程序。

### 3. Contracts

- `V3_DATA_ROOT` 使用独立绝对路径；危险根、部署标记、挂载隔离保持原校验。
- `vibebench.native-runtime-versions` 按逗号分隔集合解释，包含 `2.1.293` 时返回该受支持版本；缺标签保持历史默认。
- 健康回执仅比较 `protocol/node_key/deployment/release/state` 的必要值，允许无关附加字段。
- V2 从原 `.v3-cli-install.json` 的 schema1/protocol2、所选版本及 `program_sha256` 取得摘要，附加元数据兼容。回执由 root 拥有且禁止组/其他用户写入，准备后 sender 可读；旧私有回执沿发行已有 CLI 准备入口一次迁移目录权限，最后公开回执。原缓存键纳入摘要。历史缺少可读回执时按原交付字节兼容。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 普通目录名、标签顺序变化、健康附加字段、已登记的不同程序摘要 | 按原入口放行 |
| 危险根、挂载重叠或部署归属错误 | 原预检拒绝 |
| 标签缺受支持版本或健康必要值错误 | 明确拒绝 |
| CLI 实际字节与回执不符、坏登记或错误权限 | 启动核验拒绝 |

### 5. Scenarios and Examples

- 正常：独立 `flower2api` 数据根可用；双版标签调换顺序仍选择 293；健康增加 uptime 字段仍可就绪。
- 基础：旧 `0600` 回执与 `0700` 程序目录在原准备入口迁移，UID 1001 可实际执行。
- 错误用法：只替换程序而保留原摘要。正确处理：由原安装流程登记实际程序，使用入口继续核对真实字节。

### 6. Tests Required

- `test_manage`、`test_native_sender`、`test_cluster_deployment`：普通样本与危险根、标签缺版本、健康必要字段错误。
- `test_tui_sender_launch.ManagedProgramTests`：两份程序、扩展元数据、原缓存失效、损坏/权限拒绝、旧安装迁移及原 npm 安装 umask077 下的 UID 1001 执行。
- `test_account_runtime`、`test_storage_backup`：原准备分支触发迁移，root 保护且 sender 可读的回执继续用于备份来源证明。

