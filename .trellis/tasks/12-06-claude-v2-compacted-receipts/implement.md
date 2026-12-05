# 实施计划

- [x] 在独立工作区核对 `flower2api` 基线。用合成账号和双检查点回放压缩摘要、两个不同图片结果和末尾系统消息，验证修复前的准备错误和公开 422。
- [x] 在 `images/account/tui_session.py` 复用 `tui_reconnect.py` 和 `tui_messages.py` 的归属查询、修订及声明核验。让已核验且前缀改写的回执走既有 `tool_history_changed`。复查 `services/gateway/src/service/gateway.rs` 对该原因、声明不符、原轮退出和重读的路径。
- [x] 复用账号发送器生命周期处理同一旧进程的收口。核对普通分支、单物理位、进程退出及准备取消。旧回执停放使用现有协调锁及修订条件更新。
- [x] 在 `images/account/test_tui_continuation.py` 补充回归。使用 `PYTHONPATH=images/account:services/orchestrator python3 -m unittest discover -s images/account -p 'test_tui*.py'`。
- [x] 在 `services/gateway` 使用 `python3 tests/native_rate_limit_fixture.py --v2-receipt-race`、`--v2`、`--v2-binding` 提供真实测试所需的回环账号发送器。三组依次验证并发认领、账号停接和换代承接。
- [x] 使用 `deploy/flower2api/verify_tui_cold_history.py --compacted-receipts sse|json` 验证完整 Messages 入口。核对模型实收、并发重发、旧 CLI 退出和新轮下一组工具回执。测试凭据与内容均为合成材料。
- [x] 核对相关规范和 `git diff --check`。版本回退以独立分支的基线提交为准，旧回执和执行记录沿原结构读取。

## 实际验证

- 代码工作区 `/root/project/flower2api-claude-v2-compacted-receipts`，分支 `fix/claude-v2-compacted-receipts`，已核对远端基线 `d12d68101d1ebaeb5a8847f796a3c646d796b3ef`。计划和任务状态存在当前 Trellis 工作区。
- 使用上述基线构建同一套网关和账号发送器。在 Docker 断网容器使用固定内层 Claude Code 2.1.321 和合成外层 2.1.293 Messages 请求。基线发送器在原 CLI 尚驻留时以 422 拒绝压缩回执。压缩回执带来的模型请求数为零。 [公开基线](/var/tmp/flower-claude-422.mzlDCryR/public-baseline.log)
- 候选公开 SSE 和 JSON 均为 200。两个并发相同回执返回相同响应，实际模型仅收到一次压缩续轮。出站保留摘要、两张内容不同的图片、原工具 ID 和末尾系统行。旧 CLI 的进程退出已确认，新轮的下一条 Read 回填得到最终文本。负例的错主体和改参数请求均未投模型。 [SSE](/var/tmp/flower-claude-422.mzlDCryR/public-sse.log) · [JSON](/var/tmp/flower-claude-422.mzlDCryR/public-json.log)
- 发送器 TUI 单测 292 项通过，覆盖原样命中、准备取消后冷恢复、重复归属识别和原轮仍被认领时的保护。三项 Rust 回环均通过。 [Python](/var/tmp/flower-claude-422.mzlDCryR/python-full.log) · [并发](/var/tmp/flower-claude-422.mzlDCryR/rust-receipt-race.log) · [账号切换](/var/tmp/flower-claude-422.mzlDCryR/rust-account-failover.log) · [换代](/var/tmp/flower-claude-422.mzlDCryR/rust-binding.log)
- `cargo test --locked --offline -j 4` 通过。Rust 常规测试共 905 项通过、24 项按原测试属性跳过。 `git apply --cached --check` 在临时索引验证补丁可直接应用到远端更新后的 `flower2api` 提交 `7845455e5a9724ee867617fd6e60894bd75dde00`。 [Rust](/var/tmp/flower-claude-422.mzlDCryR/rust-full.log)
