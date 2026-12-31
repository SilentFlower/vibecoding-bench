# 平台系统更新

管理员通过统一后台的“系统更新”弹窗（侧栏版本号或 `/updates`）检查发行、安装及回退。默认每六小时检查一次，安装由管理员明确点击。下载阶段继续接单；切换阶段先暂停新工作，等待已有 API、CLI、Pi、评审和凭据活动结束。

本文仓库命令使用 `deploy/flower2api/` 源码入口。已安装更新器的固定包继续位于 `source/deploy/v3/`，由来源映射从新目录复制。systemd 启动路径、Compose 策略及服务归属检查沿既有合同。日常短入口为 `scripts/flower2api-stack`，原 `scripts/v3-stack` 兼容转发。

## 发布端一次性配置

1. 在受控运维环境生成独立 Ed25519 密钥。平台签名密钥与请求内核签名密钥分别管理。

   ```bash
   umask 077
   openssl genpkey -algorithm ED25519 -out platform-release-private.pem
   openssl pkey -in platform-release-private.pem -pubout -outform DER -out platform-release-public.der
   python3 -c "from pathlib import Path; print(Path('platform-release-public.der').read_bytes()[-32:].hex())"
   ```

2. 将完整 PEM 私钥配置为仓库 Actions secret `V3_SYSTEM_RELEASE_PRIVATE_KEY`。将同一把 64 字符公钥配置为仓库 Actions variable `V3_SYSTEM_RELEASE_PUBLIC_KEY`，用于受信候选构建的兼容演练。宿主安装同一公钥。
3. 手动运行 `v3-release.yml`，选择 v3 或 flower2api 并勾选 `publish`。流程联合构建两类镜像，在合成旧库上执行真实候选迁移、重复执行、新旧程序读写和快照恢复演练。证据通过后发布 `system-ci-<run_id>-<attempt>`。v2 发行附件包括 `system-release.json`、`system-release.sig`、`v3.json`、联合镜像包、`database-migrations.json` 和 `database-compatibility.json`。完整附件发布后，CI 原子推进 `updates/v3-migrations` 分支的签名目录。
4. 保持发行附件与批次不可覆盖。目录有效期为三十天。发布前必须配置有效 Ed25519 签名 secret，流程在构建前核验。

v1 的 `updates/v3` 保持原发行格式并续签三十天有效期。新通道首发承接旧发行引用。发行证据按数据合同覆盖受支持的最近四个或八个来源，来源清单摘要、实际镜像配置摘要和目标迁移合同一起绑定到签名发行。真实演练失败会阻断签名发布。

两库合同来自固定迁移登记。普通查询、日志及页面修改保持合同稳定。登记字段为 `id/version/predecessor/checksum/engine/kind/rollback_mode`，当前初始版本为 1。已发布迁移定义及校验和保持不可变。新增建表、补列、索引和回填应增加顺序迁移及固定执行实现，并经 CI 兼容演练。`verify_database_definitions.py` 检查数据库定义所有权和登记摘要。未知及破坏性迁移沿专项维护处理。

## 构建与手动发布

1. 日常提交到 v3/flower2api，或创建目标为这些分支的 PR，运行 `v3-build.yml` 的数据库定义与发行合同测试。手动运行同一入口时，继续准备制品、构建两个镜像并验收，保存 `v3-build-<run_id>-<attempt>` 清单 artifact。手动构建用于提前发现镜像问题。
2. 准备正式发行时更新 `deploy/flower2api/platform-release.json`，修复递增补丁，功能递增次版本。手动运行 `v3-release.yml`，通过分支选择器选择 v3 或 flower2api，并勾选 `publish`。发布端先检查来源和签名配置，再执行一次完整代码检查、双镜像构建、镜像验收和最近四或八来源（按数据合同分级）数据库升级/回退演练，随后发布与签名。手动构建后再发版会分别执行完整验证，Docker/Cargo 缓存继续复用。
3. 命令行等价入口：

   ```bash
   gh workflow run v3-build.yml --ref flower2api
   gh workflow run v3-release.yml --ref flower2api -f publish=true
   ```

4. 发布流程核对手动事件、工作流文件、所选分支及明确标记。签名配置提前校验，真实旧库兼容演练先于镜像推送；完整发行附件上传后才推进受信目录。发行序号从已验签的历史目录连续递增，工作流运行计数独立记录。
5. 发行完成后，由原 v3 实例管理员在“系统更新”中检查、准备和安装。仓库、镜像名、发行身份、信任根、数据合同、部署和持久数据沿既有更新链保持兼容；原 v1 底座按下节 SOP 补齐迁移能力。

### Claude 运行时制品验收

每个构建批次从固定官方输入构建一次 Claude 2.1.293 运行时。离线回环通过后生成运行时身份清单。账号镜像校验启动器大小和摘要，发送器核对实际执行映像。恢复配套使用同一映像身份，TLS 观测器同时核对实际映像和已验收位置。联合清单记录该身份并由既有系统发行签名绑定。

### 发布完成边界

正式发布直接使用当前手动运行构建的同批镜像和兼容证据。候选导出、上传、等待和换批链已撤去。`publish=true` 继续作为明确发布入口。

兼容演练通过后，两路镜像推送与离线归档并行执行。任一路失败会等待其余作业退出，保留本attempt的已开始标记；全部通过后才发布完整交付清单。大镜像包只进入正式Release，Actions发行artifact保留诊断清单和兼容证据。签名发行及原子目录发布完成即具备安装条件，构建缓存的后续保存独立收尾。

### 提取 AGY 1.6.1 V2 请求内核的登记包

带 AGY 配套的账号镜像在 `/opt/v3/agy-registration/agy-1.5.20-registered-candidates.tar.gz` 同批交付唯一现役的 `1.6.1-v2` 请求内核配套（`1.5.20` 与 `1.5.9` 执行体及过渡 `1520` 标签均已物理移除，账号镜像仅打包官方 `agy-1.6.1`；读侧保留历史清单/账本只读兼容）。正常 `v3-build` 手动构建和 `v3-release` 同批构建由 `manage.py build --agy-candidate-version 1.6.1` 打包并核验归档，发布前在断网容器内验收 `agy-1.6.1`、`1.6.1-v2` 探针并强制断言 `/usr/local/bin/agy-1.5.20` 缺失。通过已验签发行的 `v3.json` 按仓库摘要拉取账号镜像，或从同批 `v3-images.tar.gz` 校验加载，两者均可恢复这份归档。

