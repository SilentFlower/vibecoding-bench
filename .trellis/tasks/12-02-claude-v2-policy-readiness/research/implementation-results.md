# Claude V2 修复实现交付

当前有效交付源码：`/root/project/vibecoding-bench-policy-recovery-20261202`。22 文件已按原冻结补丁 SHA 精确恢复，恢复后的证据和验收二进制见文末。下述 `.deploy` 路径记录清理前的执行来源。

## 结论与归属

本窗口的策略就绪、回调失联和连续断流修复完成。独立源码已通过 Check-All，规范同步结果为 `written`。组合检出 `.deploy/v2-first-output-overhead-20261202/composed` 的整合验收、Git 交付和正式发布由监督窗口统一串联。

- 监督会话：`01a2360a-ac0b-7db2-94c0-e61b0af9b706`。
- 原源码（清理前）：`/root/project/vibecoding-bench/.deploy/v2-policy-readiness-20261202/source`。
- 分支：`fix/claude-v2-policy-readiness`。
- 基线：`a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`，v1.50.13。
- 精确交付：19 个业务/测试文件及 3 个规范文件。任务材料另由当前任务统一归档。
- 隔离克隆的 `origin` 指向本机既有发布检出 `.deploy/v2-runtime-performance-20261202/source`。统一 Git 交付应由监督窗口按项目真实远端处理。

## 精确源码与补丁

固定补丁：`.deploy/v2-policy-readiness-20261202/observe-live/implementation.patch`。
逐文件 SHA-256：同目录 `implementation-manifest.json`。
补丁 SHA-256：`34d1add8d671e2d9790923b7f7c8030ebe2ef18a5a009428bd225ea95d955131`。
已在实际 v1.50.13 干净代码基线上执行 `git apply --check`，结果通过。

```text
.trellis/spec/gateway/backend/service-architecture.md
.trellis/spec/gateway/backend/settings-database.md
.trellis/spec/orchestrator/backend/account-runtime-v3.md
deploy/flower2api/verify_tui_cold_history.py
deploy/flower2api/verify_tui_installed_direct_stock.py
deploy/flower2api/verify_tui_startup_policy.py
images/account/test_tui_control.py
images/account/test_tui_recovery_attempts.py
images/account/test_tui_source.py
images/account/test_tui_startup.py
images/account/test_tui_startup_https.py
images/account/tui-direct-mod/hooks/engine.js
images/account/tui-mod/hooks/session.js
images/account/tui-mod/hooks/startup-https.cjs
images/account/tui_reconnect.py
images/account/tui_session.py
images/account/tui_source.py
services/gateway/src/service/diagnostics.rs
services/gateway/src/service/gateway.rs
services/gateway/src/service/runtime_transport.rs
services/gateway/src/service/tui_sender.rs
services/gateway/src/service/usage.rs
```

## 技术交付

1. 控制消息仅在官方明确的发送前策略暂不可用时等待官方重验。等待后再次核对当前 ID、取消和原期限。两个实际 Mod 的正常路径为一次 HTTP 调用、零定时等待。
2. `.claude/flower-control.json` 发布当前预留；独立 session/direct 错误文件唤醒启动和运行期监护。通知按当前控制 ID 归属，日志采用当前 claim 的预留。
3. `receipt_recovery_attempts` 将准备、实际提交、明确失败、完成和未知分开记录。同一修订只有一个活动尝试；退出并确认恢复边界后归还下一次串行恢复资格。原消费事实保留，迟到结果以原状态条件写入。
4. 原生旁读能在 SDK 形成投影前确认工具流中断。SSE 已公开交付的完整工具继续防重；JSON 的内部关闭保持其原交付语义。
5. JSON 投影前失败通过私有 `partial_usage`/`x-v3-tui-partial-usage` 保留实际开场计数。Gateway 仅在已绑定的交互错误响应中消费。公开错误信封保持原格式，未知计数与真实零值分别记录。
6. 三个官方 GET 增加脱敏阶段、状态与耗时。并行同路径的成功/失败结果按请求组处理。TLS、代理、官方许可、账号 RT 刷新和模型单次许可保持原合同。

## 验证与证据

