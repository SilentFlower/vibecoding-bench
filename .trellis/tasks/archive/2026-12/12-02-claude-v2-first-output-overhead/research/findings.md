# 首字路径开销与回收参数来源

## 已确认请求

用户原话：

> 1 2 3我想都弄弄，3能不能放大点，magpie里面定义了是256MIB和5s吗？

三项共同服务于降低本地首字前开销和重复冷启动，统一验收为一个任务。

## Magpie 固定源码

参考提交：`eadb13f2e71e738e878b93021410f832b7f8cb1b`。本地已有只读源码快照 `/tmp/magpie-resource-review-eadb13f2/`，本轮另通过 GitHub 原始源码核对。

- [claude_rss.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_rss.go)：`claudeRunFloor = 1 << 30`，`claudeRunUnknown = 4 << 30`；已知有效内存上限时预算为 `max(limit/8, 1 GiB)`。轮次结束后按实际 RSS 判断，工具等待的预算为基础值的 1.5 倍。对象为 Claude CLI 进程树。
- [claude_room.go](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_room.go)：`claudeRunMiB = 128`，`claudeReserveMiB = 256`；用于估算可容纳的 CLI 数量。`roomLook = 5 * time.Second` 用于容量已满且请求正在等待时，重新检查可释放进程。`roomParkLongest = time.Minute` 是容量压力下工具等待进程的保留边界。

Magpie 的 CLI RSS 预算、进程容量预留和容量检查周期是三个不同概念。本项目 Python worker 是独立进程类型，回收预算需要独立定义。

## 本项目参数来源

- `services/orchestrator/tui_capacity.py:14` 的 `TUI_PROCESS_MEMORY = 256 * 1024**2` 已用于 CLI 容量和 sender 固定预留。
- v1.50.13 的 `71dee2340` 在 `tui_kernel_mux.py` 引入该常量作为当前 worker 的高 RSS 回收阈值。
- `REAP_INTERVAL = 5` 在上述提交父版本已存在。该提交把已有旧内核回收循环扩展到当前活动内核。
- 当前 `_reap` 以瞬时完整空闲证明决策，缺少连续空闲计时；`_lease` 在下次绑定时启动新 worker。
- 回收参数应与容量准入分离。单纯改变共用 `TUI_PROCESS_MEMORY` 会连带改变进程名额及内存准入。

## 启动与摘要排查

- 冷启动 GET：许可阶段 2 次 `_startup_claim`，CONNECT 阶段 1 次。连接复用 GET 仍为 2 次。`_cli_peer` 扫描 `/proc/net/tcp` 和目标 PID 的 FD，调用位于 `actor.changed` 锁内。
- `direct_proxy` 读取 sender 配置并核验插件摘要，新建 CONNECT 会在许可之后重复读取。账号及文件归属需要保持；优化以避免同次冗余和缩小锁范围为方向。
- 从 Git 直接提取 `6fc251b9c` 与 `a2fcb0ada` 的 `_blocks`、`history_digest` 定义，合成消息交替执行各 9 次。1200 条约 64 字符短消息：2.981 → 5.084 ms；10000 条：24.677 → 39.243 ms；10 条约 500000 字符消息：31.990 → 23.264 ms。相同输入的摘要一致。结果限定于本机函数探针。
- 新实现每条消息单独编码，密集短消息受调用开销影响；大消息受整体中间副本影响。执行设计需覆盖两类工作量。

## 前一轮参数讨论与正常行为

用户选择 512 MiB 与 60 秒，并要求代理判断适用性。后续确认这是 RSS 与连续完全空闲时间两个同时成立的条件。

- 超过 512 MiB 且连续完全空闲满 60 秒才进入回收决策；回收前重验原身份及租约。
- 新业务重置计时，等待工具和有效后台授权保留进程。后台状态轮询只使正在交错的本次采样失效，不能无限重置业务空闲时间。
- 5 秒是巡检周期，60 秒是空闲宽限期。实际执行发生在满足条件后的巡检中。
- 本项目已有 Python worker 空闲基线约 34—38 MiB、在线活动样本约 121—125 MiB，历史高驻留约 1.44 GiB。512 MiB 用于容纳常见波动后的回收起点；60 秒用于隔开短间隔业务与长期空闲。它们是本项目策略值，不是 Magpie 常量。
- [Magpie 会话保留](https://github.com/yetone/magpie/blob/eadb13f2e71e738e878b93021410f832b7f8cb1b/internal/gateway/claude_subscription.go) 将普通空闲 CLI 与一小时缓存期关联，每个桥最多保留 6 个空闲会话；工具等待另有 5 分钟策略。此行为管理原生会话缓存，本项目当前 worker 回收仅在 driver 会话全部结束后生效。
- 原共用容量常量仍用于 CLI 名额与固定预留。worker 回收使用独立常量，现有 cgroup、压力准入及节点资源约束继续生效。

## 最新决定

用户认为 512 MiB 与 60 秒偏小，随后提出 1 GB 与 120 秒。本任务按既有二进制内存单位采用 1 GiB（1024 MiB）与连续完全空闲 120 秒，取代前一轮参数。

用户再次明确第 1 项启动查询重复扫描与持锁开销、第 2 项历史摘要逐条编码开销均须包含。三项始终属于当前同一任务，共同实现与验收。