归档长 294861 字节。本批为 AGY V2 补充 Claude Code `Bash` 单段规范 `cd <dir> && ` 前缀剥离双端等价兼容：监督器 `_client_args_match`（随工具等待 `completed` 事件声明能力位 `native_tui_tool_bash_cd_strip=True`）与网关 `match_tui_client_call_args` 在精确非空原始调用 `id`、工具名为 `Bash` 且存在冻结工具白名单（`schema.is_some()`）时，放行仅剥离单段目标为 `.`/`./` 或不含 `..` 穿越段、无 shell 元字符与控制字符的规范绝对路径（POSIX `/...` 或 Windows 盘符 `X:/...`/`X:\...`）的 `cd <dir> && ` 前缀（严格拒绝相对子目录、父目录、`~` 展开与命令主体篡改，剩余命令逐字节相等），热续轮、停放冷恢复与后续前缀核对无缝复用原会话与大上下文缓存，旧内核缺省自动保持原严格口径实现零停机滚动升级。同时延续前批为 AGY V2 开放 Gemini（`/v1beta/models/:action`）与 Anthropic Messages（`/v1/messages`）双入口原生视频附件透传（`video/mp4`、`video/webm`、`video/quicktime`、`video/x-msvideo`，覆盖用户轮、冷历史导入与热工具轮忙态 `steer` 挂视频），放宽 Gemini 入口正文上限至 `64 MiB`、补齐 `count_tokens` `video` 块有界估算与 `decode_media_support` 通配匹配（`精确键 > type/* > */*`），在 `attach_images()` 实时识别原厂编辑框 `couldn't attach <file>: media too large:` 并秒级转 HTTP 400 `AGY_MEDIA_TOO_LARGE`（不硬编码单文件上限、避免 12s 停滞 502），同时贯通 `finish_tools` 受控字段路径、`public_input_field` 嵌套路径投影与 Messages `AgyInput` 结构化 `error.code`/`error.field`。同时延续前批修复 AGY V2 下游客户端中途断连引发的写前空跑与写后推进污染原生会话导致大上下文缓存归零问题：（1）网关侧为 `text_history` 普通续问新增 `ToolReplay::try_subscribe_text_history` / `try_mark_closing_if_no_readers` 同锁原子订阅与 `GeminiOutput::wait_pre_write_detached`，在尚未进入 `prompt_write`（且排除停放冷回填与热工具续轮）时若主连接与重读者全断，立即复用可重试首输出超时取消头中止任务、捕获受信 `rejected(before_send=true)` 跳过冗余终态对账并 `restore_unsent()` 撤回回执，杜绝空跑与同文重试 409/503；（2）V2 监督器在进入 `_turn()` 写前排队/准备阶段遇带可重试标记取消统一签发 `BeforeSendRejected`，并在主会话就绪轮写前按「先失效旧清单 → `mode=ro, timeout=0` 在线校验备份 → 原子发布 `rollback/restore.json`」维护单槽回滚快照；当断连后写后推进完成的 `ready` 态或断连遗留无 `functionResponse` 的 `parked_tool` 态收到携带上轮历史的改问时，自动关闭旧热进程并按两阶段 `applying.json` 崩溃补偿协议原子还原原生 SQLite、精确截断三份转录并清理 1.6.1 `logs/chunks/` 分片镜像后原地 `--resume` 复用原会话与前缀缓存（`checkpoint_resume=rollback`，换库异常安全 fail-open 退回 `agy_tui_history_mismatch` 且阻断影子克隆借用待恢复工作区）。同时延续前批修复 Gemini 原生入口（`messages_history=False`）经 OpenAI Responses→Gemini 等中转时，工具调用轮前导纯文本被剥离、裁剪或重排引发连环 `gemini_pending_call_mismatch` 退回 `tui_history_fork` 与缓存归零的问题：`tui_supervisor._tool_results` 在 Gemini 入口前置历史、`functionCall`（名称/ID/参数/签名）与 `functionResponse` 精确匹配的前提下容忍 `model` 工具轮纯文本差异（严格拒绝非纯文本脏分片及原轮无正文时伪造非空文本，Messages 入口保持零变化）；`_parked_prefix_key` 同步对含 `functionCall` 的 `model` 轮忽略纯文本（并只读兼容升级前旧内核停放检查点 `strip_model_call_text=False`）以贯通停放路由；Gemini `ready` 与停放检查点沿与 `_save_visible_history` 一致的增量/全量边界，从原模型权威输出（`original.is_bare_call` / `parked['model_key']` 及续用 `ready`/升级检查点继承）递推持久化 `gemini_history_key`、`gemini_turn_count` 与裸工具轮索引 `gemini_bare_call_turns`（缺失证据时 fail-closed 不走宽松归一化，防止历史裸工具轮被注入非空正文、先剥离后恢复正文误判及增量 `[Q]` 丢失前文），纳入 `_matches_history`、仅针对含新增用户轮的等价历史取消防重规范化（冷回填保留 `full_key` 维护 `tool_recovery_key`）及 `history-workspaces` 路由，一并消除无 ID 中转热工具循环结束后跨用户轮的缓存断层；配套网关 `execute.rs` 在远端热续轮冲突降级独立历史分叉时补写 `history_fork_detail`。同时延续前批补齐 Claude Code `2.1.354` `/rewind` 局部压缩识别（`Summarize from here` / `Summarize up to here`）：`tui_supervisor._messages_auxiliary` 与网关 `tui_tool_history::is_compaction` 同步覆盖全量 `/compact` 与两类局部压缩任务句（共需 `CRITICAL: Respond with TEXT ONLY`），使向后局部压缩命中主库只读影子复用、向前局部压缩在剥离工具且 240s 首输出超时下独立隔离执行不污染主会话，网关 `compacted_summary` 同步兼容可选单行 `<artifact-content-authored-by-others/>` 跨作者前缀。同时延续前批兼容修复 Claude Code `2.1.354` 两项细节：（1）`tui_supervisor._is_title_prompt` 与网关 `is_tui_session_title` 同步放行标题正文 `<session>\n` 前可选的单行 `<tools-used-before-summary>...</tools-used-before-summary>\n` 标签（严格拒绝含换行、未闭合或嵌套 `<` 的异常前缀），消除 2.1.354 标题请求误入主轮隔离失效与重复重试；（2）网关 `messages.rs` 的 `builtin_claude_skills` 过滤支持多行技能描述续行（修复 2.1.354 `claude-api` 的 `TRIGGER`/`SKIP` 续行残留粘连及中断后续内置技能过滤）。同时延续前批联合修复 AGY V2 线上三项问题：（1）工具参数核对误判引发高频 `history_fork`：监督器基于原工具轮已归一化（含根 `$ref` 展开及目标对象 `additionalProperties`/组合子核查）的工具定义随工具等待 `completed` 事件冻结下发 `native_tui_tool_arg_schemas`（网关与监督器共享单一事实源，旧内核缺省自动保持原严格校验实现零停机滚动升级），在真实携带精确原始调用 ID 时允许客户端剥离未声明额外键与可选 `null` 键（含同时补齐默认键、裁剪全部键后省略 `args`、回填省略 `tools` 与隔离停放轮经 Messages 严格前缀 / Gemini 归一化前缀 `parked-id-v1` 路由恢复），同时继续严格拦截共有业务键值篡改、必填键删除（含必填可空键）、已声明非空键/开放对象动态键删除与无 ID 批次剥离，并在 `HistoryForkDiagnostic` 记录脱敏受控 `call_args_diff`；（2）未识别的无工具带历史侧路污染主带工具会话：监督器合并单一三态 `_ready_mcp_capability`，当带历史无工具 Messages 请求命中 `inherit_mcp=True` 就绪主工作区时迁至按完整输入确定性派生的 `no_tools_scope`（保留主工作区热缓存与无工具子流续轮缓存，主工作区已启用 `history_prompt_key` 且前缀推进时复用完整摘要防误杀，主工作区在途阻塞时异文仍沿用 `agy_tui_distinct_text_history` 交由网关隔离），并实施公开 `scope` 级双向在途同文互斥及跨工作区防重（覆盖带工具完整重试以及带工具/无工具无历史增量 `[Q]` 重试的 `cancelled`/`unresolved`/`timed_out_input`/崩溃 `active`），禁止借删工具绕过 `parked_tool`/`uncertain_attempt`；（3）编排器 `cleanup_environment_steps` 补齐 `owns_environment` 与 `_check_node_fence` 过滤消除多节点周期 `failed`。同时延续前批新增 AGY V2 有会话作用域 `WebSearch` 跨代次受管刷新热续轮支持（`original.relay_enabled` 与 `original.parkable` 解耦：有会话作用域的 `WebSearch` 轮次保持不可停放与 150s 热等上界，但启用受管刷新时随 `refresh_snapshot` 延续 `tool_wait_expires_at_ms` 并声明 `native_tui_credential_relay=true`，修复长会话跨原启动快照到期点后发出 `WebSearch` 触发流内 500 `AGY工具等待回执无效或已到期` 及重试 409 `AGY_TOOL_CONTINUATION_TERMINAL`；匿名无会话轮维持原快照到期约束），延续前批 AGY V2 停放检查点后单轮新对话隔离自愈：显式会话留存 `parked_tool`（无论有效或已过期）时，同会话发起的带任意工具声明单轮无历史新对话（同模型或切换模型、Messages 或 Gemini 双协议）按公开会话 `parked-new-dialogue/<full_key>.json` 防重指针与换模型专属工作区核对后直接分配全新隔离工作区执行（`history_origin` 锚定公开会话，第 2 轮、热/冷工具续轮及热续空回复 `recoverable_tool` 恢复继续经按模型隔离且优先主停放精确调用 ID 的 `history-workspaces` 路由复用热缓存，精准冷续恢复收口后解除已恢复首轮公开指针，未进入 `_turn()` 的写前拒绝自动清理孤立指针），既消除停放后重开首轮持续 HTTP 409 死锁，又完整保留原停放检查点热恢复及跨恢复/跨重启防双发保护。同时延续前批阶段 2 `agy-1.5.20` 物理移除与账号镜像瘦身（纯 `1.6.1` 单执行体交付，同时移除编排层 `allow_transitional_1520` 过渡放行），延续前批 Claude Code `2.1.354` 零缓存丢失 `ToolSearch` 兼容（`DeferredToolPlaceholder` 强制 Lazy、首轮 `tools/list` 冻结、`extra_definitions.json` 单调白名单热增及 `tool_reference` 自动展开 Schema + `call_mcp_tool` 指引，覆盖热续轮、空闲复用、普通重启、停放恢复与影子克隆；同步补齐 `2.1.354` 离席摘要/两类建议/自定义语言标题识别、`CORE_EAGER_TOOLS`、短格式模型身份行过滤及 `/v1/messages/count_tokens/` 尾斜杠归一化），并将 AGY 请求内核与全部 OAuth/刷新/核验/额度管理链路统一收口至唯一现役 `1.6.1`（存量老标准 `consumer` RT 沿常规槽位无感刷新核验，新建与重授统一走 `1.6.1` Unified OAuth 单套餐自动确认、多/无套餐拦截；停机历史 `1.5.20-v2` 环境在唤醒/重建/迁移时自动收敛至 `1.6.1-v2`）。本批 V2 延续前批修复两项线上故障：（1）忙态 `steer` 落盘时间差引发的误报 `agy_tui_turn_ownership_changed`：`_answer()` 在遇到来源为 `USER_EXPLICIT` 且前缀匹配的进行中态（`PENDING`/`RUNNING`/`WAITING`/`QUEUED`/`IN_PROGRESS`）`steer USER_INPUT` 时保持未确认状态等待下一拍切至 `DONE`（不推进 `steer_index`、不解除投影门禁，未切 `DONE` 即出模型步仍拦截 `native_tool_steer_unconsumed`），并为五类真正的归属冲突补齐细分诊断子码（`ownership_unexpected_user_input` / `ownership_steer_source` / `ownership_steer_content` / `ownership_steer_status` / `ownership_after_cancel`，网关诊断白名单同步放行）；（2）`_turn()` 在写入 `ready` 检查点前拦截纯空白且无停止词命中/非合法建议轮的残缺模型回复（按 `unverified_empty_output` 关闭进程，并向 Messages 与 Gemini 热续轮统一签发 `tool_history_ready=True` 恢复证明，合法空建议轮继续补齐 `finishReason=STOP`），使两协议热续轮与停放历史续轮均能自愈而非锁死 409。配套网关同步修复三项线上稳定性问题：（1）拒绝未交付任何可公开内容或原生终态（`finishReason`/`blockReason`）的 `completed` 调用 `output.complete`，同时为 Gemini 热续轮同步跟踪 `tool_results_delivered`（SSE 进度 ping 仍限定于 Messages），防止污染 `ToolReplay` 与 `phase="success"` 引发连环 502 重放风暴并按 `orphaned` 允许重试自愈；（2）将 `history_budget` 从复用 64 MiB `FRAME_LIMIT` 独立扩容至默认 256 MiB（支持 `AGY_HISTORY_BUDGET_MIB` 16–1024 MiB 覆盖），将已到达续轮触发的 `tuiPark` 改为软记账避免大上下文带图后缀连撞 503 且让原热进程空等 150s，在普通正文成功收口（`finish_success`）立即释放原工具轮，并在无预算停放轮撤回/无人认领收口时释放大块 `ToolTurn` 仅留轻量 `ParkedSideQuery` 维持未消费前的侧路解绑资格；（3）修复热编辑 AGY 账号切换为 `active` 时残留 `disable_reason` 与历史资格/条款停用提示的问题，并在 `finish_agy_tools` 400 拒绝与 `tui_history_fork` 降级点补充冲突子码日志。同时延续前批 Google 原生入口（`/v1beta/models/:action`）V2 全面对齐与协议兼容增强：（1）向带会话作用域的 Gemini 工具轮全面开放 150s 自动停放（`parkable`）、停放检查点恢复（`_resume_checkpoint` 改为按 `value['messages_history']` 传 `messages` 标志，不误解析 Gemini 业务 JSON 中的 `result` 字段）及跨代停放加载与无 ID/占位签名恢复，并放开纯文本历史分叉；（2）放行 Gemini `toolConfig.functionCallingConfig.mode = "ANY"`（底层降级为 `AUTO` + `allowedFunctionNames` 工具子集过滤，未知枚举与非法白名单继续 400 拒绝）、`parameters`/`parametersJsonSchema` 为 `null` 归一化为空对象，以及容忍并忽略 `tools` 中的服务端内置工具项（`googleSearch`/`google_search`/`googleSearchRetrieval`/`urlContext`/`url_context`/`codeExecution`/`code_execution`，不替客户端执行服务端搜索或抓网页）。配套网关同步修复流式 `/compact` 120s 首帧误杀（放宽至 240s 对齐非流式预算）、修复第四档「保留客户端扩展」误删 Gemini `systemInstruction`（改为注入首条用户消息 `<system-reminder>` 且回执继续沿用含 `systemInstruction` 的完整 `body_key`）、补齐 Gemini 无显式头多轮派生会话（匿名首轮严格隔离零串用）及无 ID + 绕过占位签名工具轮热认领与停放接管，并在入口单一权威位置归一化合法 `role: "function"`。同时延续前批三项线上稳定性与兼容修复（`1.6.1` 影子克隆 `.system_generated/logs/transcript.jsonl` 截断与 `chunks/` 清理、忙态 `steer` 后端落盘确认屏障与 `VALIDATED` 模式放行）、多并发超 10KB 工具回包 `plan_steer` 单笔隔离与分级预算装填（媒体附件强制层 → 提醒/插话优先层 → 超 10KB 工具响应小体积优先装填且按原始调用顺序输出），避免单笔超 1.44MB 巨型日志或纯控制序列连坐整批正常大回包、长规则与 PDF 附件（并按 `last_delivery_reminder_steered` 精确推进 `reminder_step`，网关诊断白名单同步新增 `budget_exceeded` / `unnormalizable` 兼容历史 `chunks_rejected`）；同时延续前批将 `1.6.1-v2` 的 Eager 工具预算由 `17,500` 上调至 `19,000` tokens 与独立隔离 PDF 渲染通道（`pdf_render.py` + 账号镜像 `--require-hashes` 锁定 `pypdfium2==5.15.2` + `vibebench.agy-pdf-render-protocol="1"` / `agy_pdf_render_protocol: 1` 能力门禁）：全面支持 Anthropic Messages 用户消息 `document` 块（`base64 application/pdf` 与 `text/plain`）、Gemini 内嵌 PDF 以及热/冷 `tool_result` 中的 PDF 与图片块，统一按模型 `image/png` 视觉能力准入（Gemini、Claude、GPT 全视觉模型可用）；单轮支持最多 10 份 PDF、合计 100 页 PNG（三档自适应 DPI 与 32 MiB 输出预算、超限降档重试、独立 `python3 -I -B` 无 `preexec_fn` 受限子进程防崩溃/OOM），用户轮与冷历史复用 `attach_images()` 并严格对齐多页混排 1-based 编号，热工具轮 `finish_tools()` 锁外渲染后经忙态 `steer`（`send-immediately`）挂图通道同进程零重启送达并保留前缀缓存，停放恢复在替换原库前完成渲染确保写前失败零脏状态。同时延续前批四项稳定性加固（正文斜杠命令 `U+2060` 隔离、1.6.1 `machine_generate.go` `RETRY_LINE` 429 兼容、启动公告浮层有界 `Esc`、`StructuredOutput` 30s 短热等与第 31 版 `100%` 默认自动压缩迁移）及 `queuedMessages: "send-immediately"` 超 10KB 工具回包 TUI 无损插队（超 `10,112B` 工具输出与远程压缩长规则自动按 180KB 切片经 PTY 送入同轮、MCP 仅返占位符，并配有写前降级抗截断顺序 `[system_reminder, user_followup, tool_reminder, text]`、降级截断不误推 `reminder_step`、`client_cwd_hint` 容器 `output.txt` 禁读规则与统一 192KB 可选提示预算守卫），对 `1.6.1` 追加 `--no-server` 与 `AGY_CLI_OSC94=off`/`AGY_CLI_GRAPHICS=off` 防串连及控制码干扰，统一修复普通首启、历史冷导入与附件重启三条路径的冷启动 `:listExperiments` 实验标志竞态（有界等待 `Experiments refreshed after login` 并透传 `experiments_ready_ms`/`experiments_wait_timeout` 诊断），收紧跨二进制检查点来源校验并拦截 `1.6.1` 升级交接中已清理的 `.user_uploaded/` 外存媒体库以干净回落历史重导入。V2 提供空闲证明与监督器 RSS，配合同批发送器回收完全空闲的高 RSS 监督器，并声明账号级子代理提示能力（位置冻结在会话检查点）。V2 隔离同会话的 Messages 侧路查询，并在 worker 满载时允许 `WebFetch` 工具批次主动停放。配套网关按压缩及子代理派生前的公开键识别等待工具的侧路，已停放批次按回执的待领用状态继续授予隔离资格。同会话的 Messages 作业在途时，异文、无工具、无历史的 Messages 单轮核对防重回执后使用独立临时工作区。原轮和侧路可以共用模型和系统词。同系统词网页摘要的顺序隔离由网关侧路解绑承担。V2 在 `19,000` token 安全预算内优先加载原生内置工具（核心工具优先、其余按体积补位，再分配 `mcp__*` 扩展工具），其余工具可通过 MCP 资源按需读取定义并调用；多工具批次在首个调用完成绑定后即交付有效外部调用，由 `deliver()` 承接原厂串行派发的后续工具。使用原厂默认系统词时，V2 保留空的 Agent 正文，惰性工具的加载指引随首轮或冷导入提交。原厂压缩越过上次指引或账号提醒的位置后，若仍在工具循环内则随紧接着的 MCP 工具回包补注一次，否则随下一条新用户消息补注一次。冷导入时，账号短提醒随当前问题或工具续答提示提交。V2 实时监控同时识别 `input_loop.go` 的 `SendUserMessage failed:`（含账号验证/资格拦截），并将完整多行原厂错误日志与验证链接随 `agy_tui_diagnostic` 关联至对应请求；同时记录写前各就绪阶段毫秒数与 `pre_write_stage` 诊断。本批 V2 的 `client_cwd_hint` 将工具路径解析与面向用户的回复展示分离：工具参数与命令继续沿客户端真实工作目录解析，用户回复覆盖原厂 `<communication_style>` 强制输出 `file://` 全路径链接的规定，默认使用简洁的工作区相对路径。