- 账号套件：`PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui*.py'`，255 项通过。输出 `/tmp/v2-policy-python-final.log`。
- 编排/分发：`test_tui_node_transition test_tui_workspace_launch test_tui_tool_receipts test_tui_direct_admin test_tui_handoff test_tui_kernel_release test_tui_kernel_delivery`，47 个场景。项目虚拟环境通过 46 项；uid 1001 检查在系统 Python 单独通过。证据 `/tmp/v2-policy-delivery-tests.log`、`/tmp/v2-policy-delivery-uid.log`。
- Rust：账号工具镜像内 `cargo test --offline --locked`，Rust 1.96、`/tmp` 为 tmpfs、16 个测试线程。主套件与集成共 864 项通过，22 项沿原定义跳过。证据 `rust-final.log`。嵌套子进程测试按父套件去重。
- 数据库定义：`verify_database_definitions.py`，bench 6、gateway 20 个定义通过。证据 `/tmp/v2-policy-db-definitions.log`。
- 策略延迟：真实 CLI 2.1.293、Team/Enterprise 官方策略延迟 6 秒后正常 200，各实收模型一次。Pro/Max 正常 200；401、403、明确组织禁用均按 503 收口，模型零次；后续新会话可成功。证据 `policy-delayed.json`、`fixed-policy-delayed-new.log`。
- 独立故障通知：合成 begin、failed、complete HTTP 同时失败，实际 CLI 由 `control_session` 文件通知收口，约 1.815 秒返回 503，模型实收零次。证据 `fixed-control-loss-new.json`、`fixed-control-loss-new.log`。
- 连续两次断流：实际外部 CLI 的子代理完成；7 次模型对应 7 条用量，两条失败均为 partial；原 Bash 执行一次，截断工具零次；竞争请求与原响应重读新增尝试为零。证据 `fixed-double-cut-new.log`。
- 发送器重启：同一双断流用例叠加 `--restart-sender-on-recovery` 通过，当前 Mod/内核与恢复账本均来自本窗口源码。证据 `fixed-double-cut-restart-new.log`、`double-cut-restart-result.log`。
- 差异检查：`git diff --check` 通过。全仓 `cargo fmt --check` 在基线和候选均退出 1；对比五个变更 Rust 文件的 rustfmt 编辑块，新增格式差异为 0。证据 `format-{baseline,current}.log`、`format-scope.json`。

上述未写绝对路径的证据均位于 `.deploy/v2-policy-readiness-20261202/observe-live/`。容器使用断网回环和合成凭据。

首轮 Rust 精简镜像缺 Python/openssl 等测试工具，后续使用完整账号工具环境通过全量。uid 场景的虚拟环境解释器处于 root 私有路径，系统解释器复验通过。后端嵌入前端使用已有构建产物作本地夹具。

## 性能对照

基线与候选各构建配套 Gateway/Sender，按旧、新、新、旧运行。每轮 16 个模型请求；8 次冷启动（并发 2），1 次热会话首轮，7 次工具续轮，历史约 64 KiB。每版冷启动 16 个样本、热续轮 14 个样本。

| 指标 | v1.50.13 | 本窗口修复版 |
| --- | ---: | ---: |
| 冷启动入口至首有效输出中位数 | 2950 ms | 3060 ms |
| 热续轮入口至首有效输出中位数 | 211.5 ms | 224 ms |
| 热续轮 p95（本组等于最大值） | 252 ms | 465 ms |
| 每批所有子进程 CPU 时间均值 | 37.397 s | 37.956 s |
| Python worker 峰值 RSS | 43.8 MiB | 43.3 MiB |
| 子进程峰值 RSS | 345.5 MiB | 344.5 MiB |

冷启动与热续轮中位数分别增加约 3.7% 和 5.9%，CPU 均值增加约 1.5%。有一个 465 ms 热续轮尾样本。四批合成回环结果用于比较本地开销。生产上游负载、账号代理和大并发资源趋势属于统一发布后的实际观察。

独立性能窗口的优化应在组合副本重新对照。重点合并 `tui_session.py`、`tui_source.py` 和两个 Mod：保留控制归属的轮换与等待后的取消核对、恢复账本的条件收口、投影前部分用量及公开工具执行边界。

## 未决与统一验收

