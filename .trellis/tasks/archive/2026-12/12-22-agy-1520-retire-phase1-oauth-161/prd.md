# AGY 1.5.20 内核逻辑退役（阶段 1）与 OAuth 管理全面统一至 1.6.1

## 目标
- 在保证现网老版 `system_updater` 在线平滑升级且存量老账号零强制重授的前提下，将 AGY 请求内核收口为唯一现役 **`1.6.1-v2`**，并将 OAuth 授权/重授、令牌刷新、账号核验、模型目录与额度查询全面统一由 **`agy-1.6.1`** 执行。

## 范围边界
- **本轮做**：
  - 登记包收口为单一 `1.6.1-v2` 现役内核，`1.5.20-v2` 纳入已退役预设；唤醒、重建、滚动更新与跨节点导入自动收敛存量 `1.5.20-v2` 环境至 `1.6.1-v2`；
  - 编排器与 `account-sender` 双侧禁止登记、选型及派发 `1.5.20` 内核，同时保留历史 `1.5.20` 盘面只读识别与中央网关对过渡期远端 SSH 节点 `1.5.20` V2 回执的兼容读取；
  - `agy_auth.py` 全量管理链路（新建/重授 OAuth、刷新、导入、核验、查用量）固定走 `agy-1.6.1 --no-server`；新建与重授统一走 `1.6.1` Unified OAuth，存量非 unified 标准 `consumer` RT 沿普通槽位无缝刷新与核验；
  - 新版 `manage.py` / `agy_auth.py` / `system_release.py` 放宽读侧校验以接受 `1.6.1` 作为 `agy_auth` 并允许省略 `agy_native_candidate`，为阶段 2 物理移除 `agy-1.5.20` 解锁；
  - 前端账号页下线 `1.5.20-v2` 选项与新建 OAuth 内核选择框，存量 `1.5.20` 标示已退役；更新相关单测、离线验收脚本与文档。
- **本轮明确不做**：
  - 不物理删除 `images/v3/Dockerfile` 与 CI 中的 `agy-1.5.20` 执行体及过渡清单/标签（留作阶段 2，待线上节点升级过本版后清理以防老 `system_updater` 拒收）；
  - 不迁移/重命名 `agy-candidates/tui-1.5.20/` 目录或改动 `agy_runtime/*.py` 内部逻辑（零改动保持 `1.6.1-v2` 修订号不变且避免与工作区未提交修复冲突）；
  - 不做 CC `2.1.354` ToolSearch 路线 B（下一项独立任务紧接执行）；不修改 `platform-release.json` 或触发发版。

## 验收标准
1. `prepare_registration()` 两次确定性重建产出唯一 `1.6.1-v2` 单内核登记包，且 `REGISTRATION_BYTES` / `REGISTRATION_SHA256` / `REGISTRATION_KERNELS` 精确一致。
2. 编排器 `stage()`、`prepare_preset()`、`configured_paths()` 与发送器 `controller_identity()`、`apply_capacity()` 均拒绝 `1.5.20`；历史 `1.5.20-v2` 盘面仍可只读解析并在唤醒/重建/迁移导入时自动收敛至 `1.6.1-v2`（跨二进制不复用旧 `upgrade.db`，同 `1.6.1` 升级继续保留 `upgrade.db`）。
3. `agy_auth` 所有操作固定使用 `agy-1.6.1 --no-server`：新建与重授 OAuth 走 `login --no-browser` + `-unified` 槽位（单套餐自动确认，无/多套餐拦截）；存量标准 consumer RT 与 Unified RT 分别走常规/`-unified` 槽位正常刷新、核验与查用量；升级前遗留的 `1.5.20` `reconcile` 授权/刷新操作仍可正确按原槽位恢复对账。
4. 网关路由与 `oauth_flow` 拒绝 `1.5.20-v2` 预设、默认采用 `1.6.1-v2`；中央网关诊断与响应流继续兼容读取过渡期未同步远端 SSH 节点的 `1.5.20` V2 回执；存量 `agy:1.5.20:native` 能力快照在常规刷新时自动升至 `agy:1.6.1:native`。
5. 新版 `auth_asset_identity()` / `manage.py::inspect_images()` 同时通过当前 Phase 1 过渡清单（带 `1.5.20` 兼容底座）与未来 Phase 2 纯 `1.6.1` 清单校验；前端移除 `1.5.20-v2` 选项并正确展示已退役标识。
6. 受影响的 Python 单测、Rust 网关单测与前端构建/类型检查全部真实跑通且零回归。