AGY 账号的「保留客户端扩展上下文」在 V2 新会话生效。网关省略客户端顶层系统词，将 Messages 的 Skill 清单与 Hook 补充放在对应的用户轮。客户端模型身份、Git 提交与 PR 署名、剩余令牌、Claude Code 内置辅助技能（`update-config`、`keybindings-help`、`claude-api`）四项由账号单独选择，默认关闭。若末轮全部是已关闭的自动提醒，网关在本地结束该轮。第 29、30 版迁移保存账号选项及原工具批次的选择。独立追问按接手账号实际保留的内容核对重读，首次发送时将选择和回执一起写入。

配套监督器声明 `tui_client_extensions` 后，原厂压缩越过会话提醒位置时，可随下一条用户消息或下一次工具回填补回稳定部分。客户端主动压缩后以客户端重发的清单为准。滚动升级时，旧组件沿用户消息投递扩展。请求详情的「内核已登记压缩恢复」表示本次已收到监督器的确认。

本批 V2 对用户信息查询的 HTTP 代理握手故障补试一次。持续故障按网络错误收口，账号保持原状态，线路恢复后可以继续接单。网关兼容旧 V2 对同一连接错误的误报。明确的账号资格限制和 Google 验证仍按原策略处理。启用握手重试时，在账号「请求内核」中选择本批 V2。已有账号按原摘要继续运行。

原生续期只在 HTTP 代理交付 OAuth 隧道前补试一次。两次建连均失败时，管理端核对原生进程已结束、凭据仍为本轮强制过期副本、原厂没有明确拒绝刷新，随后终止本次操作。网关按原账号、操作和代次解除占用，后续请求可重新续期。结果不明时沿用原操作对账，明确拒绝刷新时需要重新授权。

