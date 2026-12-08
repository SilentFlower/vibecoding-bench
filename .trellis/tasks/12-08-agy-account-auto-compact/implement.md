# Implement — AGY 账号级自动压缩阈值

## 前置条件

- [x] 前置任务 `12-08-agy-v2-session-error-hardening`（含 1.5.9 退役）已提交为 `ce05235ea`（测试修正 `ed58c3d41`），在其之上开始。
- [x] 断网确认 AGY 1.5.20 对超过上下文窗口的值（`5M`）正常启动并应答，网关不另设上限（见 design §1）；非法值由网关与监督器在起进程前拒绝。

## 实施顺序

1. **内核**（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`）
   - [x] `interactive.py`：`Terminal` 增加 `compact` 参数并写入环境；`Conversation`、`_resume_seed()` 传递并记录 `compact`；增加能力常量。
   - [x] `tui_supervisor.py`：读取并校验 `auto_compact_override`；复用判定加入阈值比较，`required_actor` 例外；诊断字段 `auto_compact_override`、`compact_restart`。
   - [x] 单测：`deploy/flower2api/test_agy_artifact.py`（现有 V2 内核单测所在）覆盖取值校验、环境变量注入、阈值变化换进程、待回填工具批次不换进程。另新增 `auto_compact.py` 承载校验并作为内核能力文件。
2. **编排器**
   - [x] `agy_environment.py`：镜像标签 + 内核能力 → `agy_auto_compact_protocol=1`。
   - [x] `test_agy_kernel_selection.py`：有/无能力位两种绑定。
3. **网关**
   - [x] 迁移（SQLite、PostgreSQL、迁移登记表）。
   - [x] 账号模型、`account_store.rs` 读写、管理接口校验与规范化。
   - [x] `runtime_transport.rs` 绑定字段与 V2 私有信封字段；`agy_contract.rs` 相应结构。
   - [x] 单测：取值校验矩阵、局部更新保留、非 AGY 拒绝、能力位缺失时信封逐字节不变、迁移重跑幂等。
4. **管理页**
   - [x] `apps/web/src/api.ts` 类型；`Accounts.vue` 输入框、校验、回读。
   - [x] `deploy/flower2api/verify_agy_accounts_ui.py` 增加保存、回读、非法输入、390px 用例；`verify_request_detail_design.py` 核对诊断阈值与换进程标记。
5. **回环与制品**
   - [x] `deploy/flower2api/verify_agy_native_loopback.py` 增加 `--auto-compact` 用例：环境变量注入、未配置不注入、能力位缺失、改值后下一轮换进程且零 409、待回填工具批次期间改值。
   - [x] 按 `c6c64304b` 流程同步 `agy_kernel_release.py` 登记摘要、归档长度、SHA-256 与 `deploy/flower2api/SYSTEM-UPDATES.md`。
   - [x] 账号镜像 Dockerfile 增加标签 `vibebench.agy-auto-compact-protocol=1`。
6. **规格**
   - [x] `.trellis/spec/gateway/backend/service-architecture.md`：在进度提示合同旁新增「AGY 账号自动压缩阈值」小节（字段、能力位、校验矩阵、换进程规则、测试要求）。
   - [x] `.trellis/spec/gateway/backend/settings-database.md`：迁移登记。
   - [x] `.trellis/spec/orchestrator/backend/account-runtime-v3.md`：能力位与内核行为。

## 验证命令

```bash
cd services/gateway && cargo test --locked --lib service::gemini && cargo test --locked --lib store
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s services/orchestrator -p 'test_agy*.py'
npm --prefix apps/web run build
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image <账号镜像> --loader-root /lib/x86_64-linux-gnu --auto-compact --capture-off
.venv/bin/python deploy/flower2api/verify_request_detail_design.py
.venv/bin/python deploy/flower2api/verify_agy_accounts_ui.py
.venv/bin/python deploy/flower2api/test_agy_artifact.py
```

## 回滚点

- 内核改动与制品哈希同一提交；网关迁移单独可回滚（列保留无害）。
- 能力位未打开前，网关和管理页改动对线上请求无影响，可先合入。
