# Brief — AGY 协调 Python Workers 内存回收与资源效率优化

## Goal

- 对齐 CC V2（`71dee2340`）已落地的 Python worker 内存与资源优化，解决 AGY 监督器与子 worker 处理大上下文/图片后 RSS 长期不降、空闲回收锁内阻塞以及大历史编码写盘内存峰值偏高的问题。

## Scope

- Rust 发送器宿主：`services/gateway/src/service/agy_runtime.rs`（`AgyPool` 高 RSS 完全空闲监督器自动回收与按需重建）；
- AGY 1.5.20 Python 运行时：`tui_supervisor.py`、`supervisor.py`、`tui_history.py`、`tui_native_history.py`（锁外回收、无字节码启动、大请求/历史及时释放、流式哈希与分片原子写盘）；
- 专项资源效率单测、1.5.20 登记包同步与规格文档。

## Non-Goals

- 不改动原厂 Antigravity CLI 二进制行为；不改动 CC V2 既有 `KernelMux`；不包含线上发版。

## Technical Overview

- 在 `AgyPool` 复刻 `KernelMux._reap()` 的「锁外 RSS 采样 + 完整空闲证明 + 锁内重验代次 + 锁外关闭 + 按需重建」模式；
- 在 Python 监督器内解除 `_reap()` 锁内关闭阻塞，及时释放已提交大 `body`/图片引用、有界清理 `receipts`，并采用流式 JSON 摘要和 `runtime_files.atomic_text` 分片写盘降低峰值内存。

## Context & Decisions

- **【关键决定】严格完整性空闲证明**：绝不单凭 RSS 偏高结束监督器，必须在宿主与监督器双侧确认无活跃请求、无空闲 CLI、无工具等待且采样期间无新请求（`epoch` 未变）后才回收。
- **【关键决定】零破坏历史摘要兼容**：流式 `_history_key` 必须与旧实现输出完全一致的 SHA-256，保障既有 `session.json` 无缝接续。
- **【重要限制】制品配套同步**：涉及 `agy-candidates/tui-1.5.20/` 改动时必须重建并校验 1.5.20 登记包摘要。

## Risks

- **【交付风险】回收与新请求并发竞态**：如果关闭监督器前未在锁内重验 `epoch` 与工具等待状态，可能误杀刚到达的请求或正在等工具的会话，必须由专项竞态单测锁定边界。

## Acceptance

- A1–A2 验证高 RSS 完全空闲回收、竞态防护、锁外关闭不阻塞及无 `.pyc` 启动；
- A3–A4 验证大正文释放不损工具回填语义、流式摘要逐字节一致与分片写盘异常回滚；
- A5 验证 `cargo test --locked`、AGY 单测与 1.5.20 登记包全绿。

## Next Step

- 当前处于 `planning` 阶段，待前置改动提交后通过 `task.py start 12-09-agy-python-worker-resource-optimization` 启动实施。
