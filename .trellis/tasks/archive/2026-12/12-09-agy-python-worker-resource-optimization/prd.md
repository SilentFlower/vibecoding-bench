# 对齐 CC V2 优化 AGY 协调的 Python Workers 内存回收与资源效率

## 目标

参照 CC V2 已落地的 Python worker 资源治理方案（提交 `71dee2340`、`d3edd7590`、`ab1c2ff7b`，规格见 `.trellis/spec/orchestrator/backend/account-runtime-v3.md` 的「V2 空闲 worker 回收与临时历史生命周期」），对 AGY 账号发送器协调的 Python 监督器与子 worker 进行系统性内存与资源优化，消除大上下文/图片处理后 Python 进程 RSS 长期不降、空闲回收锁内阻塞以及大历史全量拼装峰值翻倍的问题。

## 现状差距（AGY vs CC）

| 优化维度 | CC V2 现状（`71dee2340`） | AGY 现状 |
| --- | --- | --- |
| **高 RSS 空闲 Python 进程回收** | `KernelMux._reap()` 采样 `/proc/<pid>/statm` RSS，超过 `TUI_PROCESS_MEMORY`（256 MiB）且完全空闲（锁内重验 `users`/`serial`/`epoch` 与工具/后台授权）时回收，下次按需重建 | `agy_runtime.rs` 的 `AgyPool` 仅在停服/排空时调 `shutdown_idle()`，运行期对常驻 `agy_runtime.tui_supervisor` / `supervisor` 无 RSS 监测与完全空闲自动回收 |
| **空闲回收与锁粒度** | 锁外探测 RSS 与关闭进程，不阻塞新请求准入与状态查询 | `tui_supervisor.py::_reap()` 持有 `self.condition` 锁直接调用 `item.actor.close()`，阻塞并发提交、取消与 `status()` |
| **大请求/历史对象生命周期释放** | 公开消费结束立刻释放 `handle.raw`、投影、修复历史与许可分段，保留工具状态 | `tui_supervisor.py` 作业在长达 1 小时的工具等待或 30 分钟长流期仍持有大 `body` / 图片数据，且 `self.receipts` 缺少上限与及时瘦身 |
| **大历史编码与原子写盘峰值** | `history_digest` 逐消息流式喂入 `sha256`；冷历史经 `runtime_files.atomic_text` 分片流式落盘 | `tui_supervisor.py::_history_key` 每轮整块构造并 `json.dumps().encode()`；`tui_history.py` / `tui_native_history.py` 全量构造大字符串再写盘，峰值内存翻倍 |
| **Python 进程启动与字节码** | `-I` 隔离 + `sys.dont_write_bytecode = True` | `agy_runtime.rs` 与 `supervisor.py` 用 `python3 -P -m ...`，未禁用 `.pyc` 写入 |

## 需求

### R1 宿主侧高 RSS 完全空闲 AGY Python 监督器回收

- 在 `services/gateway/src/service/agy_runtime.rs` 的 `AgyPool` 中引入对齐 `KernelMux._reap()` 的周期性监护回收机制：
  - 仅采样当前 `Controller` 仍直接持有的 Python 监督器子进程 RSS（读取 `/proc/<pid>/statm` 并在采样前后核对子进程未退出，防止 PID 复用误判）；
  - 当监督器 RSS 超过固定运行份额阈值（默认对齐 `256 MiB`，支持受控常量/配置）**且满足完整空闲证明**时，触发安全关闭回收：
    1. 宿主侧 `active` 集合与 `requests` 映射均为空；
    2. 向监督器查询受控空闲确认（`running == 0`、`jobs` 为空、`controls` 为空、`idle` 为空、`tool_waiting == 0` 且无未过期的内存工具等待）；
    3. 在锁内重验控制器身份与代次/请求计数（采样期间一旦来过新请求，即使已结束也作废本次空闲证明）；
  - 将控制器移出 `AgyPool` 后在**锁外**执行优雅 `shutdown` 与关闭；下一次业务请求到来时按同一冻结配置透明按需拉起新监督器，对客户端无感。
  - RSS 采样失败或监督器正忙/持有工具等待时，一律保留原进程。

### R2 AGY 监督器锁外回收空闲 CLI 与无字节码隔离启动