- 首次官方策略查询具体慢在哪一阶段，仍待上线后的新阶段诊断定位。
- 只有旧消费标记、缺少可核对尝试终态的历史组继续按提交未知保护。升级保留其原提交事实。此类组需要核对当次真实响应及工具交付后再决定恢复。
- 组合副本的源码版本由监督窗口冻结；本报告结论对应上述独立源码及补丁。组合后应核对真实内核/两个 Mod 摘要，复验策略延迟、回报丢失、双断流/重启和逐次模型/工具/用量计数，再比较首输出与资源。
- 正式发布由监督窗口沿项目 SOP 进行。发布后核对德国及其他节点的实际采用、策略阶段、请求终态、TTFT/首有效输出与 CPU/RSS。

## 清理事件后的冻结恢复

- 当前安全源码：`/root/project/vibecoding-bench-policy-recovery-20261202`，基线仍为 a2fcb0ada，分支 `fix/claude-v2-policy-readiness`。
- 安全交付补丁：`/root/.local/state/flower2api-release-recovery-20261202/policy-recovered-implementation.patch`。
- 补丁 SHA-256 与清理前冻结值精确一致：`34d1add8d671e2d9790923b7f7c8030ebe2ef18a5a009428bd225ea95d955131`。重放来自本会话实际 FileChange 及代码写入记录。Git diff 使用原 9 位对象缩写，规范空行保持冻结后的状态。
- 逐文件清单：同目录 `policy-recovered-manifest.json`。原 manifest 文件随清理丢失，当前逐文件清单依整份补丁 SHA 一致性重建。
- 清理前完整会话：`policy-session-original.jsonl`；原命令、目录、环境、退出码和结果摘录：`policy-recovered-verification-excerpts.json`，每条带原 JSONL 行号。Rust 最终完整执行命令在第 6863 行，退出码 0；主套件/集成结果读取在第 6958 行。原全量 864 通过、22 跳过按该有效证据复用。
- 清理前 Python 完整输出已封存 `policy-preserved-logs/`。恢复后再次运行 255 项账号测试，9.438 秒通过，输出 `policy-recovered-python.log`。
- 部分旧 CLI 全量 stdout 和逐请求性能 JSON 随目录清理丢失。对应命令退出码、实际断言结果与关键统计保留在原会话摘录。联合路径由监督窗口按最终组合再次验收。
- 验证证据清单：`policy-evidence-index.json`；SHA-256 为 `507f984d3c17e29964eaba2737d3dbe18d65f97076f9c627963f778f3da710be`。

## 账号私有 SQLite 升级与回退

- 新表在原账号卷 `tui-reconnect/receipts.db` 的 `_connect()` 通过 `CREATE TABLE/INDEX IF NOT EXISTS` 创建。新表有 7 个字段，活动记录使用部分唯一索引。原表字段布局保持原值。
- 已从固定 a2fcb0ada Git 对象提取实际 v1.50.13 类，与当前类交叉读写。旧程序读取新 `prepared/failed/unknown` 状态时，额外真实提交均被拒绝，附表保持原终态。真实旧写者消费后升级，原消费事实保留，恢复资格为 false。
- 四个兼容场景在恢复后再次通过：`policy-legacy-upgrade-rollback.json`、对应 `.log`。探针旧类位于 `baseline-tui-reconnect-v13.py`，固定 Git 对象来源避免受最终组合工作区编辑影响。
- 回退旧程序后，新版失败组保持旧版的防重与恢复能力边界。恢复新版后按持久终态继续判断。新版 `offer()` 清理到期尝试；旧程序保留附表。

## 正常路径的实际代价

- `controlScope` 每次读取一个小型私有 JSON。普通 Mod 在 session.start、prompt.submit、turn.step 读取；turn.complete 优先复用匹配的 stepScope；工具 results 每次新轮询重新取得当前归属。direct 引擎在 ready、原生 turn.step、模型 http.fetch 边界读取。模型分片及许可正文分段复用同一钩子捕获的 scope。
- 正常 `controlFetch` 直接完成原 HTTP 调用。明确的官方发送前策略拒绝才读取 trace 并进入至多 100 ms 一段的可取消等待；等待后再次读取归属。确定性测试核对正常调用次数 1、等待次数 0。
- Python 在句柄切换、监护首次发布、启动完成及取消边界写控制文件。当前复用的 `atomic_text` 含一次文件 fsync 和一次目录 fsync。这是正常路径的真实写盘成本。
- 官方 GET 的 trace 在固定阶段同步读/写小 JSON 并 rename 临时文件。该 Node 路径没有显式 fsync。集合为三个固定路径，按官方实际 GET 发生；热续轮可沿官方缓存继续。
- 每次监护循环增加 trace mtime 查询及两个错误文件检查；trace 只在 mtime 变化后解析。原 `select(...,0.1)` 是最大阻塞时间，PTY 活跃时循环频率随事件上升。原子控制文件发布与监护文件检查都应计入正常成本。
- 性能表属于包含这些成本的整体路径实测：冷启动中位数 +110 ms、热续轮 +12.5 ms、CPU 均值约 +1.5%。单项 I/O 以代码级次数描述。性能窗口的组合优化继续保留等待后的取消检查、原期限及错误归属。