前一批 V2 配套修复两项线上体验问题：（1）网关在账号系统词策略剥离前提取客户端真实工作目录（支持 Claude Code `# Environment`/`<env>`、Codex 多轮 `<environment_context><cwd>` 与常见 Agent `Current working directory:` 声明），经受信任私有头 `x-v3-agy-tui-client-cwd` 与监督器能力位 `tui_client_cwd_hint` 协商透传至 V2 监督器，在首轮、冷导入、远端压缩后、工具循环/停放恢复切目录时按 192KB 预算自动注入 `<system-reminder>` 纠偏，消除原厂 CLI `<user_information>` 容器隔离路径 `/native/agy-tui-sessions/.../work` 对工具文件路径的污染，且只读影子轮保持零注入；（2）`headless_search` 容错提取 Google Grounding `SearchWeb.summary` 摘要正文，网关在无域名过滤或全部来源通过过滤时附带 `text` 内容块并在 SSE 中按 `text_delta` 分帧，修复 Claude Code `WebSearch` 仅剩域名与跳转链接、缺少摘要正文的问题。已有账号按原摘要继续运行，启用本次 V2 修复时请在账号的「请求内核」中选择与本批清单相符的 V2。

本批前序 V2 停放工具恢复（`checkpoint_resume=parked_tool`）在通过全部可用性校验后原子复用原工作区路径，不再每次生成随机工作区目录；只读影子轮（`shadow_fork`）在主会话空闲加锁并备份原库与两份转录位置后借用主会话同路径运行，收口及崩溃恢复时原子还原原库与转录，并在主轮并发到达时主动取消影子让路，消除路径漂移导致的系统词前缀缓存失效。同时，当无前置模型步直接落盘 `ERROR_MESSAGE` 导致 `cli_execution_error` 时，在终态诊断兜底保留原厂报错正文或 `model output error:` 日志。配套网关对客户端已断开且无活跃重读订阅者的可停放工具轮提前走 `tuiPark` 主动停放并释放热等槽位，历史预算不足时无感回退 `Claim` 且完整保留断线重连重读。已有账号按原摘要继续运行，启用本次 V2 修复时请在账号的「请求内核」中选择与本批清单相符的 V2。

本批前序 V2 在交付工具前核对原厂本地作废记录。原厂在同一轮纠正调用时，保留中间正文和累计用量。已有账号按原摘要继续运行。启用这项修复时，在账号的「请求内核」中选择与本批清单相符的 V2。

V2 写完粘贴内容后会先通过 PTY 从端队列（`FIONREAD`）确认 CLI 已消费全部粘贴字节，再等待 PTY 回显并稳定 150 毫秒后独立写入回车（无回显 500 毫秒、总等待硬上限 1000 毫秒），避免冷启动或大正文场景下回车紧贴粘贴结束符被原厂吞键；回车发出前取消时清空提交状态并发送 Escape。受管刷新启用时，热续轮携未过期新代次可继续复用活体压缩进程而不必因原快照过期强制停放冷重放；首轮空会话在确认原厂未摄入且无对话档案时遇首输出超时可干净恢复空态，避免永久 409。同批网关在首输出超时后的同文重试中等待旧回执结算，再按回执认领可执行的新轮。V2 工具热等待受 150 秒安全上限约束（预留原厂 180 秒 MCP 超时裕量），到期对可停放轮次主动落盘停放并由网关无缝切为 `History` 接续，同时在投递工具结果前校验原厂步未提前终结；`CallerTools.observe()` 对非法或本地拒调工具立即速失败，普通轮次允许紧邻 `EMPTY_MODEL_OUTPUT_ERROR` 自动重试并在 2 秒有界宽限内轮询恢复，内置工具参数按宽松对齐核对并贯通 9 项受控诊断子码。V2 对不开启本地拦截的 `away_summary` 与 `suggestion` 辅助轮支持只读影子克隆（Shadow Fork）：在主会话空闲且与就绪检查点（精确全前缀或离席摘要最新尾轮切片，含 `history-workspaces` 分叉路由）对齐时，以 WAL 安全的只读 SQLite 备份将主库克隆到固定 `<scope>/shadow` 目录并 `--resume`，复享主会话已压缩上下文与跨次前缀缓存，收口后立即清空影子目录且绝不写回主会话；并发冲突或库步漂移时自动无感回退冷导入，并贯通 `shadow_fork`、`shadow_clone_ms`、`shadow_fork_fallback` 诊断字段。V2 监督器在凭据换代与后台 `_reap()` 间按作用域引用计数保护 `reaping_scopes`、跳过 `attached` 作用域、在条件锁外以受限并发关闭进程并在重建新会话前等待同作用域旧进程完成 `TOKEN_PATH` 清理，消除换代竞态 502 与持锁阻塞；同时在写前取消/空超时落盘裸 `phase='empty'` 占位后的工具取消或故障收敛路径中，保留本轮系统提示词摘要与提示位置，避免将 `agent_system_sha256` 错写为空导致后续续接永久 `409 agy_tui_system_prompt_session_changed`；并向 Gemini 协议开放分叉工作区路由（`_history_workspace`）与 `history_prompt_key` 延续，配合网关按尾轮工具结果判定 `history_fork` 放行，使曾含历史工具轮的 Gemini 会话在热失配后可自愈并在后续轮次持续复用分叉热进程与前缀缓存。

#### 核对 AGY 请求恢复

刷新后的首次身份读取失败时，原操作使用已落盘的访问凭据再核验一次。核对同一个操作号、`first_failure=identity_check` 和新代次。成功时原请求继续。持续失败由后台沿原操作对账，刷新令牌只消费一次。

V2 在正文写入前按编辑区显示的附件数量确认进度。单步持续 12 秒无进展时逐步减少重绘，在旧进程退出后尝试恢复一次，按原顺序装载全部图片。每张确认后重新计时。故障时可从尝试记录的 `agy_tui_diagnostic` 查看 `attachment_expected` 和 `attachment_observed`。后者缺省表示画面暂时不可读。恢复成功可同时看到 `images_attached_ms`。持续停滞时，`pre_write_stage=attach_images` 和写前拒绝回执可用于核对原请求是否可重试。已开始提交的轮次保持原防重约束。

#### 核对 AGY V2 长会话接续

选择长会话空闲时段合并更新。更新前先让在途工具完成回填。环境换代后，旧代的登录状态、工作目录和未决工具仍按原有隔离与回执规则处理。

首次换到本批 V2 时，旧检查点缺少恢复坐标，仍按完整历史恢复。新内核运行后，在同 `1.6.1` 原厂二进制（`source_sha256` 一致）的受管安装中，即便变更 V2 Python 内核修订或在会话空闲期间连续升代，发送端也可复用旧代已封存的 `upgrade.db` 恢复相同账号、环境和令牌的匹配前文。登录文件由新进程重新创建。普通停机、账号迁移、退役与回退沿原清理路径处理。

- 对 AstrBot 4.30.4，只有已完成 Gemini 轮次末尾独立存在固定的临时追问引导时，监督器才额外记录省略该分片的历史摘要。保留完整提交，附件、其他提醒、工具调用与模型回答仍参与核对。可用连续两次生成中追加追问验证，按同一显式会话查看下一轮分叉次数。
- 长工具到达原热等待期限或在安装排空时获得停放证明后，仍按原期限核对回填批次。可恢复时仅在隔离副本中把已确认的调用和结果写成历史文字，兼容同批已完成内置工具（`read_resource`/`list_resources`/`manage_task`）与工具结果截图附件，且不重复注入已落盘的账号提醒；仅检查点漂移、外部工具已提前完成或超容量时退回冷导入。
- 在请求链路查看「原生检查点恢复」。`checkpoint_resume` 的 `upgrade`、`parked_tool`、`upgrade_tool` 和 `rollback` 分别表示普通升级、停放工具、跨升级停放工具以及断连回滚恢复。通过同一批次的调用 ID 核对结果只交付一次。实际缓存收益以模型用量为准。

- 确认网关、实际执行节点的账号发送器和选用的 V2 登记内核已配套。监督器声明 `tui_shadow_session` 后，透传的离席摘要、建议及 `/compact` 压缩请求均可用显式会话键查找只读快照。旧版组合沿用独立生成。保留真实摘要时维持现有透传配置。
- 在请求详情的「概览」核对会话标识来源。Gemini 多轮客户端为每个对话单独生成稳定的 `x-session-id`，每次请求只传一个值。网关还兼容 `x-conversation-id`、`x-astrbot-conversation-id`。按内容派生的键仅用于路由。
- 在「请求链路」逐次核对 `shadow_fork`、`shadow_fork_fallback` 和 `history_seed_ms`。同一请求先拒绝再分叉时，查看前次尝试的 `input_rejection_reason` 和后次尝试的 `history_seed_reason`。记录工具停放的前驱尝试及其 `tool_park_reason`。原生完成压缩的新增步骤见 `checkpoint_step`，旧记录缺失时原因保留为未知。
- 比较更新前后同入口、同模型的透传请求，分别统计主轮和辅助轮的历史导入次数、首输出耗时及实际缓存读取。命中率按累计缓存读取除以累计总输入计算。快照匹配仅表示本地复用情况。将本地响应、模拟、搜索、重读和中断单列。

在同批发行的源码目录操作。`AGY_RELEASE_MANIFEST` 指向已核验的 `v3.json`，`AGY_ENV_FILE` 和 `AGY_ENVIRONMENT_ID` 对应目标部署与反重力环境。在线或离线镜像加载沿上文入口。以下命令从已加载的同批镜像提取、校验并登记。

