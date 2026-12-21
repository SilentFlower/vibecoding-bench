# 实施计划

- [x] 在 `/root/project/flower2api-claude-v2-compacted-receipts` 的 `fix/claude-v2-compacted-receipts` 上固定基线 `8a352ff8`。用同一公开回放和基线发送器复现双图 422。
- [x] 改造 `images/account/tui_session.py` 的安装回执查找、条件迁移和压缩历史恢复。复用原账号检查点和发送许可。核对相同修订转交后重试及新工具组的绑定。
- [x] 在 `images/account/test_tui_continuation.py` 覆盖压缩前缀、同代其他检查点、歧义、迁移后重试、取消、发送前中断及原工具调用参数不符。发送器全量 TUI 单测通过。
- [x] 扩展 `deploy/flower2api/verify_tui_cold_history.py --compacted-install-handoff sse|json`。在工具返回前插入发送器安装交接。断网 Docker 使用同一套实际网关、发送器和固定官方 CLI。
- [x] 重跑同代压缩和原样安装交接。执行 `git diff --check`。上线后的原窗口验收沿发布流程。
- [x] 复用进程压力回收和冷回执续接，保留等待父轮的原派工身份。覆盖单物理位、并行子代理、取消、真实退出及容量失败状态。
- [x] 投影普通 Messages 文档并筛选可执行工具目录。沿公开准备、固定 CLI 与隔离模型核对附件顺序、回执原 ID、热轮、进程回收和已支持的独立 WebSearch。
- [x] 重新验证换代压缩 SSE／JSON、账号 TUI 全量测试、Rust 网关和发送器回归。

## 实际验证

- 候选公开 SSE 和 JSON 的初次回执及并发同形重发均返回 200。新代模型实收完整压缩请求、两张不同图片、原工具 ID 和末尾系统消息。旧修订恰消费一次。已交付下一组工具后重发上一回执返回 409，模型零新增。旧 CLI 退出。下一组工具结果由新代接续，公开返回 200。两组含不同令牌、不同会话和改参数的拒绝对照，模型均零新增。 [SSE](/var/tmp/flower-claude-422.mzlDCryR/install-candidate-sse.log) · [JSON](/var/tmp/flower-claude-422.mzlDCryR/install-candidate-json.log)
- 同一夹具以基线账号源码运行时，压缩回执返回 422，模型只有最初的工具请求。候选的同代压缩对照保持 200。原 `--install-handoff` 夹具由基线发送器写原记录、候选接回，原样回执及重发均为 200。 [基线 422](/var/tmp/flower-claude-422.mzlDCryR/install-baseline-regression.log) · [同代](/var/tmp/flower-claude-422.mzlDCryR/install-regression-same-generation.log) · [原样安装](/var/tmp/flower-claude-422.mzlDCryR/install-original-control-v2.log)
- `PYTHONPATH=images/account:services/orchestrator python3 -B -m unittest discover -s images/account -p 'test_tui*.py'` 共 294 项通过。关键单测使用共享 SQLite 模拟两代账号，核对迁移后取消、发送前中断、歧义拒绝和旧持久记录。回放使用已构建的 `d12d6810` 网关及账号 Rust 发送器。相关 Rust 源码与依赖锁经 Git 核对，构建和全量测试证据可复用。 [Python](/var/tmp/flower-claude-422.mzlDCryR/install-python-full.log) · [Rust 基线](/var/tmp/flower-claude-422.mzlDCryR/rust-full.log)

- 追加范围后的账号 TUI 单测共 296 项通过。原修订容量停放后，取消及两条子代理的有序接续经过单测。基线公开请求的两条子轮均快速返回 422，候选在真实单进程额度下等原父轮退出后返回两个 200，父轮提交原组后返回 200，模型共收四笔。较短的 10 秒网关预算下保留原进程，子请求约 9 秒返回 `503 tui_subagent_capacity` 与 `Retry-After: 1`，模型零新增。 [单进程](/var/tmp/flower-claude-422.mzlDCryR/magpie-sync-capacity-final.log) · [满载 503](/var/tmp/flower-claude-422.mzlDCryR/magpie-capacity-timeout-final.log) · [基线 422](/var/tmp/flower-claude-422.mzlDCryR/magpie-baseline-sync-capacity.log) · [Python](/var/tmp/flower-claude-422.mzlDCryR/magpie-python-final.log)
- 普通文档续问、原进程及重启后回填均为 200。隔离模型实收有序文档文字和附件提示、原工具调用与结果。可选供应商声明和远程 MCP 配置均从出站移除。两轮真实 CLI 的独立 WebSearch 保持 200 和一次实际搜索。 [热轮](/var/tmp/flower-claude-422.mzlDCryR/magpie-ordinary-live.log) · [重启回填](/var/tmp/flower-claude-422.mzlDCryR/magpie-ordinary-restart.log) · [WebSearch](/var/tmp/flower-claude-422.mzlDCryR/magpie-websearch-final.log)
- 重新构建网关和发送器后，换代双图 SSE、JSON 及同代 SSE 均返回 200 并共享在途投递。新代处理下一组工具结果时继续为 200。 [换代 SSE](/var/tmp/flower-claude-422.mzlDCryR/magpie-install-sse.log) · [换代 JSON](/var/tmp/flower-claude-422.mzlDCryR/magpie-install-json.log) · [同代 SSE](/var/tmp/flower-claude-422.mzlDCryR/magpie-same-generation-sse.log)
- `cargo test --locked --offline` 共 905 项通过、24 项按既有条件忽略。Rust 修改行通过格式核对，`git diff --check` 通过。全仓 `cargo fmt --check` 报告基线遗留格式差异。 [Rust](/var/tmp/flower-claude-422.mzlDCryR/magpie-rust-full.log)
