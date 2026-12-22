## 技术方案设计：项目超大源码文件模块化拆分与单测外置清理

### 1. 现有约束与真实锚点
- 目标第一梯队文件（实测 2026-12-22）：
  - `services/gateway/src/service/gemini.rs`（23,560 行：生产 ~9.5k + 84 处分散 `#[cfg(test)]` ~14.0k；已有子目录 `services/gateway/src/service/gemini/`）
  - `services/gateway/src/service/gateway.rs`（19,685 行：生产 L1–9362 + 末尾 `#[cfg(test)] mod tests` L9363–19685）
  - `services/orchestrator/main.py`（15,622 行：373 个顶层定义、127 个 FastAPI 路由；被 `test_*.py` 通过 233 个 `main.<attr>` 引用和 71 个 `patch(main.<attr>)` 动态打桩）
- 打包与发布硬约束（实证核对）：
  - `images/v3/Dockerfile` 与 `images/v3/Dockerfile.dockerignore` 对 Rust 递归包含 `cc2api/src/**`，对 Python 仅包含顶层 `orchestrator/*.py`（及 `orchestrator/agy_runtime/**`）；`services/orchestrator/Dockerfile` 同样使用 `COPY *.py /app/`；
  - `deploy/flower2api/system_release.py::component_content()` 对 `control` 递归计算 `cc2api/src` 和 `orchestrator`，对 `account` 使用精确文件白名单（不含 `main.py`）；
  - 严禁改动或移动 `deploy/flower2api/system_release.py` 中已登记哈希的数据库迁移文件；
  - 纯结构重构，**严禁夹带任何业务逻辑变更**。

### 2. 方案对比（最简可行方案 vs 完整重构）
| 维度 | 方案 A：原路径兼容分模块 + 扁平 Python 顶层子模块（推荐） | 方案 B：引入独立 crate / Python 子包 + 全面改写调用方与测试 |
| --- | --- | --- |
| 核心思路 | Rust 在原模块子目录（`gemini/`、`gateway/`）拆 `tests/*.rs` 与职责子模块，父文件以 `mod` + `pub(super)` + 原路径 `pub use` 聚合；Python 在 `services/orchestrator/` 拆顶层 `main_*.py` 并以动态查 `main` 模块属性保持全部 71 处测试 `patch(main.*)` 穿透 | 改目录层级、改 Dockerfile/dockerignore 白名单、改写 200+ 测试 import/patch |
| 改动范围 | `services/gateway/src/service/gemini.rs` + `gemini/**`、`gateway.rs` + `gateway/**`、`services/orchestrator/main.py` + `main_*.py` | 涉及 Dockerfile、CI、打包白名单与几十个既有测试文件 |
| 优点 / 风险 | 零外部符号破坏、零打包白名单改动、零迁移哈希触碰、单 Wave 可独立编译验证与回滚 | 极易引入打包漏文件、循环导入与大面积测试误伤 |
| 取舍结论 | ✅ 推荐 | ❌ 引入不必要的打包与测试改写风险 |

### 3. 精确拆分结构与符号契约

#### Wave 1：`services/gateway/src/service/gemini.rs` → `gemini/` 子目录
1. **单测外置**：通过精确语法提取全部 84 处 `#[cfg(test)]` 项至 `services/gateway/src/service/gemini/tests/`（`mod.rs` + 按功能域拆分的测试子模块，每文件 ≤2,200 行，通过 `use super::super::*;` 访问父模块私有符号，零改动测试断言）。
2. **生产拆模块**（挂载于 `gemini.rs`，维持外部 `pub` / `pub(crate)` / `pub(super)` 签名与路径 100% 不变）：
   - `gemini/client_context.rs`：客户端会话/CWD/提示词注入与消息体预处理
   - `gemini/continuation.rs`：`HistoryClosure`、`ContinuationClaim`、`ToolRegistry` 与热续接快照校验
   - `gemini/tool_matching.rs`：`ToolBatch`、工具配对、后缀检查与前驱匹配
   - `gemini/planning.rs`：`impl GeminiService` 路由与生成准备规划
   - `gemini/execute.rs`：`generate`、`generate_messages`、`execute`、`replay_response`、`gemini_response` 主执行流
   - `gemini/driver.rs`：`EventReader`、`GeminiOutput`、`drive` 及 TUI/Native 事件判定
   - `gemini/errors_and_disable.rs`：错误映射、鉴权、`models`、PDF 能力门禁、聚合与自动禁用
   - `gemini.rs`：入口聚合、`GeminiService` 结构定义与公开导出（≤500 行）

