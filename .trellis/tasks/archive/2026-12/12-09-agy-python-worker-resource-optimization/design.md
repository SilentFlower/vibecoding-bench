# 技术设计：AGY 协调 Python Workers 内存回收与资源效率对齐 CC V2

## 架构对齐基线

严格复用 CC V2（`71dee2340`）已验证的内存治理模式，映射到 AGY 的两层结构（Rust `AgyPool` 宿主 + Python `agy_runtime.tui_supervisor` / `supervisor`）：

| 层级 | CC V2 对应机制 | AGY 对应改造点 |
| --- | --- | --- |
| 宿主监护回收 | `images/account/tui_kernel_mux.py::KernelMux._reap` | `services/gateway/src/service/agy_runtime.rs::AgyPool` 后台监护循环 |
| 进程 RSS 采样 | `_resident_bytes(Popen)`（`/proc/<pid>/statm` + 二次存活确认） | Rust `resident_bytes(pid)` 读取 `/proc/<pid>/statm` 并在采样前后核对 `child.try_wait()` |
| 完整空闲证明 | `worker.retirable()` + 锁内重验 `users`/`serial`/`epoch` | 控制命令 `retirable`（或扩展 `status`）+ 锁内重验 `controller` 实例与 `epoch` |
| 锁外资源释放 | 移出分配表后锁外 `worker.close()` | `AgyPool` 锁外 `controller.stop()`；`TuiSupervisor._reap()` 锁外 `item.actor.close()` |
| 大对象生命周期 | `DirectModel.release_completed` + `_Reserved.close` | `tui_supervisor.py` 作业在写盘/提交后清理大 `body`/图片引用 + `receipts` 有界裁剪 |
| 流式摘要与落盘 | `tui_messages.history_digest` + `runtime_files.atomic_text(parts)` | `tui_supervisor._history_key` 低拷贝编码 + `tui_history` / `tui_native_history` 分片原子写盘 |

---

## 1. Rust 宿主侧 `AgyPool` 空闲高 RSS 回收（R1）

### 关键结构（`services/gateway/src/service/agy_runtime.rs`）

1. **代次计数与监护任务**：
   - 在 `AgyPool` 增加单调递增的 `epoch: AtomicU64`（每次有新请求进入 `submit` / `search` / `finish_tools` 时递增，类似 `KernelMux.epoch`）。
   - 启动轻量后台监护任务（周期如 15–30 秒，随 `AgyPool` 生命周期退出），执行 `reap_idle_supervisor()`。
2. **两阶段锁外探测 + 锁内重验（防竞态误杀）**：
   - **阶段 A（锁内快照）**：取当前 `controller` 的 `Arc` 克隆与当前 `epoch`；若 `controller.active` 或 `controller.requests` 非空则跳过。
   - **阶段 B（锁外采样与空闲确认）**：
     - 读取子进程 PID 的 `/proc/<pid>/statm` 第 2 列（resident pages × page size），采样前后核对进程未退出；
     - 若 RSS `None` 或 `<= AGY_SUPERVISOR_RSS_BUDGET`（默认 `256 MiB`），直接跳过；
     - 向监督器发送受控状态探测（如 `status` / `retirable`），仅当监督器明确回报 `running == 0`、`idle_workers == 0`、`tool_waiting == 0`、`jobs == 0`、`controls == 0` 时，才认为满足完整空闲证明。
   - **阶段 C（锁内原子摘除）**：
     - 重新加锁核对：`pool.controller` 仍是同一个 `Arc::ptr_eq`、当前 `epoch` 未变化、`active` 与 `requests` 仍为空；
     - 满足则 `pool.controller.take()` 移出池，记录结构化日志（`pid`、`rss`、`budget`），**释放锁后**调用 `controller.stop().await` 等待退出；
     - 下一笔请求进入 `ensure_controller()` 时自动按原冻结配置重启新监督器。

---

## 2. Python 监督器锁外关闭与启动参数优化（R2）

1. **`TuiSupervisor._reap()`（`tui_supervisor.py`）**：
   - 将原本的：
     ```python
     with self.condition:
         ...
         self.idle.pop(scope)
         item.actor.close()
     ```
     重构为在锁内弹出 `expired = [...]`，**在 `with self.condition:` 之外**逐个执行 `item.actor.close()`（与 V1 `supervisor.py::reap_idle` 的锁外关闭模式一致）。
2. **禁用字节码写入**：
   - `agy_runtime.rs` 启动监督器命令追加 `"-B"` 并设置 `.env("PYTHONDONTWRITEBYTECODE", "1")`；
   - `supervisor.py` 启动 `agy_runtime.kernel` 子 worker 追加 `"-B"`；
   - 监督器模块入口同步设置 `sys.dont_write_bytecode = True`。
3. **V1 `supervisor.py` 复核**：
   - 核对 V1 `reap_idle()` 对空闲 `agy_runtime.kernel` 子进程的 RSS 上限回收，当仅剩单个保留热 worker 但完全空闲且超过 RSS 预算时同样支持按需回收（依赖 `restore_allowed` 与完整空闲证明）。

---

## 3. 大正文与回执缓存生命周期治理（R3）

1. **请求大对象及时瘦身（`tui_supervisor.py`）**：
   - 将 `Job` 拆清“等待工具/取消所需的最小持久信息”与“仅首轮执行阶段需要的原始大 `body` / `contents` / 图片载荷”；
   - 在 `_turn()` 完成输入校验、历史导入并把输入提交给 CLI 后，释放原始大图片字节、`native_history` 及大 `body` 中不再需要的临时引用；
   - 作业进入 `finally` 收口后，及时清空 `job.value` 与 `original.model_parts`（在落盘 `parked_proof` 之后），确保长运行无内存滞留。
2. **有界回执缓存**：
   - 为 `self.receipts` 明确最大条目上限（与过期时间驱逐），每次写入和 `_reap()` 时顺带清理已过期的轻量记录。

---

## 4. 流式摘要与分片原子写盘（R4）

1. **`_history_key` 零兼容破坏优化**：
   - 保持现有逐 turn 链式哈希语义（`seed = _digest([seed, {'role': 'user', **turn, 'parts': parts}])`）不变，确保线上已有 `session.json` 的 `history_key` 100% 兼容；
   - 优化单个大 turn 的编码路径：避免对超大 `parts` 反复整份深拷贝，并借助流式 JSON 片段编码（`json.JSONEncoder.iterencode` 直接喂给 `hashlib.sha256().update(...)`），消除单个大 turn `json.dumps().encode()` 的整块字节串峰值内存。
2. **冷历史分片原子写盘**：
   - 在 `tui_history.py`、`tui_native_history.py` 中复用 `runtime_files.atomic_text(path, parts_iter)`（通过 `getattr(runtime_files, 'ATOMIC_TEXT_PARTS_PROTOCOL', 0) == 1` 检测宿主能力，旧宿主自动回退完整字符串），避免大历史导入或分页写盘时构造巨型临时字符串。

---

## 5. 可观测性与制品同步（R5）

- `TuiSupervisor.status()` 新增只读字段 `supervisor_rss_bytes`（复用 `process_memory.memory(os.getpid())`，失败时省略或 `None`）及 `retirable: bool`；
- 新增专项单测覆盖 Rust `AgyPool` 回收竞态与 Python 监督器资源效率；
- 修改 `agy-candidates/tui-1.5.20/` 后重建 1.5.20 登记包并更新 `agy_kernel_release.py` 与 `SYSTEM-UPDATES.md`。
