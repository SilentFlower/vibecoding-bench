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

## 本轮误拦修复验证

发送器测试通过相同的账号源先声明协议 2，再分别省略协议或返回协议 1；两种情况下新聊天都能使用常规 send 单次交付。已有绑定、热续轮及工具恢复测试核对协议矛盾时的原保护。工作区测试同时覆盖坏旧条目、有效历史、私有归属与输入校验。


## 最新范围澄清与差异核对

用户最新澄清取代此前扩大范围的两条消息。本轮仅保留私有池伴随文件的坏旧历史条目兼容，以及协议 2 二次声明不一致时普通未绑定请求的兼容。共享入口的大小写放宽与文件同步、管理锁、批量遥测性能草稿精确收回。上一份精确 Git 计划已取消。本节最终结果以收敛后的源码重检为准。


### 当前范围的最终验证

当前范围依据用户最新澄清，核对开发前 `fc986626a` 与已提交 `ccbf38648638c6f2f0ffeb1e10052cea890b32fb`。

- 产品源码差异集中在 `tui_sender.rs`、`tui_workspace.rs`、`tui_workspace_launch.py` 及对应工作区测试，仅处理本 V2 池新增的历史和协议分支。
- `gateway.rs`、`account.rs`、`store/tui_session_pool.rs` 与已提交版本逐字节相同。共享入口放宽、管理锁优化和批量遥测草稿已收回。
- `native_session_candidate` 整个函数与开发前逐字节相同。提取当前原函数编译运行，17 组输入对照通过：3×3 大小写组合仅原字符串相同的三组进入候选；不同 UUID、重复头及仅头输入沿原规则。
- `pool_binding` 的原子写入、文件 fsync 和目录 fsync 区段与已提交版本逐字节相同。同值绑定跳写的快捷分支已收回。
- 已确认的合法运行 UUID、扩展字段、关闭池快速返回及精确 Git 范围修复保留。并发/RPM、容量/TTL、回执期限、身份隔离、单次交付及既有版本规则沿原合同。

| 专项 | 正常/兼容输入 | 异常/原规则 |
| --- | --- | --- |
| 池伴随文件 | 空绑定或有效当前绑定兼容坏旧条目，当前可信 ID 可用于其私有主档恢复；解绑先记住可信旧 ID | 错版本、错私有归属、非法当前 ID、坏历史容器按原规则处理。真正档案继续核对权限、工作目录与 sessionId |
| 协议 2 二次声明 | 初报 2，prepare 漏报或返回 1/3，普通未绑定请求沿原路径单次完成；null 与缺省均为无绑定 | 固定 new/continuation/recovered 遇矛盾状态时在发送前结束，原绑定保持。重复提交、重复头及旧协议 0/1 沿原规则 |

| 验证 | 实际结果 | 证据 |
| --- | --- | --- |
| `cargo test --locked --manifest-path services/gateway/Cargo.toml --no-fail-fast -- --test-threads=8` | 返回 0，792 个库单测、107 个集成测试通过，共 899 项；23 项按原夹具条件跳过。子进程重复单测输出不重复计数 | `/tmp/v2-pool-narrow-rust.log`、`/tmp/v2-pool-narrow-rust-status.json` |
| `cargo test --locked --manifest-path services/gateway/Cargo.toml --lib pool_ -- --test-threads=8` | 27 项通过；原 PostgreSQL 专项按原条件跳过 | `/tmp/v2-pool-narrow-focused.log` |
| 同一命令前缀，过滤 `upstream_session_mapping_requires_same_reserved_source` | 1 项通过，包含 10 组协议与绑定场景 | `/tmp/v2-pool-narrow-protocol.log` |
| 提取当前共享入口原函数编译，使用当前 UUID 校验函数体 | 2 项测试、17 组输入对照通过；原函数与开发前逐字节相同 | `/tmp/v2-pool-narrow-ingress.log`、`/tmp/v2-pool-narrow-ingress-status.json` |
| `PYTHONPATH=services/orchestrator:images/account python3 -m unittest discover -s images/account -p 'test_tui_*.py'` | 288 项通过 | `/tmp/v2-pool-narrow-account.log`、同名前缀 `-status.json` |
| `PYTHONPATH=services/orchestrator:deploy/flower2api /root/project/vibecoding-bench/.venv/bin/python -m unittest discover -s services/orchestrator -p 'test_tui_*.py'` | 67 项通过，含 17 项工作区专项 | `/tmp/v2-pool-narrow-orchestrator.log`、同名前缀 `-status.json` |
| `verify_tui_session_pool.py --restart-sender --uppercase-sessions`，分别指定 `--inner-cli-version 2.1.293`、`2.1.321` | 两版各返回 0：8 聊天、18 笔模型请求、4 个上游 ID。历史隔离、工具/子代理跨 TTL、反序交回、重启恢复及 4 次工具单次执行通过 | `/tmp/v2-pool-narrow-native-293.log`、`/tmp/v2-pool-narrow-native-321.log` |
| 变更范围格式、Python 语法与 diff 检查 | 两个改动 Rust 文件新增格式文本为 0；py_compile、指定范围 diff 检查通过 | `/tmp/v2-pool-narrow-format-status.json` |
| 范围及输入核对 | 三份撤回源码与原同步区段逐字节相同。Rust/运行时 174 份输入及 Python 497 份输入各自前后摘要保持一致 | `/tmp/v2-pool-narrow-scope-status.json`、`/tmp/v2-pool-narrow-sources.json`、`/tmp/v2-pool-narrow-python-sources.json` |