```bash
set -eu
agy_account_image="$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["images"]["account"]["reference"])' "$AGY_RELEASE_MANIFEST")"
agy_registration_dir="$(mktemp -d)"
agy_registration_archive=agy-1.5.20-registered-candidates.tar.gz
(
    agy_container="$(docker create --entrypoint /bin/true "$agy_account_image")"
    trap 'docker rm "$agy_container" > /dev/null' EXIT
    docker cp "$agy_container:/opt/v3/agy-registration/$agy_registration_archive" "$agy_registration_dir/"
)
(
    cd "$agy_registration_dir"
    printf '%s  %s\n' 8e6519f484063f3af97261071c115bde06ebfd6d1a1c8c11de95ab311f7b21ad "$agy_registration_archive" | sha256sum -c -
    tar --no-same-owner -xzf "$agy_registration_archive"
)
# 唯一现役 1.6.1-v2
agy_kernel=521b92a15e80f34b66ae5fb69694ba17541059d471c5863a7d6a6cca785b7724
sudo python3 -B deploy/flower2api/manage.py stage-agy-kernel --env "$AGY_ENV_FILE" \
    --environment-id "$AGY_ENVIRONMENT_ID" --source "$agy_registration_dir/$agy_kernel/agy_runtime"
```

首次创建及原 1.5.9 / 1.5.20 V1 / 1.5.20 V2 环境重建或平台滚动更新时，编排从目标镜像核验并登记唯一现役的 1.6.1 V2。已选择现役 1.6.1 V2 内核的账号继续使用原摘要。管理员可在账号的「请求内核」入口将存量历史账号热切到 1.6.1 V2。更新仍按原排空许可处理在途请求和工具回填。账号镜像已物理移除 `/usr/local/bin/agy-1.5.20` 与过渡 `1520` 标签，OAuth 授权/重授、刷新、额度读取与 V2 请求统一由官方 `agy-1.6.1` 执行（存量标准 consumer RT 沿原有槽位无感刷新核验）；已有 v2 宿主（`upgrade_system_updater.py` 对既有 v2 返回 `already-current`，须走同协议源码刷新流程）在升至纯 `1.6.1` 版本前须已含阶段 1 放宽校验（未刷新旧宿主在离线包降级路径会拒收纯 `1.6.1` 清单），并在阶段 2 切换前或切后执行任何历史版本「安装」重装双执行体版本（如 `v1.68.0`）前完成一次同协议刷新同步 `system_update_host.py`，使历史重装自动走同步重建（刷新前如需退回双执行体版本须使用显式「回退 `rollback`」入口）。

需要从正式标签的源码包恢复归档时，在 Ubuntu 24.04 x86_64 上使用 GNU tar/gzip 执行以下命令。重建会核对唯一现役 V2 登记摘要及完整归档摘要。

```bash
agy_registration_dir="$(mktemp -d)"
python3 -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$agy_registration_dir"
```

### 构建缓存与兼容演练提速

手动构建与正式发布共用 `.github/actions/flower2api-build-cache`。Docker 层缓存按平台和编译产物、control、account 三个构建目标分开保存。Cargo 的 registry、git 和 target 挂载通过独立缓存恢复。缓存键只包含平台、Rust 配方和依赖指纹。只改网关或前端源码时精确命中，job 结束时不再提取和重存 Cargo 挂载。恢复前缀限定同一依赖配方。可信目标分支的手动构建与正式发布按原缓存配置保存。

缓存准备失败时，工作流记录告警并沿普通 Docker 构建执行。未命中时完整构建。层缓存导入和导出各限两分钟，导出错误单独告警；实际编译、迁移或发布失败继续阻断流程。

普通本地入口沿用 `docker build`。需要显式使用已存在的 Buildx builder 时，通过进程环境设置以下可选项，部署配置文件继续使用原 `V3_*` 合同：

| 环境项 | 含义 |
| --- | --- |
| `FLOWER2API_BUILDX_BUILDER` | 具名 builder，构建后通过 `--load` 加载本地镜像 |
| `FLOWER2API_BUILD_CACHE_SCOPE` | 可选 GHA 层缓存命名空间，自动追加镜像角色 |
| `FLOWER2API_BUILD_CACHE_WRITE` | `true`／`false`，默认只读；写入还需满足受信 CI 来源 |

builder 和 scope 仅接受最长 64 字符的字母、数字、下划线、点和连字符名称，首字符须为字母或数字。GHA 鉴权由当前 job 的 runtime 环境提供。缺少缓存 runtime 环境时使用本地 builder 缓存。

`manage.py build` 默认预构建。它从同一源码快照导出 Vue、网关和发送器产物，两类镜像使用这次导出的产物封装。手动构建和正式发布使用同一默认路径。需要回退或做对照时，使用 `manage.py build --no-prebuilt`。冷暖缓存对照使用两个新建的 Buildx builder，每个 builder 连续跑两次，四次使用不同的 `--release` 和 `--manifest`，保持同一提交及制品，关闭共享 GHA 层缓存。对比 `flower2api-build-complete` 的总耗时、源码版本和源码摘要。预构建路径另用 `flower2api-build-precompiled` 标记编译耗时。使用 Buildx 时，control 与 account 在编译产物导出后并发封装，日志行带 `[control]`／`[account]` 前缀；任一失败会终止另一方并报错，普通 `docker build` 保持串行。Rust 1.96 官方镜像默认使用自带 rust-lld 链接，无需另配链接器。

正式发布在同一个 4 核 job 内并发：合同单测在准备验证工具后转入后台，与缓存准备和构建同时进行，登录 GHCR 前收口；AGY 镜像验收在构建后转入后台，与旧库演练同时进行，推送前收口。后台日志在收口步骤原样输出，任一失败或等待超过 30 分钟都在推送镜像和签名发布之前终止。

历史双库演练支持 `--workers 1|2|4`，默认串行，正式发布显式使用 `--workers 4`。每路分别拥有独立容器、临时目录、数据库和操作 ID，每个来源保留升级、两次迁移、新旧程序读写及快照恢复。单容器继续限制 768 MiB 内存和 128 个进程，沿用无网络、只读和最小权限参数。任一来源失败后停止排队项，等待已启动项收口，再传播带来源标记的错误。全部成功后按原来源顺序写入证据。

正式发布按数据合同分级：两库合同与最新已签名发行一致时只演练最近 4 个历史发行，任一库变化或无法比对时演练最近 8 个。合同不变的发行不覆盖 5～8 个版本前且合同不同的实例直接升级。这类实例在更新页显示不可直接安装，先升级到合同变化的那一版（该版必然演练 8 个），再继续升级。

性能日志使用 `flower2api-build-role`、`flower2api-database-source`、`flower2api-database-complete`（含 `source_policy`）、`flower2api-background-check`（后台检查自身耗时）和 `flower2api-background-wait`（收口等待）事件；兼容证据格式保持原合同，覆盖策略不写入证据文件。新增 `flower2api-database-resources` 记录 Linux 主机范围的 CPU 峰值、内存可用量最低值、内存使用峰值及相对起点增量、OOM 计数增量、CPU 数和采样有效性。`scope=host` 包含 Docker 与其它进程，不能将其等同于演练进程独占资源。读取不可用时输出 `available=false`，未知值使用 null；统计仅进入性能日志，原演练错误继续传播。

测量需要分别记录缓存准备／保存、构建和演练耗时，并标明本地或 GitHub CI 条件。两路／四路对照使用同一候选及同一历史集合；合成八条历史必须注明真实镜像构成。正式 GitHub runner 的资源和实际八版本耗时由后续正式发行独立核对。临时恢复可使用 `--workers 1` 或 `--workers 2`；关闭新增缓存环境项可恢复普通 Docker 入口。

### 分支生效步骤

本轮代码在 flower2api 开发。GitHub 的 push 触发规则取自事件对应分支；v3/main 上的旧自动发布在各自同步工作流修复后生效。因此必须将构建发布修复同步到 v3，将旧 `docker-publish.yml` 的手动化修复同步到 main。默认分支当前为 main；新 `v3-release.yml` 也须在默认分支注册，才能稳定展示和触发手动入口。该工作流仍只允许 v3/flower2api 的手动发布。

同步时使用明确的提交和目标分支，并在推送前复核目标中的事件与 job 条件。当前分支文件的本地验证与远端各分支触发规则分别验收。分支同步、正式发行及生产安装各自按明确的 Git/上线授权执行。

### 上线准备与空间

准备阶段先核对本地镜像身份，仅拉取缺失角色。镜像拉取和加载的实际容量错误由 Docker 返回。更新器为自身新增的离线包核对缓存目录所在文件系统的可用字节；已有包继续校验和加载。下载前清理旧 `.partial`，新下载仍校验流式大小与 SHA256，失败清理临时文件。准备发生在关闭接单和停服之前，失败时原服务继续运行。

已安装的宿主更新器使用固定源码副本。本次空间逻辑按本文既有同协议源码刷新步骤更新宿主后生效。系统更新页安装镜像与刷新宿主源码分别验收。双库快照继续按下文预算保留恢复空间。

## 账号页选择 Claude CLI 直发

使用发行自带直发策略时，账号先检查节点选中的热核。若热核的直发插件摘要与该账号的策略不匹配，新会话使用账号镜像中通过完整性校验的同批内核。节点选择保留，管理员热切到兼容版本后，新会话随即使用该版本。已在途的工具回执仍按原会话归属处理。

从 v1.45.1 起，账号页保存的转发方式是生效内核的唯一选择。升级保留账号的当前值、待切目标及修订，新建、资料导入和重新启用沿各入口的既有默认。先通过原排空门禁在中央和各所属 SSH 节点安装同批签名 control 与 account 镜像。

