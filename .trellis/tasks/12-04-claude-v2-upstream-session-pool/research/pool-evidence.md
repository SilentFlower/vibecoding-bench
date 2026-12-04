# 上游池与原生会话隔离证据

## 代码基线

- 生产核对版本 `v1.52.1 / d1b045d5e52f9dc9158fa624fd1b5840c12131a2`。
- 实施基线 `fc986626a7d900028221c2f752a6349145ea6bcb`，本轮已 fetch 并检查相关主路径差异。
- 现有池需求见 `.trellis/tasks/archive/2026-07/07-12-account-upstream-session-pool/prd.md`，重点为 R3、R4、R6、R7a 至 R7c、R9。

## 已观察的生产代码边界

- `gateway.rs` 的 V2 池映射受 `fixture` 条件限制。
- `tui_source.py` 在 direct 模式移除 `upstream_session_protocol` 声明，并拒绝携带旧池字段的直接提交。
- `tui_workspace.rs::Binding.native_session_id` 同时参与私有存储路径；直接改成共享池 ID 会让不同聊天共用目录。
- `tui_workspace_launch.py`、`tui_cold_history.py` 和 `tui_direct.py` 联合决定历史文件的实际运行 ID。历史分支可以派生新的 UUID。
- `tui_native_drain.rs` 和 `tui_tool_receipts.py` 已具有原轮、主体、回执与恢复验证，应在原身份之上关联池绑定。
- `tui_backend_schema.rs` 为已登记且有校验和的迁移。新持久结构应作为独立追加迁移注册。

## 本地实验证据

| 证据 | 观察结果 | 范围 |
| --- | --- | --- |
| `/tmp/flower-v2-id-memory-DnA1lKJ8/cli-results.json` | 两个独立 HOME 使用相同 CLI Session ID，首次和恢复均分别保持历史 | 真实 CLI 2.1.293，本地模拟模型 |
| `/tmp/flower-v2-ttl-agent-Pow8EnGK/run-7341b806/summary.json` | 根工具等待跨池 TTL，两个子代理反序交回，恢复各自历史 | `ok=true`，固定绑定由本地夹具保存 |
| `/tmp/flower-v2-ttl-agent-Pow8EnGK/run-48a37e61/summary.json` | 子代理工具等待跨池 TTL，真实 CLI 回执进入生产 SQLite 回执校验 | `ok=true`，6 份回执，固定绑定由本地夹具保存 |
| `/tmp/flower-v2-ttl-agent-Pow8EnGK/receipt-expiry.json` | 3599 秒恢复成功，3600 和 3601 秒已到期 | 生产回执实现，独立于池 TTL |
| `/tmp/flower-v2-ttl-agent-Pow8EnGK/validation.json` | 汇总版本、实验方法、父子代理和回执结果 | 原理与回归实验的汇总 |

跨 TTL 实验将四个池成员放置于 60 分钟窗口末端，再等待约 11 秒真实过期。池原实现会重新入池，实验夹具保留初始绑定，证明正式 V2 需要持久绑定保护。正式产品路径及其他受支持 CLI 版本是本任务的实施验收内容。


## 正式实施验证

实施目录为 `/root/project/flower2api-v2-upstream-session-pool`，分支为 `feat/claude-v2-upstream-session-pool`。

- `verify_tui_session_pool.py --inner-cli-version 2.1.293 --restart-sender` 和 `--inner-cli-version 2.1.321 --restart-sender` 分别经过正式网关、Rust 发送器、Python 源、真实 CLI 与回环 HTTPS。每版 8 个聊天、18 笔模型 POST、4 个上游 ID。共享 ID 的 A/B 分别完成工具等待、子代理等待、反序交回、发送器重启与历史恢复，4 次工具各执行一次。摘要为 `native-293.json`、`native-321.json`，包含运行源码与二进制 SHA-256。
- 两个最终验收容器的 Docker `die` 事件均为 `exitCode=0`。调用命令的宿主封装记录了 143；容器内完整断言与摘要均已完成。宿主封装退出原因待核对。
- `v2_pool_postgres_atomic_capacity_and_tool_ttl --ignored` 在本任务隔离 PostgreSQL 15 实例实际执行通过。覆盖两连接并发 20 次分配、容量 4、工具跨 TTL 和账号级联删除。
- SQLite 的 `v2_pool_*` 单测覆盖 24 次并发分配、持久重启、稳定显式映射、只读查询、两种刷新策略、缩容/关闭、已消费回执清理、后台代理及迟到阶段保护。迁移测试核对 v20 升级后旧账号与待工具原轮保持。
- `PYTHONPATH=services/orchestrator:images/account python3 -m unittest discover -s images/account -p 'test_tui_*.py'`：288 项通过。
- `PYTHONPATH=services/orchestrator:deploy/flower2api /root/project/vibecoding-bench/.venv/bin/python -m unittest discover -s services/orchestrator -p 'test_tui_*.py'`：63 项通过。
- 最后一次兼容专项：`python -m unittest services.orchestrator.test_tui_workspace_launch images.account.test_tui_source images.account.test_tui_sender_launch`，49 项通过。覆盖旧控制帧的新 actor 清理、有效续轮保号、旧历史导入签名与临时权限判定的独立目录。
- 当前 `SessionDriver` 与真实 SQLite 检查点重新验证精确回执年龄：3599 秒可冷恢复；3600 秒、3601 秒为 `InputRejection`。固定发放时间用于排除采样时刻的毫秒偏差。
- `cargo test --locked --manifest-path services/gateway/Cargo.toml --no-fail-fast -- --test-threads=8`：实际 Cargo 返回 0，786 个库单测、107 个集成测试通过，23 项按各自夹具条件跳过。V2 池的 PostgreSQL 条目另行显式执行通过。
- `py_compile`、`git diff --check` 与迁移摘要核对通过。旧 20 项登记内容逐项相同，新增第 21 项 SHA-256 对应实际结构文件。