#### Wave 2：`services/gateway/src/service/gateway.rs` → `gateway/` 子目录
1. **单测外置**：将 `gateway.rs` 末尾 10,323 行 `#[cfg(test)] mod tests` 拆至 `services/gateway/src/service/gateway/tests/`（`mod.rs` + 5–6 个测试主题文件，保留既有 `gateway_rate_limit_tests.rs` 与 `gateway_stream_delivery_tests.rs` 不动）。
2. **生产拆模块**（维持全部 `pub` / `pub(crate)` / `pub(super)` 路径不变）：
   - `gateway/config.rs`：配置结构、`AutoModeClassifierMode`/`CliBgStatusClassifierMode`/`WarmupInterceptType` 与全部 `reload_*` / `default_*`
   - `gateway/count_tokens.rs`：Anthropic & AGY `count_tokens` 校验、估算与转发
   - `gateway/intercept.rs`：预热、自动模式分类器、CLI 后台状态分类器、Assistant Prefill、AGY 辅助路由及模拟响应
   - `gateway/forward.rs`：上游/Native/TUI 转发、被动用量观察、未授权恢复与禁用逻辑
   - `gateway/stream_and_codec.rs`：错误脱敏、响应解压/重编码、`StreamForwardState`、`stable_upstream_stream`、被动限流头解析、`SlotReleaseGuard`、`SlotGuardBody`
   - `gateway/sanitize_and_metrics.rs`：Thinking 清洗、工具屏蔽、消息/负载统计与哈希辅助
   - `gateway/dispatch.rs`：`handle_authenticated` / `handle_request*` / `preprocess_*` / `handle_request_inner` / 准入与会话重写
   - `gateway.rs`：入口聚合、`GatewayService` 定义与构造（≤400 行）

#### Wave 3：`services/orchestrator/main.py` → 顶层 `services/orchestrator/main_*.py`
- 拆分为顶层扁平模块，天然兼容 `COPY orchestrator/*.py ./` 与 `!orchestrator/*.py`：
  - `main_cc2api.py`：`Cc2ApiClient` 及凭据/Profile 同步辅助
  - `main_quota.py`：`QuotaGuard` 及额度格式化/查询辅助
  - `main_runner.py`：`Runner` 及运行侧车辅助
  - `main_sessions.py`：`LoginSession`、`ContinueSession`、`LoginManager`、`ContinueManager`
  - `main_schedulers.py`：`OAuthRefreshScheduler`、`Scheduler`、`WarmupScheduler`
  - `main_routes_accounts.py`：`/api/accounts/*`（非登录）、`/api/cc2api/*`、`/api/agy-accounts/*`、`/api/gateway-accounts/*`
  - `main_routes_login.py`：`/api/accounts/login-drafts/*`、`/api/accounts/login/*` 与 WebSocket
  - `main_routes_runs.py`：`/api/topics*`、`/api/tasks*`、`/api/task-batches*`、`/api/captures/*`、`/api/runs*`、`/api/run-continue*`、`/api/summary`
  - `main_routes_projects.py`：`/api/project-*` 路由与项目准入/停止辅助
  - `main_routes_environments.py`：`/internal/v3/*`、`/api/terminal-ticket`、`/api/environments*` 及 `_v3_environment_summary`、`_transport_install_blocked`
  - `main.py`：环境配置、Pydantic 模型、DB、全局单例、`lifespan`、认证中间件、`/api/auth/*` & `/api/settings/*` 及所有原符号 re-export 与路由挂载
- **Patch 穿透不变量**：拆出模块在运行期通过 `_m()`（返回 `sys.modules['main']`）访问 `main` 上会被测试 monkeypatch 的可变全局依赖与跨模块辅助函数，不静态值拷贝；路由模块导出 `register_routes(app)` 或在 `main.py` 绑定同名路由函数，保持所有 233 个 `main.<attr>` 引用和 71 个 `patch(main.<attr>)` 零修改全部通过。

### 4. 风险控制与回滚路径
- 单 Wave 原子推进：每完成一个大文件的「测试外置 → 生产拆模块」后立刻运行全套对应语言测试（`cargo test` / `cargo clippy` / Python 全量 `unittest`），确认零告警、零失败后再推进下一个文件；
- 拆分子模块若与既有 `test_*.py` 产生循环导入或 patch 隔离问题，立即按 `_m()` 动态查表法则修正，绝不通过篡改测试断言来迁就重构；
- 若 `.trellis/spec/` 中存在具体文件路径引用（如旧行号或旧路径），同步经 `ftl spec lint` 核验。

### 5. 真实行为验证计划
- Rust：`cargo test --manifest-path services/gateway/Cargo.toml` 全量通过（测试总数只增不减，确认零遗漏任何 `#[test]`）；`cargo clippy --manifest-path services/gateway/Cargo.toml --all-targets` 零新增告警；
- Python：全量运行 `services/orchestrator/test_*.py` 与 `deploy/flower2api/test_system_release.py`、`test_system_workflow.py`、`test_system_build_cache.py`；
- 前端与规范：`npm --prefix apps/web run build`、`ftl spec lint` 0 错误；
- 写后审查：运行 `ftl loop red-team start --mode diff` 核查零业务逻辑漂移、零测试丢失、零打包漏项。