活跃 Claude OAuth 账号在账号页选择“交互运行时 V2”并保存。使用 API 时，在 `PUT /admin/accounts/<网关账号ID>` 提交 `request_backend=tui_v2` 和该账号实收的 `request_backend_revision`。编排按原代理和归属环境准备同批官方 CLI。账号镜像声明的受管能力由系统提供，已有管理员策略优先。内建 `sec-default@builtin` 仍须启用。

管理接口展示当前选择、待切目标、`tui_direct_available` 和 `tui_v2_unavailable_reason`。V2 的新请求、原工具续轮和预热均要求当前 sender 与同轮预留确认直发。能力未就绪返回 503，并给出实际准备阶段。选中 V2 后只允许真实 CLI 生成模型响应，非生成元数据沿独立接口。v1.44.0 起，符合交互会话导入条件的普通 Messages 可使用结构化格式、指定工具、强制工具调用、禁止并行、带声明的 none 和非默认温度。验收仅针对用户显式选择 V2 的账号，逐笔关联公网 SSE、原代理、同一预留和一次模型投递。

v1.45.0 起，受管 V2 只承接具备完整账号凭据和直发 Mod 的请求。无法原生保留的本轮文本缓存断点、超出本轮无损粘贴范围的图片、错误工具结果中的图片、消息列表里的 system 指令以及来源无法核验的签名历史，会在投递前返回 `422` 和对应业务错误码。历史已确认图片、历史缓存标记、工具缓存声明、合法上下文管理和已核验签名按各自原生合同交付。

系统设置的「模型与缓存」分别保存主会话和 V2 原生子代理的缓存 TTL。两项均可选择默认、5 分钟或 1 小时。升级时首次补齐子代理时长，并承接旧设置的值。之后两项独立生效，同一个工具回执仍使用该轮已选定的缓存时长。

需要切回 V1 时，在同一账号保存“原生运行时 V1”，待原有轮及工具回执收口后确认 `native293` 生效。平台级故障使用管理更新页回退同批签名制品，按目标版本现场合同核对原账号、节点和已保存选择。

## 单部署镜像与容器名称切换

正式镜像采用 `flower2api-control/account`，控制 Compose 项目与网络采用 `flower2api-<deployment>`。账号容器采用 `flower2api-<部署哈希前12位>-<环境ID>`，保留 CLI/sender 后缀；最长 sender 名为63字节。部署 ID、持久数据目录、内部所有权标签、V3 配置键、systemd 服务名和签名发行身份沿既有合同保留。本版建立 Flower2API 正式维护基线，当前旧来源和已签材料用于首次交接及失败恢复。后续正式升级与回退从本版基线起算。

本次名称切换适用于操作者统一管理的单部署，沿同一签名通道完成一次维护。固定宿主更新器在应用镜像外持有源码和受信模板，需先按专项维护核对其精确根、源码 SHA、策略中模板摘要及服务归属，停止该独立服务并在服务锁和存储锁保护下同步已核验源码与模板。保持原策略、安装历史、revision 和 epoch 的归属；v1→v2 接入工具对已有v2返回 already-current，不能替代这次同协议源码刷新。

发布与迁移顺序：

1. 验证新包同批签名、配置/仓库/内容摘要及离线包。按既有交付要求完成包可见性和匿名拉取验收。
2. 预览当前部署的精确容器 ID、网络、数据挂载、固定源码和策略摘要，保存私有恢复材料；继续使用原维护门禁及操作日志，等待养号 CLI、API、评审和租约自然排空。
3. 更新器按已验证实际 ID 停止控制角色，创建快照。新项目创建前仅移除本操作冻结且已停止的原项目控制容器，持久挂载继续保留。
4. 新控制角色启动后，将当前登记的原账号网络角色以精确旧别名临时接入；重新核对环境、角色、镜像和来源，沿原 network-guard 入口更新新网络网关及实际控制 IP 的管理白名单，再逐项沿原环境维护入口重建。停止环境沿既有保留规则处理，后续唤醒采用新命名。
5. 验证控制及账号来源、原身份和数据、CPU/RAM策略、内核选择、原生预热及 CRIU 状态，再按原状态机开放准入。回收范围继续保护当前、最近两套完整历史及所有容器/恢复引用。

中断时先核对已完成的源码替换、容器与网络连接，按同一操作日志恢复。新旧网络的控制连接只能匹配一个受信部署网络，缺失或歧义保持拒绝。快照恢复继续服从 `release_started` 边界，开放后保留后来业务写入；历史发行附件保持原签名字节。

首次迁移可能需要恢复旧程序，旧程序只读取旧包来源。失败恢复时，已登记的新来源角色先由候选程序逐项收口，持久登记原代次、允许镜像和 CPU，保留账号记录与 HOME，再由旧程序重建；部分角色继续逐项核验实际进程、租约和允许镜像，未知归属保持维护关闭。账号内容相同而仓库族变化时也需要重建，保证来源与命名同步迁移。历史旧版本主动回退保障退出本次交付范围。

## 首次接入底座

首次接入是一次维护部署。当前暂停中的生产部署继续等待明确上线指令。以下命令中的配置、目录、公钥和版本由执行前的上线单固定。

前提：Linux amd64、Docker Compose、Python 3、OpenSSL。部署配置及更新状态归 root 所有；目录使用 0700，私有文件使用 0600。更新目录需要位于本地持久文件系统。目录路径应足够短，以容纳 Unix socket。

1. 获取同批签名发行附件和镜像，复用原部署 SOP 核对签名、精确来源、资源和数据归属。先保存原有账号状态、角色归属及内核选择。既有资源参数继续沿用。日常升级采用本次确认的双库自动快照策略。
2. 预览接入计划。`--release-dir` 中包含已签名清单、签名及原始 `v3.json`。v2 发行还需上述两项迁移附件。准备镜像时使用同一发行的 registry digest 或经过校验的镜像包。

   ```bash
   python3 deploy/flower2api/install_system_updater.py prepare \
     --env /srv/example/v3.env \
     --release-dir /srv/example/release \
     --state-root /srv/example/updates \
     --public-key <64字符平台公钥>
   ```

3. 同一命令追加 `--apply`，生成固定源码包、受信模板、私有令牌、维护门禁、`bootstrap.env` 和 systemd 单元。该步骤返回 `prepared`。
4. 按原部署 SOP 暂停入口、排空原工作。旧账号角色采用原运行时的受控停止和移除流程，保留环境行、HOME、画像、资源、凭据归属和内核数据。首次版本来源记录由新镜像重新创建角色时建立。旧角色尚存且缺少来源证明时，最终核验会要求对账。
5. 使用新底座和生成的候选配置启动两个控制服务。持久门禁保持关闭。

   ```bash
   docker compose --env-file /srv/example/updates/bootstrap.env \
     -f /srv/example/updates/source/deploy/v3/compose.yml \
     -f /srv/example/updates/source/deploy/v3/compose-updates.yml up -d
   python3 deploy/flower2api/install_system_updater.py finalize \
     --policy /srv/example/updates/policy.json
   ```

6. 核对预览结果后，同一 `finalize` 命令追加 `--apply`。它按配置 CAS 提交底座、校验身份及排空事实，再释放本次维护门禁。按上线单恢复原本需要运行的账号环境。逐项核对原身份、资源、内核与新来源记录。
   状态提交后或门禁释放后中断时，可重试同一 `finalize`。工具核对原发行、revision、epoch 和现场配置，继续本次收口。`--apply` 与独立执行器共用服务锁；补交首次接入前先停止已经运行的更新服务。后来安装或外来门禁按独立操作对账。
7. 安装独立服务。服务名应包含本部署标识。

   ```bash
   install -m 600 /srv/example/updates/vibebench-updater.service \
     /etc/systemd/system/vibebench-updater-example.service
   systemctl daemon-reload
   systemctl enable --now vibebench-updater-example.service
   ```

8. 在统一后台打开 `/updates`，确认当前平台和账号来源，点击“检查更新”。当前底座是最早可在线回退的版本。更早版本采用专项维护。

更新服务在宿主独立运行，使用固定部署策略。两个控制服务只读共享门禁目录；调度器额外访问私有 Unix socket。管理员请求沿网关会话鉴权和内部服务鉴权转发。浏览器请求只包含冻结版本信息。

## 已安装 v1 底座接入迁移能力

此操作在每个原 v1 宿主执行一次。执行前按上线授权固定源码版本和精确文件 SHA、部署策略路径及 systemd 服务名。工具默认预览：

```bash
python3 deploy/flower2api/upgrade_system_updater.py \
  --policy /srv/example/updates/policy.json \
  --source-root /srv/example/reviewed-source \
  --service vibebench-updater-example.service
```

复核计划后追加 `--apply`。工具要求门禁空闲、原操作已结束、服务归属匹配，随后保存固定源码、原策略及原状态副本，停止该独立服务并获取服务锁和存储锁。它仅更换固定源码，将策略能力切至 v2 并重置新通道检查记录。实际 Unix socket 返回迁移能力、原当前版本和原 revision 后完成接入。原安装历史、账号数据和 epoch 保持原归属。失败按已保存副本恢复；后来操作进入时保护现场并记录对账状态。

进程中断会留下 `updater-upgrades/<UUID>/upgrade.json`。未完成记录会阻止新接入。使用同一已核验源码入口按原 UUID 预览恢复，服务 inactive 时也可执行：

```bash
python3 deploy/flower2api/upgrade_system_updater.py \
  --policy /srv/example/updates/policy.json \
  --service vibebench-updater-example.service \
  --recover <原接入UUID>
```

