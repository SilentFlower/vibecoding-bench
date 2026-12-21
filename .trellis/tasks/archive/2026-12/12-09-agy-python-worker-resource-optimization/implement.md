# 实施与验证计划：AGY 协调 Python Workers 优化对齐 CC V2

## 实施前检查

- 确认另一窗口当前改动已提交且工作区干净，再执行 `python3 ./.trellis/scripts/task.py start 12-09-agy-python-worker-resource-optimization`。
- 如同时安排了其他触及 `agy-candidates/tui-1.5.20/` 的任务，注意串行执行或统一重算 1.5.20 登记包摘要，避免登记摘要冲突。
- 参考 CC V2 标杆实现：`git show 71dee2340`、`images/account/tui_kernel_mux.py`、`images/account/test_tui_resource_efficiency.py`。

## 实施顺序

1. **Python 监督器锁外关闭、空闲证明与无字节码启动（R2、R5）**：
   - 重构 `tui_supervisor.py::_reap()` 为锁内收集、锁外 `actor.close()`；
   - 在 `TuiSupervisor.status()` 暴露 `retirable`、`jobs`、`controls`、`supervisor_rss_bytes`；
   - 在 `agy_runtime.rs` 和 `supervisor.py` 为 Python 监督器与子 worker 加上 `-B` / `PYTHONDONTWRITEBYTECODE=1` / `sys.dont_write_bytecode = True`；
   - 核对 V1 `supervisor.py::reap_idle()` 的高 RSS 空闲子进程回收。
2. **Rust 宿主 `AgyPool` 高 RSS 空闲回收（R1）**：
   - 在 `services/gateway/src/service/agy_runtime.rs` 实现 `/proc/<pid>/statm` RSS 采样（带退出二次核对）、`epoch` 竞争防护、向监督器核对 `retirable`、锁外 `controller.stop()` 与按需透明重建；
   - 补充 Rust 单元测试覆盖：高 RSS 空闲回收并重建、低 RSS/未知 RSS 保留、采样期间来新请求作废证明、活跃/等待工具时保留进程。
3. **大正文生命周期释放与有界回执（R3）**：
   - 在 `tui_supervisor.py` 梳理 `Job` / `value` / `native_history` / 图片字节在提交后与 `finally` 中的引用释放；
   - 给 `self.receipts` 增加容量上限与过期清理；
   - 补充单测验证释放大对象后工具回填、取消与恢复语义不受影响。
4. **流式低峰历史编码与分片原子写盘（R4）**：
   - 在 `tui_supervisor.py` 用 `JSONEncoder.iterencode` 流式喂入 `sha256` 实现 `_digest` / `_history_key`，并用单测对照旧实现逐字节校验大历史、Unicode、工具调用与特殊数值；
   - 在 `tui_history.py` / `tui_native_history.py` 接入 `runtime_files.atomic_text` 分片流式写盘（兼容旧宿主），补充写盘中途异常回滚单测。
5. **制品重建、规格同步与全量验证（R5）**：
   - 重建 AGY 1.5.20 登记包，同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md`；
   - 同步 `.trellis/spec/orchestrator/backend/account-runtime-v3.md` 与 `.trellis/spec/gateway/backend/service-architecture.md`。

## 验证命令

### 网关（`services/gateway`）

```bash
cargo fmt --check
cargo test --locked --lib service::agy_runtime
cargo test --locked --lib service::gemini
cargo test --locked --test agy_sender_test
cargo test --locked
```

### AGY Python 资源效率与 1.5.20 制品（仓库根目录）

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_agy_artifact.py'
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s services/orchestrator -p 'test_agy_kernel_selection.py'
.venv/bin/python -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$AGY_REGISTRATION_TEST_DIR"
```

（连同本任务新增的 AGY 资源效率单测一并执行。）
