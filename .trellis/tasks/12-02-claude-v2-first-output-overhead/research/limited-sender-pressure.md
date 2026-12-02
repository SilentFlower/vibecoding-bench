# 有限 sender 预算与空闲 worker 回收

## 结论

有限预算回归可达。512 MiB 是编排可交付的 sender 配额。主窗口确认 R4a 后，已在明确的 sender 内存压力下恢复完全空闲 worker 的安全重建。常态回收保留 1 GiB 和连续完全空闲 120 秒。

## 正式预算与真实压力路径

- 实施目录 `.deploy/v2-first-output-overhead-20261202/source`，基线 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`。`AccountRuntime` 将账号原始请求并发交给 `tui_host_memory`。总 RAM `1280m`、并发 1、受管 OAuth 的实际函数输出 `512m`。`isolated_account_limits` 得到网络 256 MiB、sender 512 MiB、固定 CLI 512 MiB，sender 不分配 swap。创建角色时该额度成为 Docker `mem_limit` 和 `memswap_limit`。已有冻结的 `512m` sender 也可在较大总额度内保留。
- `TuiProcessRoom` 按 `memory.max` 与 `memory.high` 中较小的有限值计算物理名额，512 MiB 对应 1 个 CLI 物理位。启动前另看当前占用。`memory.current + 256 MiB > 有效上限` 时，`take()` 立即返回 `sender_memory`。文件控制用例分别覆盖两种限额来源。占用 255／256 MiB 时准入，占用 257／400 MiB 时返回 `sender_memory`，物理位均为 1。
- `SessionDriver.prepare` 先判普通／依赖位资格，再调用共享准入的 `take_process_room`。真实压力进入 `_Budget.request_reclaim` 和 `_Budget.reclaim`，调用各 driver 的 `_relieve_pressure`。该处理器只从 `driver.sessions` 选择可安全退场的 CLI。完全空闲的 Python worker 不在这张表里。此前收到新 `bind` 的 worker 保有宿主 `users`，原巡检跳过在途租约。
- 原版 v1.50.13 会在下一次巡检释放 RSS 超过 256 MiB 的完全空闲活动 worker。现版同一进程的 RSS 若低于 1 GiB，则持续满足保留条件。单个等待请求在既有截止期限结束。新的相同请求可再次阻塞。`tui_v2_pressure_reclaim_secs` 的默认 60 秒用于可恢复的 CLI 工具等待，worker 的 120 秒从完整空闲证明起算。

## 修复前的真实有限额度对照

断网 Docker `--memory 512m --memory-swap 512m`。使用真实 cgroup v2、`KernelMux`、Popen worker、共享准入库和节点文件锁。按编排原形写入 `tui_request_concurrency=1`、`tui_v2.max_reservations=2` 及 `tui_host_memory=512m`。两边在注入驻留前均收到私有 `prepare` 的 `new`。夹具预置 launcher 已就绪，匿名页用于复现驻留，真实额度、锁、空闲证明、回收和准备函数保持实际行为。准备计时从发送 `prepare` 起算。

| 观测 | 基线 v1.50.13 | 现版 |
| --- | --- | --- |
| 空闲 worker RSS | 约 290.9 MiB | 约 290.8 MiB |
| 驻留后的 `memory.current` | 约 335.7 MiB | 约 326.7 MiB，拒绝时 327.1 MiB |
| 监护与下一请求 | 旧 PID 9 正常退出。新 PID 17 返回 `new`。 | 两轮巡检均保留 PID 9。先后等满 5.016 秒和 2.004 秒，均返回 `capacity`。 |
| 压力处理与终态 | 实际旧进程退出码 0。 | `physical_limit=1`、`sender_memory`、`sessions=0`、`waiters=1`、`candidate=false`。 |
| OOM kill | 0 | 0 |

现版因果对照由夹具在两次请求退场后再次取得完整空闲证明，再关闭原 worker。实际退出清除原 worker 和租约记录，`memory.current` 降至约 48.4 MiB。新 PID 23 按同一现版热核、同一 512 MiB 配额成功返回 `new`。无节点共享锁的前一组对照也复现相同差异。

最初的 4 GiB 业务夹具走旧版容量估算分支，覆盖了 worker 生命周期。此诊断使用新编排字段进入 `take()`。前两次公开探索运行分别遇到 CLI 文件页缓存计入 cgroup 和基线提交阶段的 502，所用日志已从会话恢复摘录。下节记录 R4a 之后的真实公开验证。

## 已实施的最小调整

在宿主 mux 的**业务 `bind` 取得目标 worker 租约前**加一次有条件的恢复机会。沿用 `TuiProcessRoom` 的有限额读取和 `sender_memory` 算式。只有实际 sender 启动余量不足，且同目标 worker 的实测 RSS 超过基线曾回收的 256 MiB，才进入完整空闲核验。无有限上限或仍有启动余量的路径跳过完整探测。此条件只修复基线已覆盖的高驻留区间。

锁外取得新鲜的 RSS 和 `retirable()`，并核对实际压力仍存在。锁内重验 worker 对象、epoch、`serial`、`users`，保留一处退场状态以合并并发触发。活动会话、工具等待、有效后台授权及在途连接仍受保护。沿现有 `Worker.close()` 在锁外实际关闭并归还名额，原请求在既有截止时间和取消约束内继续使用普通准入；等待退场的其它连接共用这个状态。同一次恢复机会最多实际关闭一个 worker。重建后重新执行原门槛；仍有压力时沿原容量等待和退出路径。

这条例外可在 120 秒前触发。位置在 `bind` 前，避免本次等待请求自己持有旧 PID。正常巡检继续使用 1 GiB、120 秒和 5 秒周期。CLI 的 256 MiB 启动份额、cgroup/PID/节点约束和工具等待压力规则沿原准入合同。

定向测试覆盖未知观测、RSS 等值与低驻留、余量恢复、活动租约、工具及后台授权、竞争业务、并发单次退场、换代与对端断开。实际 `take()` 的两类有限额、等值份额和无限默认均有用例。

## 修复后的 512 MiB 验收

- 私有准备使用真实共享节点锁。PID 9 的 RSS 为 305,074,176 字节，注入后容器占用为 372,252,672 字节。约 5.67 秒空闲时，第一次受压绑定在 246.7 毫秒内完成退场和重建，PID 19 的准备耗时 15.8 毫秒并返回 `new`。原登记与租约均清除。容器占用回落至 103,587,840 字节。无 OOM。
- 对实际固定 2.1.321 跑公开 Messages。容器内存压力下外部状态查询返回 ready、idle，保留 PID 1116。下一笔业务进入 `bind` 后，旧进程在已证明空闲约 0.541 秒时开始退场。RSS 294,490,112 字节。原 PID 以 0 退出且清空登记后，新 PID 1209 启动。该笔业务在 1.981 秒内返回 200、完整文本和 `end_turn`，模型实收一次。业务后的独立状态查询返回 ready。两笔公开业务各实收一次，cgroup 无 OOM。
- 配套首业务就绪修复的最终 Gateway／Sender 同样通过 512 MiB 实测。PID 1116 在已证明空闲约 0.515 秒后开始压力退场，PID 1211 完成第一条公开业务。耗时 3.593 秒，模型实收一次，容器无 OOM。 [最终配套复验](/root/project/v2-first-output-overhead-recovered-20261202/evidence/limited-public-512m-with-deadline-321.log)

## 可复验材料

- 原 .deploy 清理前的实际配额对照保留为 [会话摘录](/root/project/v2-first-output-overhead-recovered-20261202/evidence/pre-recovery-limited.excerpts.log)。本轮源码与证据位于 `/root/project/v2-first-output-overhead-recovered-20261202`。
- 复跑私有恢复可用 `python3 evidence/run-isolated.py --source source --memory 512m --log <新日志> verify-limited-prepare.py -- repaired --shared`。 [私有准备验证](/root/project/v2-first-output-overhead-recovered-20261202/evidence/limited-prepare-512m-repaired-shared.log)
- 复跑公开恢复可用 `python3 evidence/run-isolated.py --source source --memory 512m --log <新日志> verify-limited-public.py 2.1.321`。首次修复夹具缺少共享锁父目录，启动报错后补齐。上述业务结论使用第二次运行。 [公开 Messages 验证](/root/project/v2-first-output-overhead-recovered-20261202/evidence/limited-public-512m-321-run2.log)