复核精确副本后追加 `--apply`。恢复核对全部原/新源码摘要、策略与状态、空闲门禁及服务归属，获取独立接入锁、服务锁及存储锁，再恢复原文件并启动原服务。恢复自身中断时继续使用原 UUID。后来操作、外来源码及后续接入记录触发现场保护。恢复完成以原接口的版本、revision、部署及能力验收为准。

成功后到 `/updates` 检查新通道并安装。底座及受信 Compose 模板后续变更继续采用独立运维流程。

## 自动迁移及数据保护

日常升级按“准备下载 → 排空 → 停止两个控制服务 → 双库快照 → 离线迁移 → 切换验收 → 开放准入 → 清理”执行。弹窗的进度列表逐步显示各阶段与进入时间，操作详情显示快照大小、每库目标版本和完成状态。离线容器固定入口、精确镜像和单库挂载，关闭网络并限制资源。

快照仅包含 `bench/db.sqlite`、`gateway/gateway.sqlite` 和操作元数据，覆盖 WAL 已提交事务。工作区和账号 HOME 沿原挂载管理。操作目录为 0700，快照为 0600。空间预算包括逻辑页、WAL、快照、恢复暂存及 64 MiB 余量。空间不足时保持原版并显示需求。

快照存于 `operations/<operation_id>/database-snapshot`。默认保留最近两组已完成快照，同时保护活动与待恢复引用。只有归属和完整性校验通过的精确文件可被轮换。异常目录保留供对账。

安装失败且尚未开放准入时，执行器关闭门禁、停止本操作维护进程，按同一组快照逐库恢复，再恢复原程序。持久恢复意图支持替换及暂存复制中断续接。两库恢复完成边界先于原程序启动，重启后继续原程序验收。

账号已经重建时，恢复前冻结本操作的环境代次和角色登记。恢复业务数据后，以精确原值和续接值核对登记，再由原运行时收口候选角色。身份、凭据和业务记录按快照恢复。外来环境变化保持维护等待。

执行器在开放准入前先持久保存 `release_started`。到达该边界后，旧快照禁止覆盖当前数据库。安装成功后的显式回退保留后来业务写入，使用已演练的旧程序兼容路径。

## CLI 临时文件磁盘布局首次接入

1. 先按同协议宿主源码刷新边界核验独立执行器：固定安装根、原/新源码SHA256、服务归属及idle门禁，停止独立服务后备份并更新`system_update_contract.py`、`system_updater.py`和`system_update_host.py`，重启后核对原安装状态、签名目录与能力拒绝行为。当前已是v2的安装继续使用同协议刷新流程。
2. 先安装声明`scratchpad_storage=1`的兼容发行。该阶段保持账号组件内容摘要与原发行一致，沿原选择复用账号镜像、角色ID及generation；管理端具备恢复磁盘布局的能力。
3. 兼容阶段完成验收后，再安装同时声明`scratchpad_activation=1`的启用发行。声明来自实际控制/账号镜像的构建记录，跳过兼容阶段的安装会在宿主动作前拒绝。
4. 启用后的回退目标必须声明`scratchpad_storage=1`。兼容管理端依据已保存的账号数据建立原路径挂载，并可配合原账号镜像继续历史会话。缺少恢复能力的旧版在列表、回退准入和宿主失败恢复中受保护。
5. 两阶段分别沿原签名发行与安装操作验收。回退验收核对真实CLI原session、原路径文件、最新HOME及账号归属，sender性能按固定版本和负载比较。

## V2 工具回执恢复首次接入

