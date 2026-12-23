# AGY 1.5.20 物理清理与账号镜像瘦身（阶段 2）

## 执行前置条件（必须先满足）
1. `12-22-agy-1520-retire-phase1-oauth-161` 已完成合并并随正式版本发版；
2. 全部生产节点均已升级至包含阶段 1 的发行版本（全部账号已收敛至 `1.6.1-v2`）；
3. 生产节点已按同协议流程完成独立宿主 `system_updater` 源码刷新（`upgrade_system_updater.py`），确保宿主机本地副本已包含放宽后的 `agy_auth.py` / `manage.py` / `system_update_host.py`，避免离线包降级路径仍拒收纯 `1.6.1` 清单。

## 目标
- 物理移除账号镜像、CI 制品链、构建清单与源码中仅用于过渡的 `agy-1.5.20` 执行体与兼容标签，使账号镜像瘦身约 **281 MB**，彻底收口为纯 `1.6.1` 单执行体交付。

## 范围边界
- **本轮做**：
  - `images/v3/Dockerfile` 与 `images/v3/Dockerfile.dockerignore`：移除 `agy-1.5.20` 复制、SHA-256 校验及 `V3_AGY_NATIVE_CANDIDATE_*` 构建参数与 `vibebench.agy-runtime-1520-candidates` 标签；`vibebench.agy-auth-source-sha256` / `vibebench.agy-runtime-source-sha256` 切至 `1.6.1` 摘要。
  - `.github/actions/flower2api-agy-artifact/action.yml`、`.github/workflows/v3-build.yml`、`.github/workflows/v3-release.yml`、`deploy/flower2api/agy_artifact.py`、`deploy/flower2api/manage.py`：CI 仅下载并暂存官方 `agy-1.6.1`，发布清单 `agy_auth` 指向 `1.6.1` 并省略 `agy_native_candidate`（保留读侧对历史 `1.5.20`/`1.5.9` 清单的兼容加载）。
  - 清理阶段 1 残留的 `1.5.20` 过渡放行代码（如 `agy_environment.py` 旧 `1.5.20` 滚动过渡放行、`agy_runtime` 内部 `1.5.20` 分支与 `agy-candidates/tui-1.5.20/` 目录按需整理），保留最小必要的历史回执/账本只读兼容。
  - 同步更新 `verify_agy_images.py`（断言 `/usr/local/bin/agy-1.5.20` 不存在）、相关部署单测、`SYSTEM-UPDATES.md` 与活规范。
- **本轮明确不做**：不删除历史数据库记录或要求存量老 `consumer` RT 重新授权（仍由 `agy-1.6.1` 按原槽位无缝刷新）。

## 验收标准
1. 账号镜像内不含 `/usr/local/bin/agy-1.5.20`（`verify_agy_images.py` 强制断言缺失），镜像体积缩减约 281 MB；仅打包官方 `agy-1.6.1` 与单 `1.6.1-v2` 登记包。
2. 正式发布清单中 `agy_auth` 指向 `1.6.1`、无 `agy_native_candidate` 字段，且 `system_release.py` 仍将 `REGISTRATION_SHA256` 纳入账号 `content_sha256`。
3. 刷新过宿主源码的阶段 1 宿主更新器可同时通过在线 GHCR 与离线包（`v3-images.tar.gz`）平滑升级至阶段 2；历史 `1.5.20`/`1.5.9` 发行清单仍可被新版只读加载。
4. 全套 Python / 部署 / 工作流 / Rust 单测及 `verify_agy_images.py` 断网探针实跑通过。