## 重建的联合验收二进制

- 目录：`/root/.local/state/flower2api-release-recovery-20261202/policy-bin/`。
- `claude-code-gateway` SHA-256：`45ebf9595e3aa1252a15531b91ff940b27e586db6ea8141751103dc9fa3943d0`。
- `account-sender` SHA-256：`5a8c7d26e6a89969aec81c9705bc604c0e45b645403a2bf4aaf0589bf08144e4`。
- 原 Bookworm Rust 1.96 镜像、断网、`cargo build --offline --locked --features tui-v2-candidate,v3-verification --bin claude-code-gateway --bin account-sender`，退出码 0，耗时 2 分 03 秒。编译目录 `/workspace/services/gateway`，源挂载只读；`CARGO_PROFILE_DEV_DEBUG=0`、构建并发 4。
- 构建输入与镜像 ID、Cargo.lock SHA、二进制 SHA、嵌入 Web 清单 SHA 在 `policy-build-manifest.json`。75 个实际 Web 文件独立封存于 `policy-web-dist/`，逐文件清单 `policy-web-manifest.json`；原始构建输出 `policy-bookworm-build.log`。
- 这两个二进制启用隔离验收 feature，供联合回环验证。正式发行由监督窗口沿项目 SOP 重建。

本窗口的 22 文件源码继续保持冻结。组合验收、精确 Git 交付及正式发版由监督窗口统一完成。

## 最终组合联合验收支持追加

- 独立故障通知夹具已从实际会话文件内容与编辑记录恢复：安全目录 `policy-control-loss/`。`run-control-loss.py` 的确切参数及容器内入口见同目录 README；临时副本同时注入 begin、failed、complete 失联。原 503、模型 0、8 秒内结束断言保留，宿主另核对 `stage=control_session`。
- 固定 a2fcb0ada 的 `baseline-bin/` 与最终33文件组合的 `combined-bin/` 使用同一 Bookworm Rust1.96 镜像、dev/debug=0、构建并发4、双验收feature和同一75文件 Web 输入。原 `policy-bin/` 摘要保持。
- baseline Gateway：`e1ae1d3a10e500e3d3ba607c21ef8bdac97613044d1089d97ea7098e1a3ded9b`；baseline Sender：`12456556b26c76aa9f412e2131d8e27518f72dccf8464cf17931eed4bd4bc312`。
- combined Gateway：`81544a36b7d63c31069706126a4f4493c977d477ba8a710bb1fec00298daf08e`；combined Sender：`c4c793509fdd3f44382286830d729782bc5811e8ca638952815e20933c451be1`。
- 最终组合包含监督窗口合并的业务就绪原请求期限和本窗口的部分用量链路。`combined-source-manifest.json` 固定33文件及5份Rust SHA，清单 SHA：`6f0028111577882cae47e077f79f8f0910b88c5bbfccaeff18abba7b855dae1e`。两套构建 manifest 保存实际镜像ID、Cargo参数、输入及二进制SHA。
- 最终组合使用默认feature重新运行 `cargo test --offline --locked`，退出0，866项通过、22项原有跳过，耗时302.424秒。实际完整Docker命令、默认feature、工作目录、镜像ID与源清单位于 `combined-rust-tests-result.json`；原始输出为 `combined-rust-tests.log`，SHA：`a4a43c75fe2e8610e98a8826c7320a6b57c6666bb0f0613a40c744a828dd2032`。
- 本次编译和完整测试已结束。监督窗口可按已固定的 baseline/combined 二进制串行执行公平ABBA，并完成联合真实链路验收。`joint-support-sha256.json` 封存本轮新增夹具、构建和验证证据；总览 `JOINT-VALIDATION.md`。
