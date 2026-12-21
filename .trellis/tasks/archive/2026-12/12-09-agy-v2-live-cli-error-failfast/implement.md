# 实施计划：AGY V2 实时识别 CLI 执行错误

## 0. 开工前

1. `git status --porcelain --untracked-files=no` 为空才继续；有已跟踪改动（另一个窗口在改）时停下确认。
2. `git fetch origin && git rebase origin/flower2api`（规划时本地落后 1 个提交）。rebase 后重新核对 `interactive.py`、`tui_supervisor.py`、`token_relay.py`、`diagnostics/agy.rs` 的锚点与本设计一致。
3. 核对 `12-08-agy-v2-session-error-hardening` 是否有未提交的同文件改动；有则先对齐，登记包放到最后统一重算。

## 1. 内核候选（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`）

1. `interactive.py`：拆出 `_executor_line(line)`；`AttemptDiagnostics.failure()` 改用它并增加 `relay_refused=False`，原有断言保持通过。
2. `interactive.py`：新增常量 `LIVE_ERROR_POLL_SECONDS`、`EXECUTOR_SETTLE_SECONDS`，新增 `_ExecutorWatch` 与通用错误卡判定。
3. `interactive.py`：`Conversation` 保存 `relay`；`ask`、`resume_tools` 创建 watch；`_wait` 接入 `watch.check()`，400 错误卡核对去掉 `owner` 门槛并改用 watch 提供的坐标；投影正文或工具起始时通知 watch。
4. `token_relay.py`：`refusals` 与 `refused_since()`。
5. 不改 `tui_supervisor.py`，除非 rebase 后的收口路径需要透传 relay（预期不需要）。

## 2. 单测（`deploy/flower2api/test_agy_artifact.py`，沿现有子进程程序写法）

- 分类：重试行、各传输标记、provider 状态、400、`invalid_grant`、未知终态、`context canceled`、`model output error:`。
- watch：坐标后的终态行 + 新错误卡立即失败；无卡宽限后失败；宽限内有新输出撤销；旧行与旧 `Error ID` 不触发；cursor 为 `None` 后出现新日志文件从头读；坐标指向旧文件后出现新文件；inode 变化放弃；残行跨两次读取。
- B1：400 行先到、卡片后到 → `ModelInputError` 字段一致；只有 400 行 → 宽限后 `agy_tui_native_error` 且 `provider_rejected_input`。
- B2：`owner` 为空时错误卡与终态行仍触发。
- relay：拒绝分支记录时间；`refused_since` 边界；令牌类终态行归因为 `managed_credential_unavailable`。

## 3. 网关与前端

- `services/gateway/src/service/diagnostics/agy.rs` 白名单 + 单测。
- `apps/web/src/components/RequestDiagnostics.vue` 文案。

## 4. 离线回环（真实 AGY 1.5.20）

在 `deploy/flower2api/verify_agy_native_loopback.py` 新增 `--executor-errors` 场景（与现有互斥组并列），合成上游按轮次返回：

| 用例 | 期望 |
| --- | --- |
| 工具续轮上游 401 终态 | 约 5 秒内公开错误，诊断 `provider_authentication`/401，续轮回执按现有恢复规则 |
| 新轮上游 503（重试耗尽） | CLI 重试结束后约 5 秒内失败，`provider_unavailable` |
| 429 一次后 200 | 正常出字，不提前失败 |
| 快照剩余不足 60 秒触发 CLI 刷新 | relay 回 400，CLI 写终态行，本轮约 5 秒内失败，`managed_credential_unavailable` |
| 上游首字延迟 20 秒 | 正常出字 |

同时记录真实终态行原文形状（脱敏）用于核对分类正则；若 relay 拒绝后 CLI 不写终态行，停止并回到规划。

## 5. 制品、合同与规格

1. `deploy/flower2api/agy_artifact.py prepare-registration` 重建登记包，更新 `services/orchestrator/agy_kernel_release.py` 摘要、长度，`deploy/flower2api/SYSTEM-UPDATES.md`，以及测试中的登记文件数断言（如有变化）。
2. 规格：`.trellis/spec/gateway/backend/service-architecture.md`「AGY V2 受管刷新与原工具轮缺失」补 relay 拒绝归因与实时检测合同；反重力续轮相关段落补快速失败边界。

## 验证命令

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_agy_artifact.py'
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s services/orchestrator -p 'test_agy_kernel_selection.py'
.venv/bin/python -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$AGY_REGISTRATION_TEST_DIR"
(cd services/gateway && cargo test --locked --lib service::diagnostics)
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --executor-errors --capture-off
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --tool-history-timeout-recovery --capture-off
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_OFFLINE_IMAGE" --continuation-modes
npm --prefix apps/web run build
```

`AGY_OFFLINE_IMAGE` 用本机已有的固定原版离线镜像（如 `flower2api-account:agy-kernel-selection-offline-test`），开工时核对其 CLI 摘要。

## 回滚点

- 第 1、2 步完成即可单独回退内核候选（登记包未重算前线上无影响）。
- 登记包重算与 `agy_kernel_release.py` 必须和内核改动同一提交。
