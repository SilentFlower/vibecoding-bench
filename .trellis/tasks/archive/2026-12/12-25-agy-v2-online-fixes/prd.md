# agy-v2-online-fixes

## Goal

一次性修复 AGY V2 线上巡检实锤的三个高影响问题，消除大上下文无谓缓存重建与后台周期报错：

1. **Bug #1（P1）**：消除 `edited_history / call_args` 误判（上线 21h 发生 41 笔、重灌 1,460 万 tokens），当客户端按自身工具 schema 剥离模型多输出的未声明额外参数或 `null` 可选参数（并可能同时补齐默认参数）时，热续轮与停放恢复正常命中 `claim`、保持缓存连续，同时继续严格拦截对业务参数值的篡改及对已声明必填/非空业务参数的删改。
2. **Bug #2（P1）**：消除未识别的无工具带历史侧路请求污染 `inherit_mcp=True` 主会话检查点（线上 4/4 = 100% 导致下一主轮 `agy_tui_history_mismatch` 与双重缓存丢失），确保主带工具会话不受污染、热命中缓存，同时无工具子流自身后续多轮仍可在隔离工作区正常命中缓存。
3. **Bug #3（P2）**：消除 `us` 编排器每周期清理 AGY 请求快照时因扫描远端节点环境稳定报错 `failed=4`。

## Scope & Non-Goals

- **本轮纳入**：AGY V2 网关工具续轮参数核对与脱敏诊断、AGY V2 内核监督器工具参数核对与无工具带历史隔离工作区、编排器 AGY 快照清理的本机归属与节点栅栏过滤，以及对应的 AGY 1.6.1-v2 内核登记包确定性重建与摘要更新。
- **明确不做**：不改动发往客户端的原始模型 `tool_use.input` 内容；不新增客户端硬编码提示词模板拦截；不放宽对业务参数值篡改的 `history_fork` 约束；不处理账号 27 历史残留 `disable_reason` 数据库脏数据。

## Acceptance Criteria

1. 网关 + V2 内核双端在同 `id`/`name`/`prefix`/`call_signature` 下，客户端剥离工具 schema 未声明额外键或 `null` 键（含同时补齐默认键）时，Turn N+1 热续轮、停放恢复与 Turn N+2 续轮均命中原工具轮/原会话且不触发 `history_fork`；客户端改写共有业务参数值或删除已声明非空业务键时，仍必须拒绝热续并触发 `history_fork`，且诊断记录脱敏 `call_args_diff` 分类、绝不泄露键名或值。
2. 滚动升级窗口内，网关面对未声明新能力位的旧版 V2 内核保持原有严格 `json_matches(..., allow_added=true)` 行为，不向旧内核发送会导致 `gemini_pending_call_mismatch` 的剥离参数。
3. `inherit_mcp=True` 就绪（或在途带工具）的主会话下，收到带历史且无工具声明的 Messages 请求时，自动迁移至按分叉点确定性派生的隔离无工具工作区并执行原会话防重核对；随后主带工具会话下一轮直连原工作区不报 `agy_tui_history_mismatch`，且该无工具子流的第 2 轮可经 `history-workspaces` 路由回接原隔离工作区继续命中缓存；后续主历史推进后新到达的无工具侧路不与旧无工具工作区冲突。
4. `cleanup_environment_steps` 在存在远端节点或节点栅栏隔离的 AGY 环境时静默跳过，本机 AGY 环境仍正常按 7 天保留期清理，每周期 `failed` 归零。
5. 涉及内核改动后执行两次确定性重建 `agy_artifact.py prepare-registration` 摘要完全一致，更新 `services/orchestrator/agy_kernel_release.py` 及相关测试并全部在宿主机通过。
