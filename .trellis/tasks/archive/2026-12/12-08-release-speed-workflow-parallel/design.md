# 发行三期提速设计

## 总体取舍

- 保持单个 `release` job（`ubuntu-24.04`，4 核）。镜像体积为 GB 级，拆成多个 job 需要在 job 之间搬运镜像，且私有仓库按分钟计费；在同一 job 内用后台进程并发，零额外机器与分钟成本。
- 每一项改动都输出阶段耗时事件（沿用 `manage.py` 已有的 `{"event": ...,"seconds": ...}` JSON 行），新旧发布逐段对照；实测无收益的项回退，不为提速牺牲验收内容。

## R1 关键路径并行

1. **合同单测后台化**：`verify_database_definitions.py` 和 `verify_release_tests.py` 在准备好虚拟环境后以后台进程启动，与缓存准备、AGY 产物和镜像构建同时进行。在「登录 GHCR」之前的独立步骤 `wait` 收口：任一失败即失败退出，日志原样输出，保证失败发生在任何推送与签名之前。
2. **两个角色并发封装**：`manage.py build` 在 `compiled-artifacts` 导出后，`control` 与 `account` 两个 `docker buildx build` 同时启动（同一 builder、各自缓存 scope、各自标签）。任一失败时终止另一个并报错；两者都成功后再按原顺序 `inspect` 并写清单，清单内容与串行版本逐字段一致。本地无 Buildx 时保持串行。
3. **两项验收并发**：AGY 镜像验收（`verify_agy_images.py`，以等待为主，不需要 GHCR 凭据）在构建后转入后台，不带签名与令牌环境；随后登录 GHCR 并在前台运行旧库演练（`verify_database_compatibility.py`，CPU 密集，需要拉取旧镜像）。演练结束后收口 AGY 验收，任一失败都在推送与签名前终止。两者使用未命名容器和各自临时目录，不共享状态。
4. **后台收口方式**：后台子 shell 用 `|| status=$?` 捕获退出码，先写 `<名称>.status.tmp` 再改名为 `<名称>.status`，输出写 `$RUNNER_TEMP/<名称>.log`；收口步骤最长等 1800 秒，原样输出日志和 `flower2api-background-wait` 事件，状态不为 0 即失败。本机实测发布单测不写任何源码快照目录，与构建快照并行不影响源码摘要和 `dirty_worktree`。

## R1.1 旧库演练分级（用户决定）

- `verify_database_compatibility.py` 新增选择规则：候选的 `data_contracts(REPO)` 与受信目录中最新一个已签名发行的 `data_compatibility.{bench,gateway}.contract` 完全一致时，只验证最近 4 个历史发行（`--workers 4` 一波）；任一库合同不同、最新发行缺少合同字段或比对失败时验证全部 8 个。
- 覆盖策略（`contracts_unchanged` / `full`）和实际来源数写入 `flower2api-database-complete` 事件。`database-compatibility.json` 不新增字段：已部署实例的更新器用 `validate_migration_evidence` 精确比对字段集合，新增字段会让旧实例拒绝新发行。本地 `--history-root` 测试同样适用该规则。
- 签名清单的 `rollback_compatible` 只取实际来源合同，实例端 `_migration_path` 要求合同不同的原版本出现在来源中。因此合同不变的发行不再覆盖 5～8 个版本前且合同不同的实例直接升级，这正是用户接受的代价；这类实例可先升级到合同变化的那一版（它与当时最新发行合同不同，必然全量演练 8 个）。近期登记约每 5～7 个发行变一次，大多数发行可走 4 个来源。

## R2 缓存拆分

- **Cargo 缓存键去掉源码哈希**：`flower2api-build-cache/action.yml` 的缓存键当前为「配方 + 依赖 + 源码（`services/gateway/src/**`、`apps/web/**`）」。Release 构建中网关 crate 的源码一变就整体重编，按源码区分的缓存条目不会被复用，却让每次发布都在 job 结束时提取并保存约 57 秒。改为「配方 + 依赖」，依赖不变时命中缓存并跳过提取与保存；恢复前缀与旧键兼容规则保留。
- **项目库大层（待定，未实施）**：`control` 的 `COPY --link project_library`（715 MB）每次从 GHA 缓存拉取约 55 秒。GHCR registry 缓存需要把登录 GHCR 移到构建之前，并新增一个缓存镜像包；导出到 Docker 时两种缓存都要下载同一层，收益只取决于带宽差，且两角色并发后 account 已与 control 重叠。是否实施等用户决定，或等首轮实测逐段耗时后再评估。

## R3 Rust 链接提速

- 无需改动：在 `rust:1.96.0-slim-bookworm` 中实测 `rustc --print link-args` 已包含 `-fuse-ld=lld` 与自带 `gcc-ld`，x86_64 Linux 默认就用 rust-lld。Dockerfile 与 Cargo 配方保持不变。

## 兼容与回退

- 所有改动集中在 `.github/workflows/v3-release.yml`、`.github/actions/flower2api-build-cache/action.yml`、`deploy/flower2api/manage.py`、`deploy/flower2api/verify_database_compatibility.py` 及对应测试、运维手册与规格。签名、发布、清单 schema、证据格式与验收脚本的判定内容不变（演练分级除外）。
- 每项独立可回退：并行化回退为串行，缓存键可恢复源码哈希，演练分级可把 `UNCHANGED_SOURCES` 设为 8。