### 全仓基线边界

- 编排完整测试执行 2357 项：2344 项通过，12 项跳过，1 项失败。失败为 `test_main.ClaudeCodeVersionTests.test_capture_webui_exposes_independent_effort_selector_and_details`，断言旧抓包 CSS 文本。固定基线相同的测试、HTML、JS 和 CSS 四份原始文件重新执行，复现同一失败。当前 V2 改动范围的最后状态由上方 63 项与兼容专项覆盖。
- `cargo fmt --check` 在固定基线有 334 个差异段，当前为 321 个。逐段比较实际删除/新增文本，当前 321 段全部存在于基线；本任务新增区段的格式差异为 0。全仓格式命令仍返回 1。
- 真实生产流量、缓存命中及上线后的管理计数采样按 `../rollout.md` 由部署阶段执行。

## 本轮兼容修复验证

本轮从原功能分支的 `48386cdf84f790932cec307d5aa4663e0f410091` 接续。以下命令均在 `/root/project/flower2api-v2-upstream-session-pool` 执行。

- UUID：网关、prepare 响应与发送器共用 36 位连字符 UUID 校验，接受十六进制大小写。Rust/Python 持久记录和热续轮按 UUID 等值核对，实际 CLI 采用已有运行 ID 的原写法。原入站身份、私有目录和回执归属保持原作用域。
- 扩展字段：Rust 用扁平映射保存无关字段，Python 保留完整记录。新测试覆盖嵌套扩展的读取与写回、大写旧记录、错误版本、错误私有归属和错误绑定。
- 关闭路径：在 `pool.begin()` 和账号锁之前检查 `size<=0 && bound=None`。新测试在单连接被事务占用和数据库池已关闭时均直接返回；大写的旧工具及子代理绑定在关闭、跨 TTL 后保持原 ID。
- Git 范围：上次即时脚本的核验由 `research/scoped_git_check.py` 承接。只核对本次文件及实际 commit 文件集，逐项保护原有范围外暂存内容。无关 staged/unstaged/untracked 及后来新增的其他暂存项均可共存。Git 写入继续由精确计划确认门禁授权。

| 验证 | 实际结果 | 证据 |
| --- | --- | --- |
| Rust 完整 `cargo test --locked --manifest-path services/gateway/Cargo.toml --no-fail-fast -- --test-threads=8` | 返回 0；790 个库单测和 107 个集成测试通过，23 项按原夹具条件跳过 | `/tmp/v2-pool-repair-rust-status.json`、`/tmp/v2-pool-repair-rust-all.log` |
| 发送器旧记录大小写互换补测 `cargo test --locked --manifest-path services/gateway/Cargo.toml --lib upstream_session_mapping_requires_same_reserved_source -- --test-threads=1` | 1 项通过；协议 2 同时覆盖旧小写/新大写与旧大写/新小写，控制帧保留持久写法 | `/tmp/v2-pool-repair-sender-case.log` |
| 账号 `PYTHONPATH=services/orchestrator:images/account python3 -m unittest discover -s images/account -p 'test_tui_*.py'` | 288 项通过 | `/tmp/v2-pool-repair-account-all.log` |
| 编排 TUI `PYTHONPATH=services/orchestrator:deploy/flower2api /root/project/vibecoding-bench/.venv/bin/python -m unittest discover -s services/orchestrator -p 'test_tui_*.py'` | 65 项通过 | `/tmp/v2-pool-repair-orchestrator-tui.log` |
| 兼容专项 `python -m unittest services.orchestrator.test_tui_workspace_launch images.account.test_tui_source images.account.test_tui_sender_launch` | 51 项通过，包含在上述覆盖中 | `/tmp/v2-pool-repair-python-focused.log` |
| 独立临时 Git 仓库 `python3 -m unittest discover -s .trellis/tasks/12-04-claude-v2-upstream-session-pool/research -p 'test_scoped_git_check.py'` | 4 项通过；覆盖共存、后来新增暂存、实际提交越界及原暂存内容保护 | `/tmp/v2-pool-repair-git-tests.log` |
| 真实 CLI 2.1.293、2.1.321，`verify_tui_session_pool.py --restart-sender --uppercase-sessions` | 每版 8 个聊天、18 笔模型请求、4 个上游 ID；工具和子代理分别跨 TTL、反序交回、发送器重启、独立历史及 4 次工具单次执行均通过 | `repair-native-293.json`、`repair-native-321.json` |

两份原生报告中的 Python 源码摘要与最终源码一致，网关/发送器摘要与实际 Bookworm 验收二进制一致。Rust 完整测试之后只补充发送器测试并调整测试导入格式，相关补测通过。

两版最终容器的 Docker `die` 事件均为 `exitCode=0`。原窗口存在其他任务工作区改动时，使用同一只读核验工具检查本任务 PRD 的指定范围返回 `verified=true`。

`py_compile` 与指定范围 `git diff --check` 通过。全仓 Rust 格式命令仍返回 1；相对功能分支原状态的 321 个继承差异，本轮新增差异为 0。原编排全仓 CSS 失败的独立复现见上节，本轮 TUI 回归为 65 项通过。原 PostgreSQL SQL、迁移与绑定作用域保持原合同，复用上节隔离 PostgreSQL 的原子分配验收；关闭快速返回在数据库操作之前生效。
