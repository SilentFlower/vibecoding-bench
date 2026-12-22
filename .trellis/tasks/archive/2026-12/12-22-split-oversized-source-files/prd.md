# 项目超大源码文件模块化拆分与单测外置清理

## 目标
- 按职责边界分批拆分项目内严重膨胀的单体源码文件（先外置巨量内联单测、再按业务子域拆出子模块），降低维护与并行协作冲突成本，同时严格保持既有行为、对外 API、构建/镜像白名单与迁移哈希零回归。

## 实测大文件基线（2026-12-22，排除第三方库与归档）
- **第一梯队（>10,000 行，优先处理）**：
  - `services/gateway/src/service/gemini.rs`（23,127 行：生产 ~9.4k + 内联单测 ~13.7k）
  - `services/gateway/src/service/gateway.rs`（19,676 行）
  - `services/orchestrator/main.py`（15,659 行）
- **第二梯队（4,000–10,000 行，按需分波次推进）**：
  - `services/gateway/src/service/runtime_transport.rs`（9,381 行）、`services/gateway/src/handler/router.rs`（6,941 行）、`services/gateway/src/service/account.rs`（6,694 行）、`services/gateway/src/service/rewriter.rs`（5,630 行）、`services/gateway/src/service/tui_sender.rs`（4,794 行）、`services/gateway/src/service/agy_account.rs`（4,772 行）、`services/gateway/src/service/native_runtime.rs`（4,307 行）、`services/orchestrator/account_runtime.py`（4,219 行）
- **第三梯队（3,000–4,000 行及大组件/大测试，视前两梯队收益按需跟进）**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`（3,804 行）、`images/account/tui_session.py`（3,688 行）、`services/gateway/src/service/tui_native_drain.rs`（3,386 行）、`services/gateway/src/service/diagnostics/agy.rs`（2,922 行）、`apps/web/src/components/Accounts.vue`（~2.6k 行）等

## 范围与关键约束
- **纯结构重构，严禁夹带业务逻辑变更**：拆文件不改功能语义，便于逐批独立评审与回滚；单波次只拆 1–2 个大文件并独立验证提交。
- **两步拆法**：
  1. 先把 Rust 文件尾部巨量 `#[cfg(test)]` 拆至同模块子目录 `tests.rs` / `tests/*.rs`（如 `gemini/tests/...`），立刻砍掉 50%–60% 体积且风险最低；
  2. 再按真实职责子域拆分子模块（Rust 用 `mod foo;` + `pub(super)`，Python 用清晰子模块 + `main.py` 路由聚合），不造过度碎片的空壳抽象。
- **平台硬约束不可破坏**：
  - 严禁改动或移动 `deploy/flower2api/system_release.py` 中已登记哈希的数据库迁移文件；
  - 拆分 `services/orchestrator/`、`images/account/`、`agy_runtime/` 新增 `.py` 文件时，须同步核对 `images/v3/Dockerfile` 的 `COPY` 白名单、`system_release.py::component_content()`、`agy_kernel.py` 与登记包构建；
  - 优先安排在当前并行功能改造（`1.5.20` 退役、`2.1.354` ToolSearch 路线 B）收尾后启动，避免大范围移动代码引发合并冲突。

## 验收标准
1. 第一梯队 3 个超万行文件完成拆分后，单个生产源文件控制在合理体量（建议目标 ≤1,500–2,000 行/文件，内联巨量测试全部外置到独立测试子模块）。
2. 全量 `cargo test`、`cargo clippy`、Python `unittest`、前端构建及 `deploy/flower2api/test_system_release.py` / `test_system_workflow.py` 全部通过且零行为回归。
3. `.trellis/spec/` 中若引用被拆出的旧文件路径，经 `ftl spec lint` 检查并同步修正至新路径。
