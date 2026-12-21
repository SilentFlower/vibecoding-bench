# 实施与验证计划：AGY 账号「减少子代理调用」开关

## 实施前检查

- 确认另一窗口当前改动已提交且工作区干净，再执行 `python3 ./.trellis/scripts/task.py start 12-09-agy-subagent-prompt-setting`。
- 对照参考提交 `7d0dc71d5`（CC 侧 `claude_subagent_prompt`）与 `24a1a5c59`（AGY 侧 `agy_progress_prompt`），保持命名、校验、文案与降级语义完全一致。

## 实施顺序

1. **数据库与模型层（R1）**：
   - 新增 `services/gateway/src/store/agy_subagent_prompt_schema.rs`，注册到 `database-migration-registry.json`、`database_migrations.rs`、`store/mod.rs`；
   - 更新 `model/account.rs`、`store/account_store.rs` 及相关结构体初始化点；
   - 补齐 SQLite + PostgreSQL 迁移单测。
2. **管理 API 与前端 UI（R2、R3）**：
   - 更新 `services/gateway/src/handler/router.rs` 的创建/更新/读取/平台隔离校验并补单测；
   - 更新 `apps/web/src/api.ts` 与 `apps/web/src/components/Accounts.vue`（表单控件、默认值、`agyFormKeys`、详情展示）。
3. **网关能力协商与 AGY 1.5.20 内核（R4、R5）**：
   - 在 `runtime_transport.rs`、`agy_runtime.rs`、`gemini.rs` 接入 `agy_subagent_prompt_protocol` 与主轮过滤；
   - 在 `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`（`progress_prompt.py`、`system_prompt.py`、`tui_supervisor.py`、`supervisor.py`、`capture.py`）实现组合投影、能力宣告与 `effective_subagent_prompt` 会话冻结；
   - 补齐多组合与边界单测。
4. **制品重建与规格同步**：
   - 重建 AGY 1.5.20 登记包，同步 `services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md` 与 `deploy/flower2api/system_release.py`（如有校验项）；
   - 更新 `.trellis/spec/gateway/backend/settings-database.md`、`.trellis/spec/gateway/backend/service-architecture.md` 和 `.trellis/spec/orchestrator/backend/account-runtime-v3.md`。

## 验证命令

### 网关（`services/gateway`）

```bash
cargo fmt --check
cargo test --locked --lib store::database_migrations
cargo test --locked --lib handler::router
cargo test --locked --lib service::gemini
cargo test --locked --lib service::runtime_transport
cargo test --locked --test agy_sender_test
cargo test --locked
```

### 前端（`apps/web`）

```bash
npm run build
```

### AGY 1.5.20 制品与监督器（仓库根目录）

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_agy_artifact.py'
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s services/orchestrator -p 'test_agy_kernel_selection.py'
.venv/bin/python -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$AGY_REGISTRATION_TEST_DIR"
```