- 已有 v2 固定宿主先执行同协议源码刷新。以候选签名发行关联的精确提交为新源码，从该提交的 `deploy/flower2api/system_update_host.py` 和 `deploy/flower2api/system_updater.py` 分别复制到原固定安装根的 `source/deploy/v3/` 同名位置。先按实际部署核对原服务的 `ExecStart`、当前发行、revision、策略和受信模板摘要。混合历史底座按实际文件计算旧 SHA256，候选逐个计算新 SHA256。
- 在独立服务空闲且维护门禁为 `idle` 时备份原文件，停止该服务并按原服务锁和存储锁范围替换。复核摘要并从固定目录用 `python3 -I` 验证加载，再启动原服务。复核原安装状态、revision、空闲门禁和签名更新目录。替换、加载或重启失败时恢复原文件并重新启动原服务。
- 用原系统更新入口安装签名候选。支持 `vibebench.tui-install-handoff=1` 的滚动安装按下文冻结范围、停止待换版旧环境并保留有效工具回执。仅具备原账号滚动能力的历史发行仍沿原流程等待工具续轮或实际活动排空。节点失联由原账号独立延期。显式回退沿原许可核对回执。[V2 工具等待与首次安装](#v2-工具等待与首次安装)
- 系统更新页的「核对并恢复」检查标为可恢复的单条原回执。旧 sender 使用账号整体空闲证明。新版 sender 支持单轮核对，同账号的其他会话可以继续等待工具。显示「该账号延期、平台可继续」时，恢复节点连接后可再次点击，后台也会自动重试。

### 历史停止环境的只读核验

中央编排在完整维护快照中，使用原更新凭据向固定宿主 Unix socket 请求一次历史环境读回。宿主对照正在进行的操作、门禁 epoch、原环境和角色、关闭草稿与已登记节点，按实际网关活动、租约及待回执决定读回。签发来源从原环境的 sender／账号镜像登记定位，使用本部署的固定平台公钥验签，再核对签发引用对应的 Docker 镜像摘要。SSH 节点须能给出同操作、同 epoch 的原节点观测。证据缺失、冲突和读取期间门禁变化均保留排空阻塞。

已有 v2 固定宿主按同协议源码刷新步骤接入。刷新清单包括 `source/deploy/v3/system_updater.py`、`system_update_stopped_host.py`、`stopped_node_observation.py`。宿主公钥、历史发行原字节与已有数据目录继续沿用。正式操作在服务空闲及门禁 idle 时核对原/新文件摘要、服务与锁，保留原文件和恢复路径；更新后以原 Unix socket 核对状态和认证。更新中的冻结与释放由原维护状态机拥有，此读取端点只采集证据。

## V2 配套内核首次接入

- 固定宿主首次接入时，按上节的同协议源码刷新流程，从候选发行关联的精确提交更新 `source/deploy/v3/system_update_host.py`、`source/deploy/v3/system_updater.py`，以及 `source/orchestrator/` 下的 `tui_kernel_catalog.py`、`tui_kernel_delivery.py`、`tui_kernel_update.py`。在服务空闲时核对文件摘要、备份并替换。重启后用原更新入口检查已安装版本和门禁状态。
- 此后每次系统更新核对实际选定账号镜像的配套包。中央滚动更新先入库，待原账号 sender 退场后自动激活。SSH 节点在本节点排空后、启动新账号角色前自动激活。复用账号镜像时沿用节点当前选择，并续接该账号镜像正在进行的激活作业。后续全量换版需要等待仍在运行的原 sender 结束原作业。
- 在系统更新页查看「账号后台更新」。显示原 sender 待停止或换版时，原会话仍可按原规则收尾。账号完成收尾或换版后可在原更新记录重试。更新回退按原镜像和作业记录恢复活动选择，已入库的内核版本继续保留。
- 回退到缺少自动激活能力的控制镜像时，沿原全量排空流程先恢复 SSH 节点的内核选择，再切换控制端。
- 首轮升级在节点已接续后失败时，候选控制端仍按原维护代次恢复节点内核。固定宿主收到回执后再启动历史控制端恢复角色。

## 日常安装与回退

### 主动取消与节点材料预取接入

- 已安装 v2 固定宿主先按本文件的同协议刷新流程，同步候选提交的 `system_update_host.py` 和 `system_updater.py`。更新器仍核对原服务、锁、策略、安装记录和空闲门禁。候选镜像交付独立的节点材料维护入口。原固定副本仍有旧统一空间预估时，此次刷新也激活上文已发布的准备空间处理。
- 首次从 v1.50.8 升级时，旧网关已经接回工具结果后正在生成的轮次，以及已经开始交付工具组的响应，继续按原轮收尾。刷新后的宿主通过旧网关已有的 scoped 能力取消其余推理。原排空期限继续适用。
- 新版宿主与网关协商后，维护会中断当前生成，并保留已保存的工具回执及消费事实。慢客户端的 HTTP 背压由原响应体的独立监护收口。V2 后台继续持有活动证明，直至回执和用量处理完成。重交已消费结果沿原拒绝合同，原请求命中完整响应缓存时沿原幂等复用。
- 下载准备阶段使用已验证候选预取 SSH 节点的目标镜像及配套材料。节点原角色继续服务。安装前及节点换版时沿原内容、配置修订和实际镜像检查。页面显示的“目标材料已准备”表示材料缓存状态，运行版本由原节点同步结果表示。
- 节点暂时失联保留待处理原因。认证、主机身份或节点同名材料问题显示该节点准备失败，并沿原独立节点更新处理。中央目标来源、维护入口或操作归属错误阻断本次准备。取消先保存本操作的撤销事实，再按冻结镜像、名称和 owner 收齐维护容器及 I/O。执行器恢复也重读同一操作；迟到入口通过只读操作目录读取原子替换后的撤销记录。

- 点击“检查更新”，查看变更范围、账号镜像是否变化及数据兼容结果。
- 点击“下载更新”，当前版本继续服务。下载及校验完成后，宿主保存准备回执和已校验的镜像 ID。刷新管理页或更新器重启后仍可继续。安装核对镜像身份和仍需使用的本地材料。材料失效时重新下载。
- 声明 `vibebench.project-library-prepare=1` 的控制镜像在准备阶段校验并注册项目库。进度显示“后台准备候选镜像与项目库”时，原版本继续接单。切换后调度器直接读取本次候选的冻结目录。
- 已安装更新器按同协议源码刷新流程同步 `system_update_contract.py`、`system_update_rollout.py`、`system_update_host.py`、`system_updater.py` 和受信 Compose 模板。沿本文件的固定安装根、备份、服务和存储锁要求完成刷新。重启后核对当前发行、revision、空闲门禁及状态响应中的 `staged_updates`。
- 原版与候选支持后台更新时，先按已协商能力中断持续推理，并完成中央切换所需的资源收尾。控制服务和数据验收通过后开放全局准入，再逐个更新需要重建的本机账号。SSH 节点独立更新。仍有 V2 工具回执的账号保留原 sender。首次旧保护轮沿上节的兼容边界收口。
- 账号内容兼容时，保留账号容器 ID 和环境代次。内容变化时，只有宿主确认精确归属、环境代次和实际镜像的旧环境可继续接单。冻结时的临时维护占锁沿原证明预算重取完整来源。明确等待的账号由原后台周期自动续办；来源或代次异常保留待核对状态，可按原维护入口处理。重建超时可按单项重试。原本停止、停用或关闭接单的账号保留各自设置。
- 安装确认冻结发行、清单 SHA256、当前 revision 和操作 UUID。兼容安装入口另接受排空期限，默认一分钟，可选一至一百二十分钟。
- 准备和等待阶段可以取消。进入切换后按持久操作恢复。排空超时安全恢复原版准入；不确定现场保留维护状态并显示对账原因。
- 切换期间弹窗会短暂断线并提示正在重新连接，重连后继续显示原操作。重复提交同一冻结请求返回原结果。409 表示现场已变化，需要重新查看后确认。
- 历史记录提供当前数据许可的回退目标。显式回退执行同一排空、切换及验收流程。
- 目录过期时先检查更新。已验证安装历史保留独立回退能力。

### V2 工具等待与首次安装

- 日常普通工具组保留原进程 5 分钟。进程释放前保存仍有效的回执，客户端可在工具发出后一小时内交回结果。管理页的「原进程已释放，仍可回传工具结果」表示原工具组仍可接回。
- 从 v1.51.0 首次接入时，按本文件的同协议源码刷新流程同步候选发行精确提交的 `system_update_host.py` 到固定安装根 `source/deploy/v3/system_update_host.py`，保留原文件摘要与备份。重启固定宿主后核对版本、空闲门禁和安装记录。其它同批源码刷新沿上文对应能力。
- 管理员确认安装后，配套控制与账号镜像带 `vibebench.tui-install-handoff=1` 的滚动安装按原部署、节点配置、批次、账号和代次冻结换版范围。本机及 SSH 旧环境停止接单。旧推理按原维护操作中断。账号和节点在实际活动、独占许可及归属核验后停止旧角色，即使客户端仍在运行工具也可继续换版。下载准备、普通迁移、维护和显式回退沿原许可。
- 目标绑定就绪后，同一主体、账号、会话和工具组仍可提交原有效回执。连续安装通过实际完成的相邻代次承接原回执，沿用最初的一小时时限。已消费或投递不明的回执沿原状态收口。节点离线、实际工作占用和归属核对失败沿原进度显示，恢复后可按原操作继续。

### 迁移包与废弃候选回收接入

- 固定宿主继续使用 updater v2 原状态和签名合同。按前述同协议源码刷新流程备份并替换固定根 `source/deploy/v3/` 的 `system_updater.py`、`system_update_host.py` 和 `install_system_updater.py`，以及 `source/orchestrator/` 的 `system_update_image_records.py`、`storage_backup.py`。固定包的 `SOURCE_FILES` 已登记新增依赖。以原服务和 Python 解释器用 `python3 -I` 验证固定源码导入，重启后核对原状态、空闲门禁和最近已下载候选。
- 宿主在准备前、更新收尾、失败与恢复后以及空闲巡检中，从本部署签名的历史操作回收已失效候选。控制、账号两角色独立登记写入。当前、最近两组历史、在途恢复和最新有效 `prepared` 按原安装合同保护。其它部署冲突以同 daemon 的其它 v3 受管归属为准。宿主沿用非强制 `docker image rm`，经典存储可随次回收无引用的无标签父镜像。
- 宿主和 SSH 通过 Docker 的全量容器摘要保护镜像引用，覆盖停止及 `dead` 容器。仅对 v3 受管控制端补查环境变量中的镜像选择。受管控制端仍在列表且环境无法核对时，延期该次回收。
- 新编排端使用原私有更新 socket 和 `bench/cluster-image-cache/retention.lock` 核对 SSH 节点的候选保护。读视图未就绪或旧固定宿主尚未刷新时，SSH 镜像回收延期。共享锁目录 0700、文件 0600，由固定宿主重建。备份保留原迁移证明与业务目录，跳过该运行时锁目录。
- 迁移完成或取消后，中央和本机清理固定路径的 tar、已确认的传输碎片与归档临时索引。JSON 证明、撤销墓碑、`previous-environment/` 和非终态操作保留。旧 SSH 节点待其控制镜像声明 `vibebench.migration-transfer-cleanup=1` 后由巡检自动补回收。失联与维护占用在后续周期重试。

```bash
python3 -I -c 'import sys
from pathlib import Path
source = Path(sys.argv[1]) / "source"
sys.path.insert(0, str(source / "deploy/v3"))
import system_updater, system_update_host, system_update_image_records, storage_backup
for module in (system_updater, system_update_host, system_update_image_records, storage_backup):
    assert Path(module.__file__).is_relative_to(source)
' "$V3_UPDATE_ROOT"
```

## 异常与恢复

执行器重启后读取原阶段和实际容器。切换前中断保留原版；切换后核对本次候选与原版后恢复；已经持久提交的版本完成验收及清理。更新服务通过 systemd 自动重启。

候选控制服务验收超时后，展开“操作详情与数据库快照”，分别查看网关和调度器的最后一次探测状态、已收到的 HTTP 状态码及耗时。失败回退的探测结果单独保存在同一操作下。

旧版兼容安装再次尝试时，更新器会核对上一次已恢复的宿主操作和 SSH 节点回执，再归档其已完成的节点维护记录。原节点资料、归属及仍需恢复的记录由原操作继续管理。

弹窗显示“等待恢复与对账”（`reconcile`）时，先核对 systemd 状态、当前操作、双端门禁 epoch、实际控制镜像和部署配置。通过弹窗的“恢复操作”继续同一持久操作。外部配置漂移、未知容器、外来租约和身份变化需要人工对账。门禁文件由独立服务按原操作身份管理。

清理失败显示 `succeeded_cleanup_pending`，当前版本继续服务。恢复操作可重试清理。回收保护当前组合、最近两个完整历史组合、全部容器引用及原恢复依赖。内核制品沿用已有内核生命周期管理。

弹窗显示“兼容性待核对”（版本记录中的安装按钮为“待验证兼容”）时，按具体来源证据缺口核对发布材料。管理员可在新发行补齐演练后重新检查更新。发行命令和宿主策略由固定执行器控制。

## 本地隔离验证

```bash
.venv/bin/python -m unittest discover -s deploy/flower2api -p 'test_system_*.py'
PYTHONPATH=services/orchestrator .venv/bin/python -m unittest discover -s services/orchestrator -p 'test_system_update*.py'
python3 deploy/flower2api/verify_system_update_browser.py --output .deploy/platform-online-update/browser
.venv/bin/python deploy/flower2api/verify_system_update.py --output .deploy/platform-online-update/docker \
  --gateway-binary .deploy/platform-online-update/bookworm-binaries/claude-code-gateway \
  --sender-binary .deploy/platform-online-update/bookworm-binaries/account-sender
```

迁移链路另加 `--migration-manifest <当前本地候选联合清单>`，并使用已有的 `v3-verify-native-warm-20261112` 两类真实旧镜像。该模式覆盖合成签名历史、真实旧库→候选→旧程序、v1 底座接入、双库部分迁移掉电、健康失败恢复、显式回退及后来数据保持。所有派生镜像仅供隔离验证。

Docker 验收入口依赖本机已有的 `v3-verify-kernel-online-final` 两类隔离底座及当前编译二进制。二进制需沿 `images/v3/Dockerfile` 的 Rust Bookworm 阶段及 `v3-verification` 特性构建；可从其 `verification-control` 和 `verification-account` 镜像分别提取 `/app/claude-code-gateway` 与 `/usr/local/bin/account-sender`。Bookworm 的 libc 与账号底座对应，宿主编译产物需单独核验运行兼容性。上例路径为本次验证实际导出的文件位置。

V2 日常等待用 `verify_tui_cold_history.py --tool-result-delay 43` 或 `--tool-result-delay 720`，沿仓库说明的仅回环容器和固定 CLI 挂载运行。本机与 SSH 首升用 `verify_system_update.py --tui-install <旧版验证二进制目录> <固定CLI卷>`，同时通过 `--control-base` 和 `--account-base` 指定本地 v1.51.0 的正式镜像，并通过 `--gateway-binary`、`--sender-binary` 指定目标隔离二进制。追加 `--tui-install-chain` 可在连续两次安装后回传 v1.51.0 的原工具组，再追加 `--tui-install-reuse-account` 可验证第二次只更新控制组件。测试派生镜像使用本地合成 CA 和合成签名。

验收脚本派生带专属测试标签的本地镜像，使用随机部署、独立临时数据根和合成密钥。每个实际切换及恢复结果写入脱敏报告；最后按本次标签精确清理。浏览器报告使用真实构建的系统更新弹窗和合成 API。所有场景的真实付费模型调用为零。
