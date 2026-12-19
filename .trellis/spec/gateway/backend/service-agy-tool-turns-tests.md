---
applies_to: [services/gateway/src/service/gemini.rs, services/gateway/src/service/gemini/**]
triggers: [反重力工具续轮测试]
---

# 反重力工具续轮与开流失败边界（示例与测试）

## Scenario: 反重力工具续轮与开流失败边界（示例与测试）

> 承接 [service-agy-tool-turns-core.md](./service-agy-tool-turns-core.md#scenario-反重力工具续轮与开流失败边界)。

### 5. Scenarios and Examples

- 正常领取优先收到匹配结果后直接收口。原轮先确认退出且未领取结果时，同一回填从历史生成一次。客户端在实际生成预算内可重读该成功响应。回执持久保留原状态及恢复额度。
- 完整 `Read` 回填之后追加「查看最新代码后继续。」沿原进程续答。把文字插入尚未齐全的回填结果之间时，按原批次的回填顺序校验拒绝热续。
- 原工具轮的 HTTP 已结束且账本仍等待发送器收口时，回填读取同一作业的关闭证据。完成后用原回执派发纯回填。只观察到连接结束时，继续按原作业的送达保护核对。
- 文本续问的首次 HTTP 返回 `first_output_timeout` 时，旧流仍可处于 `pending`。重试依据已到期的首输出截止等待结算，随后用同一历史前缀认领后继执行。
- 连接断开只表示传输状态未知。收到匹配的 `history_closed` 后才具备历史接续的退出依据。网关重启会丢失进程内的待续轮归属。
- 已停放冷回填经历 120 秒首输出超时后，当前会话带完整工具组和「继续」可以走独立历史。以前的工具由原回执持有，历史只导入已经提供的结果。将回填发到其它公开会话，或提交不完整的当前工具组，沿原归属和输入校验拒绝。
- 末尾连续用户行整体核对。发送副本按原顺序合并相邻普通用户行，保留工具结果分组，按合并后的实际位置定位系统提醒。验证文字或图片后另起一条空白或提醒、原样回贴历史的下一问，以及开头空白后的系统提醒位置。普通非工具会话可以由独立提醒唤醒。
- V2 Messages 的首次生成、热回填、冷续、重试与后继问答共用 `merge_messages_user_rows`。原回执保持客户端历史。用户在回填时拆合旧行，可按同一调用 ID 和原有普通分片顺序接回原进程。模型行、工具结果组及分片顺序必须保持。用 `tui_messages_regrouped_user_rows_keep_the_active_tool` 和真实发送器回环核对热控制返回 200、原调用只回填一次以及下一问。
- 主轮并行调用 `WebFetch` 和 `Bash` 时，同一公开会话发送单轮网页处理请求。压缩主轮与子代理轮可用同一基础公开键识别无代理标识的侧路。侧路完成后，主轮以原调用 ID 提交完整结果。多 worker 账号可在原进程接续，单 worker 账号停放后可从历史接续。标成 `side_reply` 的真实工具回填仍按原批次校验。
- 并行两工具的首块已开始时，完成批次用原索引补 `input_json_delta` 和 `content_block_stop`，再依原序交付第二块。收到开始帧的客户端等待工具块结束后再提交结果。
- 并行 Read 的结果已经送达时，客户端先接收 `ping`，随后接收实际续答。若原续答的提交状态未知，在原会话携带已核验的原结果并追加「继续」，以独立回执发起新一轮。接回原轮时核对原 ID 和原结果正文。替换结果值会使精确接续证明失效。

### 6. Tests Required

- `verify_agy_native_loopback.py --continuation-modes` 核对 1.5.20 V1 四条接续路径、配置冻结、错误会话与签名拒绝、正文重读、缓存前缀及首帧前后错误。`--messages-search` 核对 V1 历史偏好下的 WebSearch 回调与 Read 截断前缀。`--tui-search` 核对 V2 独立及关联搜索、原生来源、域名过滤、同文重读和取消收口。
- `usage_prefix_retains_http_error_until_the_first_deliverable_frame` 核对首帧之前的错误、开流后 SSE 终态和缓存用量保留。`history_closure_requires_the_original_worker_and_request` 核对回执归属和缺失证明。
- `replay_is_closing_at_deadline_or_after_explicit_mark` 与 `delivered_first_output_deadline_caps_long_stream_and_allows_live_output` 核对两类截止、交付后重置、首帧清空及取消收口。`first_output_timeout_retries_wait_for_receipt_settlement` 核对三个同文入口先等终态，再领取发送权，覆盖已撤回分支和等待到期零派发。
- `agy_messages_side_query_class_removes_session_binding` 核对显式侧路、重复头、子代理和真实工具回填。`messages_side_query_preserves_the_active_tool_turn` 核对压缩及子代理作用域、新子代理首轮、协议和请求形状边界、普通 `Claim` 关闭及原回执认领。`messages_side_query_waits_only_for_unconsumed_parked_tools` 核对可信停放、到期、本地历史认领及退回、共享账本领用和续轮完成后退场。`tui_webfetch_parks_with_the_supervisors_offer` 核对停放许可及并行工具批次。
- `messages_tool_start_precedes_the_confirmed_batch` 核对首帧、合并前缀、原索引和其他响应格式。`messages_open_tool_requires_a_confirmed_batch` 核对已开始工具收到错误或提前结束时的 SSE 终态。
- `verify_agy_native_loopback.py --tool-receipts` 以两笔重叠的 1.5.20 V1 调用验证帧归属，并重放一笔侧调用的空会话。核对真实 EOF 失败的 16 次重试、一次历史恢复、V1 恢复用尽的 400、跨重启回执、维护收口恢复与成功记录存储异常。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery` 同时核对完整文本失配分叉、主子会话隔离、热续轮进程异常与维护取消。原作业收口后两个同文请求立即共享一次历史派发，回复不含中断片段，原 MCP 结果只送达一次；维护场景先重启网关再重试。恢复成功后再次重启，原样重发返回 410。同场景按线上顺序回放子代理、无计费标记的额度探测、主窗口工具轮（回填的 `tool_use` 带客户端补全的默认参数 `replace_all=false`）及断流后的「继续」，全程零 409，原工具只送达一次。
- `agy_tui_stream_budget_requires_v2_streaming_and_declared_capability` 核对长流预算的三个条件，`test_tui_stream_binding_requires_image_label_and_registered_kernel` 核对编排绑定，`agy_v2_keepalive_preserves_message_boundaries_and_ping_interval` 核对保活节奏。账号镜像声明长流时 `--tool-history-timeout-recovery` 追加首帧后静默 250 秒的场景，断言完整结束、保活注释不少于 6 条且 `ping` 不少于 3 个。
- `--text-timeout-recovery` 核对超时后原样重试在独立工作区生成一次，再次重试重读该回复；原会话发「继续」仍可恢复。`tui_uncertain_tool_receipt_requires_original_results_until_source_closed` 核对原提交待收口时保护原回填，以及已确认收口后用改写的完整历史分叉。文本历史单测核对回收、失败后的后继认领与并发共享。
- `--continuation-modes` 同时核对 Gemini Claim 占位签名。`--tool-deadlines` 核对长工具等待和已回收响应的 410。`agy_sender_test` 核对旧配置仍可读状态，且新请求在派发前返回退役错误。
- `client_filled_default_args_keep_the_id_batch_identity` 核对带 ID 批次的身份不含参数、改名仍失配、缺 ID 时仍按参数区分；`tui_hot_claim_restores_the_native_args_for_client_filled_defaults` 核对补全 `replace_all=false` 的回填认领原工具轮：未声明能力的内核收到原参数，声明 `native_tui_tool_client_args` 的内核收到客户端表示。`legacy_receipt_identity_survives_the_upgrade` 核对旧身份回执严格命中、同作用域沿旧身份分支、作用域变化时独立生成。`test_agy_artifact` 的停放用例核对补全参数的冷回填按原 ID 与名称接受、改名调用返回 `gemini_pending_call_mismatch`。`compacted_history_keeps_an_interrupted_foreign_tool_pair_as_history` 核对压缩后带旧工具对的追问和纯回填都独立生成、原回执不变，原样历史跨会话及跨令牌仍返回 `AGY_TOOL_RESULT_MISMATCH`。`agy_compaction_changes_only_the_verified_history_binding` 核对删除计费标记的主窗口沿用公开会话键，只有额度探测形态派生执行键。
- `tui_tool_history_conflicts_resend_only_before_submission` 通过回环发送器核对两个公开协议的旧热状态失配、客户端历史原值、已提交时的防重及原厂工具对账错误的公开状态。
- `tui_tool_delivery_requires_the_original_environment_and_revision` 核对送达归属。`messages_progress_opens_sse_without_a_model_output` 校验 `ping` 和真实 SSE 终态。`delivered_tool_replay_remains_retryable_during_expired_generation_settlement` 区分在收口的 503 与成功缓存过期的 410。固定 V2 回环跨过 120 秒验证送达后的响应继续，再以总期限对照验证退出证明、一次历史恢复、新工具及重复回填。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery` 验证新工具声明、双名额文本独立执行、满额等待、旧账号停接和准备失败。核对同文的一次主派发、可选搜索的零派发、备用账号的新工具单次送达和未获准时的零派发。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery --capture-off` 使用固定 CLI 真实 PTY 和合成工具边界，经真实网关、发送器与 SQLite 验证 503、旧 `active` 和失败回执、同窗口并发防重、网关重启后读回依据和新工具回填。
- `tui_uncertain_tool_followup_distinguishes_turn_context_from_user_input` 核对热续和冷恢复在途重读、送达未知、当轮补充变化、同条或跨条追加、改写旧结果与清空内存回执。用 `verify_agy_gemini.py` 验证两项 Read 回填后的 409、流式与非流式并发续答和原回执防重。`test_tui_releases_failed_session_and_keeps_submitted_prompt_guard` 核对原进程冻结代次、换代后停放历史、结果只读导入，以及恢复后重启、相同文字的新问题和下一次工具回填。
- `tui_verified_followup_deduplicates_only_ignored_options` 和 `tui_followup_replays_before_scheduling_and_retains_the_selected_owner` 覆盖原账号及备用账号、准备撤销、晚到的父回执、重启和账号权限。`messages_history_followup_keeps_the_question_before_trailing_metadata` 覆盖尾随提醒和回贴历史。`agy_tool_input_upgrade_preserves_old_owners_and_expires_with_parent` 覆盖旧程序写入及过期。SQLite 与 PostgreSQL 的 `receipt_claim_and_recovery_are_atomic` 核对跨策略并发唯一赢家及撤回后的原尝试。
- `tui_closed_tool_and_successful_text_retries_share_the_original_submission` 核对五项纯回填按原作用域接续、九笔重发共享一次派发、异会话拒绝、成功文字回复重读，以及缓存到期后的 409。
- `client_extension_followup_survives_restart_and_reassignment` 核对换号、重启及响应收口顺序。用 `verify_agy_gemini.py` 验证同一工具历史的并发导入、409 后的独立追问与项目规则变化。保留令牌提示时，依次提交 100、200、100 应有两次派发和一次重读，原工具只交付一次。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery --capture-off` 同时校验长历史的模型首包、Read 回填带文字时的原进程交付，以及同正文重发的一次送达。

