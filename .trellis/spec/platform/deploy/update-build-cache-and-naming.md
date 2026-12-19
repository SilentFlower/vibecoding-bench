---
applies_to: [deploy/flower2api/**, .github/workflows/**]
triggers: [构建缓存, 有限并发验收]
---

# Flower2API 构建缓存与有限并发验收

## Scenario: flower2api 构建缓存与有限并发验收

### 1. Scope / Trigger

修改共享缓存 action、manage 构建驱动、历史双库演练、工作流名称或组件展示名时适用。操作入口见 [系统更新 SOP](../../../../deploy/flower2api/SYSTEM-UPDATES.md#构建缓存与兼容演练提速)。

### 2. Signatures

- `manage.build(release: str, manifest_path: Path) -> None` 保留原调用方式；`_build_arguments(role: str) -> list[str]` 为两个角色生成受限命令前缀。
- `manage._run_role_builds(commands: dict[str, list[str]]) -> None`：Buildx 下同时封装 control 与 account，逐行加 `[role] ` 前缀转发输出，每个角色成功时输出 `flower2api-build-role` 事件；任一失败抛 `subprocess.CalledProcessError(失败角色退出码, 失败角色命令)`。
- `verify_database_compatibility.verify(manifest: Path, public_key: str, output: Path, *, history_root: Path | None = None, workers: int = 1) -> dict`。
- `verify_database_compatibility._select_sources(sources: list[tuple[dict, bytes]], contracts: dict) -> tuple[list[tuple[dict, bytes]], str]`：返回实际演练来源与 `contracts_unchanged|full`；`UNCHANGED_SOURCES = 4`。
- `python3 deploy/flower2api/verify_database_compatibility.py --manifest <候选清单> --output <新证据> --workers {1,2,4}`。
- `python3 deploy/flower2api/build_cache_key.py images/v3/Dockerfile` 输出 backend 阶段及全局前言的 SHA256。
- `python3 deploy/flower2api/verify_release_tests.py --python <已安装依赖的解释器>` 并行运行三组原发行校验，失败以非零状态退出。
- `verification_resources.VerificationResources(workers: int, *, proc_root: Path = Path('/proc'), interval: float = 1.0)` 为历史演练提供独立的主机资源观测上下文。

### 3. Contracts

- 新缓存选项只读取进程环境：`FLOWER2API_BUILDX_BUILDER`、`FLOWER2API_BUILD_CACHE_SCOPE`、`FLOWER2API_BUILD_CACHE_WRITE`。部署配置文件仍按原 `V3_*` 格式解析。
- builder 与 scope 非空时匹配 `[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}`，write 只接受 `true|false`，默认 false。配置在快照及 Docker 操作前校验。
- 无 builder 使用原 `docker build`；有 builder 使用 `docker buildx build --builder ... --load --progress plain`。scope 为空或缺少 runtime token／results URL 时使用本地缓存。缓存凭据通过 job runtime 提供。
- GHA 层缓存为 API v2，control／account 分 scope，导入与导出分别限两分钟。导出使用 `mode=max,ignore-error=true`。写入同时要求显式 write=true、GitHub Actions、本仓、v3／flower2api ref 及 push／workflow_dispatch 事件。
- 共享 action 位于 `.github/actions/flower2api-build-cache/action.yml`。Cargo registry／git／target 沿 Dockerfile 的三个具名 mount id 和 target 恢复；key 为 `flower2api-cargo-v2-<平台>-<Rust配方>-<依赖>`，不含网关或前端源码哈希：Release 构建中网关源码一变就整体重编，按源码区分的条目从不复用。依赖不变时精确命中，`skip-extraction` 与 Actions cache 均跳过 job 结束时的提取和重存；restore 前缀限定兼容依赖配方，首次切换可回读旧的含源码键。可信手动构建与发布注册保存动作；日常push/PR在代码检查后结束。
- Cargo v2 配方只包含完整 backend 构建阶段和全局前言，依赖摘要继续覆盖 Cargo.toml/lock、vendor、craftls。control/account 阶段的软件包变化不清空 Rust 编译缓存；Rust 基础镜像、编译命令或全局参数变化继续失效。过渡只允许按同一完整旧 Dockerfile 配方回读 v1 前缀。
- 四组校验分别在独立进程执行宿主 test_system*、独立内核交付、编排 test_system_update* 和原额外模块；宿主测试保留 sudo。模块 test_system_workflow 由宿主发现覆盖一次。任一非零退出或进程启动失败均等待其余组收口后整体失败，记录每组耗时及退出码。
- 联合镜像包继续采用流式 gzip，mtime=0、compresslevel=1，完整摘要和离线加载校验沿原合同。压缩收益与包大小变化使用实际样本测量，整体收益由下一次 CI 记录。
- composite 内先注册 Actions cache 保存，再注册 cache-dance 挂载提取，post 按相反顺序提取、保存及回收 builder。只在所有准备成功后向 GITHUB_ENV 激活三个缓存选项；调用方仅容忍缓存准备错误，实际构建与验收错误继续阻断。
- 两镜像继续来自同一受控源码快照，读取实际加载的镜像生成原联合清单，保留来源标签、run／attempt／SHA 与摘要检查。两个角色的标签存在性在任何构建前统一检查；Buildx（命令前缀为 `docker buildx`）下 `compiled-artifacts` 导出后并发封装 control 与 account，两者只共享只读快照和编译产物。任一失败、启动异常或中断都先 terminate 其余构建（30 秒后 kill），等待输出转发结束再报错，不留后台进程；都成功后才按 control、account 顺序 inspect 并写清单，字段与串行一致。普通 `docker build` 保持串行。
- Rust 1.96 官方镜像在 x86_64-unknown-linux-gnu 上默认经 `-fuse-ld=lld` 使用自带 rust-lld 链接，Dockerfile 不再额外安装或指定链接器。
- 发布工作流在准备验证工具后，用后台子 shell 运行 `verify_database_definitions.py` 与 `verify_release_tests.py`，与缓存准备、制品准备和构建同时进行；构建完成后同样后台运行 `verify_agy_images.py`（不带签名与令牌环境），与随后的旧库演练同时进行。后台检查把输出写入 `$RUNNER_TEMP/<名称>.log`，结束时先在日志输出 `flower2api-background-check` 事件（`check`、自身 `seconds`、`exit_code`），退出码再写 `<名称>.status.tmp` 并改名为 `<名称>.status`，stdin 取 `/dev/null`。合同单测在登录 GHCR 前收口，AGY 验收在旧库演练后、推送前收口；收口步骤最长等 1800 秒，原样输出日志和 `flower2api-background-wait` 事件（`check`、`seconds`），状态不为 0 或超时即失败。
- workers 严格为整数1、2或4，bool 拒绝；默认串行，发行工作流显式4。协调器先核验候选、迁移合同及全部签名来源，再分发最多四路单来源演练；每容器保留768MiB、128PIDs及原隔离参数。
- 各来源使用独立临时根、双库、UUID及容器，保留原安全参数和期限，完整执行两次迁移、新旧程序读写和快照恢复。首次失败通知共享停止状态，排队项停止，已启动项先执行原 finally 收口，再传播附来源 note 的原异常。
- 全部来源成功后才原子写入证据，来源顺序沿受信目录，schema与checks字段维持原合同。每角色、每来源及总体耗时分别用 flower2api 性能事件记录。
- 演练分级：候选 `data_contracts(REPO)` 的 bench 与 gateway 合同都等于受信目录最新已签名发行的 `data_compatibility.<库>.contract` 时，只演练最近 `UNCHANGED_SOURCES=4` 个来源（`source_policy=contracts_unchanged`，历史不足 4 个时取实际数量）；任一库不同、任一合同缺失时演练全部（最多 8 个，`source_policy=full`）。策略只写入 `flower2api-database-complete` 事件（`workers,sources,source_policy,seconds`）：证据文件字段由已部署实例的 `validate_migration_evidence` 严格比对，新增字段会让旧实例拒绝本发行。
- 分级影响：签名清单的 `rollback_compatible` 只取实际来源合同，`_migration_path` 要求合同不同的原实例出现在来源中。合同不变的发行不再覆盖 5～8 个版本前且合同不同的实例直接升级，此类实例在系统更新页显示不可直接安装，需先升级到合同变化的那一版（该版与最新发行合同不同，必然全量演练 8 个），再继续升级；合同相同的实例不受影响。
- `VerificationResources(workers, *, proc_root=Path('/proc'), interval=1.0)` 在工作线程执行期间采样，并在上下文退出时停止及回收采样线程，输出 `flower2api-database-resources`。事件固定 `scope=host`，包含 `github_actions,workers,available,samples,cpu_count,cpu_peak_percent,memory_total_bytes,memory_used_start_bytes,memory_used_peak_bytes,memory_used_peak_delta_bytes,memory_available_min_bytes,oom_kill_delta`；不可用附受控 `error=host_resources_unavailable`，未知值为null。CPU只计前八项并排除guest重复累计，内存以MemTotal-MemAvailable计量。主机指标包含Docker及其它进程，日志不进入原签名证据；采样缺失保持原演练错误和验证门禁。
- 对外展示名为小写 `flower2api`；既有部署路径、CLI／API、浏览器存储键及签名身份按原升级合同保留；镜像及容器名称遵循下方名称切换合同。默认 main 注册手动构建入口；其 build job 只允许本仓 v3／flower2api，main自身跳过。实际工作使用所选目标分支源码。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 无缓存选项、首次未命中 | 沿完整本地构建入口生成两镜像 |
| 名称含参数分隔符或非法 write | Docker与快照前 ValueError |
| 缺 runtime 环境 | 记录原因，使用本地 builder 缓存 |
| 缓存导入服务不可达 | BuildKit报告缓存错误，完整构建继续；实际编译失败仍阻断 |
| PR、外仓、其它 ref／事件 | 无 GHA 缓存导出 |
| workers为bool、0、3或字符串 | 文件和Docker读取前 ValueError |
| 主机资源文件缺失、计数损坏或累计CPU/OOM回退 | 资源日志available=false，原演练成功/失败门禁及原异常保持 |
| sudo运行正式兼容演练 | 显式保留GITHUB_ACTIONS供性能日志标注CI来源，签名私钥沿原限定环境传递 |
| 首项晚完成、不同来源乱序完成 | 最终证据仍按原目录顺序排列 |
| 任一来源失败 | 等待已启动项收口后抛原异常，零成功证据写入 |
| main手动选择构建 | job跳过，目标分支由分支选择器明确指定 |
| backend阶段缺失或重复 | 配方摘要拒绝计算，缓存准备沿原完整构建回退 |
| 任一校验组失败或解释器无法启动 | 其余组收口后入口非零退出，后续构建受阻 |
| 并发封装中一个角色失败或无法启动 | 终止仍在运行的另一角色，收口后抛失败角色的退出码，不写清单 |
| 后台合同单测或AGY验收非零退出、状态文件缺失或等待超过1800秒 | 收口步骤输出日志后失败，推送镜像和签名发布不执行 |
| 两库合同均与最新已签名发行一致 | 只演练最近4个来源，完成事件 `source_policy=contracts_unchanged` |
| 任一库合同变化或任一合同缺失 | 演练最近全部来源（最多8个），`source_policy=full` |
| Cargo依赖与Rust配方不变、仅源码变化 | 精确命中缓存键，跳过挂载提取和缓存重存 |

### 5. Scenarios and Examples

- 正常：push flower2api完成只构建CI及缓存保存，再对同SHA手动构建；核对跨runner命中和含恢复／保存开销的完整耗时。
- 基础：本地普通build保留原行为；显式builder使用load生成实际可检查的镜像；workers=1保留串行。
- 错误用法：把构建步骤设为continue-on-error以隐藏缓存故障。正确方式：仅缓存准备可回退，编译、迁移、签名与发布失败继续阻断。
- 错误用法：将多个真实历史镜像组成的八条合成历史测量写成正式八版本CI结果。正确方式：记录夹具构成、CPU数量和主机指标范围；正式最近八个发行的四路演练由下一次明确发行独立验收。
- 正常：只给 control 增加 sshpass，backend 配方和 Cargo 依赖恢复前缀保持一致；修改 Rust 基础镜像或编译参数则更换配方摘要。
- 正常：只改网关源码的发布，Cargo 缓存精确命中且不重存；两库合同未变，演练最近4个来源，结束事件写 `"sources": 4, "source_policy": "contracts_unchanged"`。
- 错误用法：把 `source_policy` 写进 `database-compatibility.json`。已部署实例的更新器会以“迁移兼容证据字段不完整或存在未知字段”拒绝该发行。正确方式：只写完成事件，证据来源数随 `sources` 列表体现。
- 错误用法：后台检查只用 `cmd &` 且不落状态文件，收口步骤无法得知退出码。正确方式：子 shell 内 `|| status=$?` 捕获退出码，经临时文件改名发布，收口步骤比对为 0。

### 6. Tests Required

- `test_system_build_cache`：本地默认、角色scope、可信写入、非法配置零副作用、精确mount映射、恢复与提取顺序、仅缓存准备可容错。
- `test_system_release_speed`：控制层与 Rust 配方隔离、全局参数失效、唯一阶段约束、三进程真实屏障、失败及启动异常收口、完整校验组与宿主权限；`test_publication` 继续验证 gzip 包原字节恢复及摘要。
- `test_database_compatibility`：真实线程上限2及4、四路屏障、默认串行、乱序结果归位、待运行取消、运行项收口、原错误和来源note、失败保留原证据、CLI四路及非法workers；分级覆盖合同一致只演练前4个且证据字段不变、任一库变化或最新发行缺合同时演练8个、历史不足4个时取实际来源，并断言完成事件的 `source_policy` 与来源数。
- `test_system_build_cache`：真实子进程屏障证明两个角色同时运行、日志前缀及各自耗时事件；一方失败时另一方在完成前被终止并保留失败退出码；后一角色无法启动时先停已启动构建；缓存键不含源码哈希且命中时跳过提取。
- `test_system_workflow`：后台合同单测早于缓存准备、晚于验证工具，收口位于构建之后、登录 GHCR 之前；AGY 验收后台启动早于旧库演练、收口晚于演练并早于推送且不带 env；后台步骤在写状态前输出 `flower2api-background-check` 事件、经临时文件改名写状态，收口输出日志并比对状态为 0，均无 `if` 与 `continue-on-error`。
- `test_system_verification_resources`：guest CPU去重、内存计量、峰值保留、OOM增量、不可用指标null及受控错误、实际线程异常收口、无效计数拒绝；`test_system_workflow`核对sudo保留CI标记。
- 原 `test_system_workflow`、`test_publication` 及系统更新回归覆盖手动发布门禁、固定包仓库外独立导入和摘要身份；actionlint核验实际两个分支工作流。
- 真实隔离Docker对同一八来源做双路／四路对照及迁移启动故障注入，核对完整检查、CPU与内存观测、成功证据边界和全部自有容器收口。使用合成密钥及测试数据，记录真实镜像与合成历史构成。
- 实际Buildx缓存导入故障与真实构建失败分别验证；实际两轮同源构建后用 `manage.inspect_images` 核对两镜像的标签、平台和摘要。
- Vue与运行时页面构建、原浏览器验收覆盖展示名称所在页面及原交互；README的本地链接与历史来源正文保留核对。
- GitHub缓存命中、恢复／保存和完整冷热耗时依赖批准推送后的外部CI验收。正式八发行的四路证据及runner资源由下一次明确发行承接。两类结果分别记录。


