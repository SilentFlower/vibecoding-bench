# 旧三镜像包退役与历史重建归档

> 归档说明：原 `vibebench-{orchestrator,worker,sidecar}` 三镜像发布入口已退役（`.github/workflows/docker-publish.yml` 仅留 `LEGACY_IMAGES_RETIRED` 提示）。当前正式 control/account 两镜像的构建、手动发行、签名与在线更新合同由 [platform-online-update.md](../platform/deploy/platform-online-update.md) 所有；仍在运行的 sidecar / worker 脚本契约见 [worker-sidecar-contract.md](../platform/deploy/worker-sidecar-contract.md)。

## Scenario: 旧三镜像包精确退役

### 1. Scope / Trigger

- 仅清理 `SilentFlower/vibecoding-bench` 关联的 `vibebench-orchestrator`、`vibebench-worker`、`vibebench-sidecar` 三个 container 包及其全部版本时适用。
- `main` 与 `flower2api` 的 `docker-publish.yml` 只保留 `LEGACY_IMAGES_RETIRED` 失败提示和 `contents: read`。历史三镜像 matrix、`latest`/短 SHA 发布及公开包操作已退出当前流程。

### 2. Signatures

- `python3 deploy/flower2api/legacy_packages.py --output <新文件> --reference-evidence <核验JSON>` 默认预览。
- 应用追加 `--apply --plan <预览JSON> --plan-run <运行ID> --plan-sha256 <64位小写hex>`。
- 入口 `.github/workflows/ghcr-legacy-cleanup.yml` 仅 `workflow_dispatch` 且限定本仓 `flower2api`，`apply` 缺省 `false`。任务申请 `contents: read`、`actions: read`、`packages: write`，使用 `GITHUB_TOKEN`。
- REST 只请求固定 `api.github.com`：`GET|DELETE /users/SilentFlower/packages/container/<白名单名>`、版本分页及本仓 Actions 来源核对。

### 3. Contracts

- 保护集固定为 `vibebench-v3-control/account` 及 `flower2api-control/account`；目标路径由固定白名单生成。
- 部署核验文件为 `deploy/flower2api/legacy-package-reference-evidence.json`，`schema_version=1`、`checked_at` 为带时区时间、`container_count` 为非负整数、`legacy_references=[]`，`protected_packages` 与保护集顺序相同。读取时限 24 小时。
- 预览完整核对 owner、container 类型、关联仓库、正整数包 ID、全部版本 ID/name/tags 和 `version_count`。分页最多 100 页、每页 100 项；响应预算 4MiB、单请求 30 秒，携认证重定向拒绝。
- 冻结计划包含 `schema_version`、`repository`、完整 `revision`、`reference_evidence_sha256` 及三个包快照。规范摘要使用 UTF-8、`sort_keys`、紧凑分隔、`ensure_ascii=false`、`allow_nan=false`。
- 应用要求本仓同一源码、`flower2api`、规范清理工作流的成功 `workflow_dispatch` 预览，重建完整计划一致后逐项再核验。先记录 204 删除事实，再核对 404；只有完整三项成功才标 `completed`。
- 旧发布 queued/in_progress/waiting/pending/requested 运行均须为零。`main` 默认注册与 `flower2api` 源码分别核对，清理执行保持串行且 `cancel-in-progress=false`。
- 收据记录 `plan_sha256`、`status`、`deleted` 与 `failed`。部分失败停止后续项并保留已完成事实；日志不输出令牌、远端错误正文或宿主秘密。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 403、不可见 404、错误 owner/仓库/类型 | 预览失败，零删除 |
| 宿主引用非空、核验过期/未来、旧发布在途 | 停止操作 |
| 来源、SHA、摘要或任一包/版本漂移 | 全量核对失败，零删除 |
| 第二项删除失败 | 第一项正向收据保留，后续项停止 |
| DELETE=204 且随后 GET=404 | 记录该项已删除并复查 |
| 正式保护包或任意其他路径 | 白名单拒绝 |

### 5. Scenarios and Examples

- 正常：先 `gh workflow run ghcr-legacy-cleanup.yml --ref flower2api -f apply=false`，核对 `legacy-package-preview`；同源码提供准确 `plan_run` 和 `plan_sha256` 再应用，核对 `legacy-package-receipt`。
- 边界：缺 `read:packages` 或包 admin 权限时保存真实权限失败，由权限核验决定后续操作。
- 错误用法：把未授权 GET 的 404 当作已删除，或继续运行旧 `docker-publish` 发布三件套。正确处理：要求本次 204 正向记录及复查，正式镜像发行使用 `v3-release.yml`。

### 6. Tests Required

- `python3 -m unittest discover -s deploy/flower2api -p test_legacy_packages.py`：默认只读、403/404、归属与版本漂移、保护包、来源冻结、核验时效及部分删除。
- `test_system_workflow` 及 `actionlint`：受信手动分支、默认预览、精确权限、输入经环境传递、串行清理及旧入口零发布能力。
- 实际外部操作按任务 `release.md` 核对包权限、身份、计划摘要、204 删除与 404 复查，全部完成后才关闭任务。