- 修复 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py` 的 `_reap()`：
  - 在 `self.condition` 锁内仅收集并移出到期的 `IdleConversation` 列表，**释放锁后再逐个调用 `item.actor.close()`**，避免关闭原厂进程阻塞并发请求、取消和 `status()` 查询。
- 在 `agy_runtime.rs` 拉起 `agy_runtime.tui_supervisor` / `agy_runtime.supervisor` 以及 `supervisor.py` 拉起 `agy_runtime.kernel` 时禁用字节码写入（`-B` / `PYTHONDONTWRITEBYTECODE=1` / `sys.dont_write_bytecode = True`），减少无关磁盘写与缓存膨胀。
- 核查 V1 `supervisor.py` 的空闲/超 RSS `agy_runtime.kernel` Python 子 worker 回收，确保同样在锁外关闭且遵循完整空闲证明。

### R3 大正文、图片与临时状态及时释放

- 在 `tui_supervisor.py`（及 `supervisor.py`）中梳理大内存对象生命周期：
  - 请求正文中的原始大 `body`、`contents`、内嵌图片 base64、`native_history` 在完成首轮校验、历史导入或写入 PTY 后，若不再需要应立即释放引用，仅保留继续推进与续轮校验所需的精简元数据（如 `prompt_sha256`、`history_key`、工具声明摘要、`effective_*` 策略）；
  - 作业终态退出（成功、失败或取消）后，确保在 `finally` 中清掉 `job.value` 内残留的大字段与临时缓冲，避免循环引用拖延回收；
  - 为 `self.receipts`（OrderedDict）设定明确的容量上限与过期清理机制，防止长运行进程中持续累积。
- 不破坏原工具回填、重读、取消证明与恢复归属语义。

### R4 流式低峰历史编码与分片原子写盘

- 优化 `tui_supervisor.py` 的 `_history_key()` 与 `_digest()`：在**严格保持现有 SHA-256 输出字节完全一致**（零破坏历史检查点兼容）的前提下，减少中间整块副本与大对象重复拼接，大文本/大历史采用流式增量喂入 `sha256`（对标 `test_tui_resource_efficiency.py` 的逐消息字节一致性验证）。
- 优化 `tui_history.py` 与 `tui_native_history.py` 的冷历史落盘：支持通过 `runtime_files.atomic_text(path, iterable_parts)`（检查 `ATOMIC_TEXT_PARTS_PROTOCOL` 兼容旧宿主）流式写入大页/大历史文件，中途失败保留旧档案并清理临时文件。

### R5 可观测性、专项回归与制品同步

- 在 `TuiSupervisor.status()` 与宿主回收日志中补充可观测指标：监督器自身 RSS（字节）、当前已分配/空闲/工具等待计数，并在触发空闲高 RSS 回收时记录结构化日志（`pid`、`rss`、`budget`）。
- 参照 `images/account/test_tui_resource_efficiency.py` 与 `test_tui_kernel_mux.py` 补齐 AGY 侧专项单测（高 RSS 完全空闲回收、低/未知 RSS 保留、新请求竞态作废证明、工具等待/活跃会话不误杀、锁外关闭不阻塞、流式摘要与旧实现逐字节一致、大历史流式写盘失败回滚、释放大正文后仍可正常工具续轮）。
- 若修改了 `agy-candidates/tui-1.5.20/` 下文件，重建 1.5.20 登记包并同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与对应规格。

## 范围外

- 修改原厂 Antigravity CLI 二进制本身内存模型；修改 CC V2 现有 `KernelMux` 实现；调整节点级全局内存定价或线上集群发布。

## 验收标准

- [ ] **A1（高 RSS 空闲监督器回收）**：单测验证 AGY 监督器超阈值且完全空闲时自动关闭并释放 PID，下一次请求无缝重建；低 RSS、RSS 采样失败、有活跃请求、有工具等待、或采样窗口内出现新请求时均不误杀。
- [ ] **A2（锁外回收与无字节码启动）**：验证 `tui_supervisor.py::_reap()` 在关闭慢退出 `actor` 时不阻塞并发 `status()` / `submit()`；拉起 Python 监督器与子 worker 不生成 `__pycache__`。
- [ ] **A3（大正文生命周期释放）**：验证工具等待期与完成终态后大 `body`/图片引用已释放、`self.receipts` 有界清理，且原工具回填、取消和恢复语义零退化。
- [ ] **A4（流式编码与原子写盘兼容）**：验证优化后的 `_history_key` 对各类大历史、Unicode、工具调用、特殊数值生成的哈希与旧版**逐字节一致**；流式原子写盘中途异常保留旧文件且无残留临时文件，兼容旧宿主。
- [ ] **A5（全量回归与制品同步）**：网关 `cargo test --locked`（含 `agy_sender_test`）、AGY Python 单测及 1.5.20 登记包重建校验全绿，同步 `.trellis/spec/orchestrator/backend/account-runtime-v3.md` 与 `.trellis/spec/gateway/backend/service-architecture.md`。