全仓格式命令仍报告继承差异，退出码为 1。当前两份 Rust 差异的新增格式文本为 0。两版原生验收使用本轮 Bookworm 构建，构建退出 0；报告中的网关和发送器摘要相同。

```json
{
  "rust_runtime_input_files": 174,
  "python_input_files": 497,
  "rust_runtime_manifest_sha256": "cfcf9b424a69b3d8e4b74ad1447000e1879688d27ff268efad4f18526cb3e334",
  "python_manifest_sha256": "2c2226e7e115aa3d31498d7ad6e731bb033b87294c5252fc6a9e671691aa29e9",
  "native_candidate_sha256": "ed118719063a5fe8010eb173aae5a469871195fa421a232421b5815c43e12b1b",
  "changed_source_sha256": {
    "services/gateway/src/service/tui_sender.rs": "9f0eaf834476cc1d4b44396a65e9c6eb6cab6fef15c17a4321b506fbd15cae7d",
    "services/gateway/src/service/tui_workspace.rs": "c4def77f9d6d581f8f06c3f55ba7d50e767d306390079de30232adc13206d4da",
    "services/orchestrator/tui_workspace_launch.py": "46a92a693456c3da319ef5552d7a5fdfeaddc60aecc6763536e85fc5b19be0a7",
    "services/orchestrator/test_tui_workspace_launch.py": "9774dd13778693004e641456ac151a3b9a9990f48ceb55341c8917b3ff79a4c3"
  },
  "binary_sha256": {
    "gateway": "556c089b8a9444ebcd8d8860d5cfd50f3590b2414af415af40937a8e8c4b403a",
    "sender": "566b6f861897c9522f93bd083a4b6436811389b6bce3004fc05a9c720cadab68"
  }
}
```

本轮 Check-All 按当前两项范围执行 full 重检，规划实现、实现假设、完整性与规范三维通过，剩余 CHK/FBK 为 0。既有规范已按两处新增路径同步。原 V2 池生产采样由既有发布流程承接；Git 交付按新的精确计划取得授权。


### 原窗口接手复核

最新分工由原窗口统一负责实现、审查和收尾。现有四份产品源码及对应测试差异直接复用，当前范围仍为两处 V2 池新增误拦。

交接指向的 `/tmp/v2-optional-two-changes-final.log` 在本窗口路径中未找到。实际核对采用本窗口现存的 `/tmp/v2-pool-narrow-rust.log` 与退出状态记录：Rust 792 个库单测、107 个集成测试通过，共 899 项，23 项按原条件跳过。Python 当前日志为 288 项账号测试与 67 项编排测试，共 355 项。

Rust/运行时 174 份输入和 Python 497 份输入当前摘要均与上述完整验证吻合，复用这些结果。两版 CLI 的完整链路验收和当前源码摘要对应。共享入口与开发前原函数字节一致，原文件同步与查询行为保持。当前审查继续沿既有 full 检查结论与规范同步结果。后续 Git 以本次精确计划取得授权。
