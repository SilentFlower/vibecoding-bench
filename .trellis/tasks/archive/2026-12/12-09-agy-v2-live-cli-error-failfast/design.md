# 设计：AGY V2 实时识别 CLI 执行错误

## 边界

只改 1.5.20 V2 内核候选（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`）的 `interactive.py`、`token_relay.py`，网关只扩一个受控诊断码。监督器失败收口、网关 `upstream_error` 投影、续轮恢复、回执防重全部沿用现有路径。原生进程启动参数、出站链路不变。

## 数据流

```
ask()/resume_tools()
  ├─ error_cursor = _log_cursor(...)          # 原有，可能为 None
  ├─ watch = _ExecutorWatch(home, projection, error_cursor, relay)
  └─ _wait(...)
       loop:
         terminal.advance()                   # PTY；Error ID → has_error_card
         _answer(...)                         # 原有：完成档案、ERROR_MESSAGE → agy_tui_native_error
         if answer: return                    # 正常出字优先
         if has_error_card: _model_input_error(projection, watch.cursor)   # 去掉 owner 门槛（B2）
         watch.check(now, progressed)         # 新增；到期则 diagnostic 写受控码并 raise agy_tui_native_error
```

失败后照旧：`ask`/`resume_tools` 的 `except` 调 `diagnostic.failure(error, cursor)`（`error_code` 已写入时直接返回），监督器 `actor.close()`、判定恢复资格、发 `error` 终态和 `upstream_error`。

## 日志行分类（单一来源）

把 `AttemptDiagnostics.failure()` 里的正则拆成模块函数 `_executor_line(line) -> (kind, facts) | None`，`failure()` 与实时检测共用：

| 行 | kind | facts |
| --- | --- | --- |
| `run.go ... Run: attempt N failed (transport error (ResourceExhausted, HTTP 429) ...), retrying in` | `retrying` | `provider_rate_limit` / 429（原有） |
| `errorreport.go ... agent executor error: generating and executing: ` + `context canceled` | `ignored` | — |
| 同上 + `model output error:` | `ignored` | —（档案路径收口） |
| 同上 + `Error 400 ... Status: INVALID_ARGUMENT\|FAILED_PRECONDITION\|OUT_OF_RANGE` | `model_input` | `provider_rejected_input` / 400 |
| 同上 + `Error NNN ... Status: X`，或 1.5.20 实际写出的 `transport error (<状态名>, HTTP NNN): ...`（`PROVIDER_FAILURES` 匹配） | `terminal` | 原有 provider 码与状态 |
| 同上 + `Post "https://(daily-)?cloudcode-pa...": <标记>` | `terminal` | 原有传输码（`oauth_token_expired`、DNS、TLS、代理、连接、IO 超时） |
| 同上 + 其他（含 `oauth2: "invalid_grant"`、`oauth2: cannot fetch token`） | `terminal` | `{}`，兜底码在失败时补 `cli_execution_error`（B3） |

`failure()` 行为保持：倒序扫描，取第一条能给出 facts 的行；新增的兜底只发生在实时检测路径（超时后的诊断仍按原规则，避免改变历史口径）。

relay 归因：执行器终态行含 `oauth2:`（覆盖 `token expired`、`invalid_grant`、`cannot fetch token`），且 `relay.refused_since(watch.started)` 为真时，码改为 `managed_credential_unavailable`，不带 `provider_http_status`。`failure()` 增加关键字参数 `relay_refused=False` 以便超时路径同样归因。

## `_ExecutorWatch`

模块内小类，每次 `ask`/`resume_tools` 新建，以 `_wait(..., watch=)` 关键字参数传入；未传入时（既有单测直接调用 `_wait`）不做实时检测。`Conversation` 另保存 `relay` 供归因。

- 字段：`home`、`old_ids`（提交时可见的 `Error ID:` 行，自己从 projection 取，不依赖 cursor）、`known`（提交时已有的 `cli-*.log` 文件名集合）、`file`（`(path, dev, ino)` 或空）、`offset`、`partial`、`pending`（`(kind, facts, seen_at)` 或空）、`started`（单调时刻）、`relay`、`next_poll`。
- 绑定：cursor 非空时绑定 cursor 文件与 offset。为空时每次轮询找最新的 `cli-*.log`，只接受不在 `known` 中的新文件，从 0 读（B2）。坐标文件之后又出现不在 `known` 中的更新文件（同 HOME 新进程）时切到新文件从 0 读。绑定后对外提供与 `_log_cursor` 相同形状的元组（`old_ids` 用自己的），供 `_model_input_error` 和失败后的 `failure()` 使用，并回写 `Conversation.error_cursor`。
- 读取：`O_NOFOLLOW|O_NONBLOCK`，核对设备与 inode；每次至多读 1 MiB，只处理以换行结束的完整行，残行留到下次（上限 64 KiB，超出截断丢弃）。文件被截短、inode 变化或读失败时放弃本轮检测（退回超时行为）。
- 节奏：`LIVE_ERROR_POLL_SECONDS = 0.5`；`has_error_card` 由假变真时立即读一次。
- 判定：
  - `terminal`：PTY 已出现新 `Error ID`（不在 `old_ids`）且后接 `[边框, '>', 边框]` 编辑区 → 立即失败；否则记 `pending`，`EXECUTOR_SETTLE_SECONDS = 3` 内无新输出则失败。宽限到期时终端仍显示生成中的取消提示（`TextProjection.busy()`），最多再等到 `EXECUTOR_BUSY_SECONDS = 30`。
  - `model_input`：记 `pending`，宽限内由 `_wait` 的 `_model_input_error` 抛 `ModelInputError`（B1）；到期未见卡片 → 按执行器错误失败，facts 为 `provider_rejected_input`/400（`upstream_error()` 对 400 不投影，公开状态沿通用错误）。
  - `pending` 期间 `_wait` 投影了新正文或工具起始（`progressed`）→ 清除 `pending`，视为 CLI 已继续。
  - 失败时：`diagnostic.facts.update(facts or {'error_code': 'cli_execution_error'})`（已有 `error_code` 不覆盖），然后 `raise InputError('agy_tui_native_error')`。
- 通用错误卡识别复用 `_model_input_error` 的行扫描写法，前缀放宽为 `⚠ agent executor error:`，只判断“新 Error ID + 回到编辑区”，不做文字比对。

## `TokenRelay`

- `self.refused_at`（初值 `None`）；`_TokenRequest.do_POST` 在快照不足分支写入 `time.monotonic()`。
- `refused_since(moment) -> bool`。一个监督器只服务一个账号，拒绝原因（网关未送来可用凭据）对该账号全部进程成立，因此不需要按进程归属。

## 网关

- `diagnostics/agy.rs` 白名单加 `managed_credential_unavailable`（无状态码），补单测。
- `RequestDiagnostics.vue` 文案：`managed_credential_unavailable: '网关尚未送来可用的访问凭据'`。

## 兼容与行为变化

- 原超时（取消态）不投影 `upstream_error`；改为快速失败（错误态）后，日志核验的 401/403/429/5xx 会经现有映射返回供应商错误，429 触发额度刷新。这与会话档案已能识别 `ERROR_MESSAGE` 时的现行行为一致。
- 工具续轮：监督器在 `except` 里先关闭 actor，`recoverable_tool` 判定（结果已送达、进程已退出、非输入拒绝）与超时失败相同，恢复路径不变。
- 旧网关只认识白名单内的码，`managed_credential_unavailable` 在旧网关上丢弃码但请求照常失败。

## 风险

- 真实 CLI 的终态行是否总在放弃本轮后写出、写出后是否还会自动继续：用宽限和“新输出即撤销”兜底，并在离线回环逐项实测（401、503 终态、429 一次后成功、relay 拒绝、慢模型）。
- 与进行中任务 `12-08-agy-v2-session-error-hardening` 同改 `interactive.py`、`tui_supervisor.py` 和登记包：开工前 rebase，登记包最后统一重算。

## 回滚

单提交回退即可：内核候选、登记摘要、网关白名单一起回退；网关白名单单独保留也无害。
