---
applies_to: [deploy/flower2api/**, services/orchestrator/**]
triggers: [精简备份, 不可变制品, 旧镜像回收]
---

# v3 精简备份与部署后旧镜像回收

## Scenario: v3 精简备份与不可变制品维护

### 1. Scope / Trigger

- 修改 `deploy/flower2api/manage.py` 的构建、备份或维护入口、`storage_*.py`、CLI 安装脚本及冻结项目安装时适用。减少物理副本，保留账号身份、历史成果与全部逻辑文件；不通过重建账号或重新授权换取空间。

### 2. Signatures

```text
scripts/flower2api-stack backup --env <配置> --backup-dir <全新规范绝对目录> [--full]
scripts/flower2api-stack verify-backup --backup-dir <新格式备份>
scripts/flower2api-stack storage --env <配置> --output <全新私有清单>
scripts/flower2api-stack storage --env <配置> --apply --source <清单> --output <全新回执>
storage_maintenance.acquire_storage_lock(root: Path) -> int
storage_maintenance.tree_inventory(root: Path, excluded: set[str] | None = None, *, durable: bool = False) -> dict[str, dict]
storage_maintenance.deduplicate_immutable_tree(root: Path, *, minimum_bytes=4096, owner_uid=None, apply=True, canonical_root=None) -> dict
storage_backup.verify_backup_data(target: Path) -> dict
```

### 3. Contracts

- 默认模式 `essential`，显式完整模式 `full`。数据库、HOME 身份/凭据、工作区、成果、恢复证据、未知缓存及历史内容版本保留；命令行备份同时保存配置及存在的宿主来源/密码兼容说明。Unix socket 不复制，普通符号链接原样保存。
- 仅排除精确 `home/.npm/_cacache`、`cli/.npm-cache/_cacache`，以及已证明恢复来源的程序。CLI 精确版本、公开 npm 依赖锁和程序 SHA256 必须匹配；证明来自 root 保护的协议2安装回执、无网络 npm 重建，或同部署/数据根/平台且通过隔离恢复的完成备份。复用旧证明须核对完成标记绑定的恢复清单 SHA256；损坏或来源不明时包含原程序。浏览器恢复来源不足时保留。
- 当前项目版本只有经同批已核验 control 镜像在隔离目录真实重建且全树字节、权限与归属一致时才可排除，其他版本保留。共享 CLI 缓存只有全部文件被已证明的程序清单覆盖时才可排除。
- `backup-files.json` 为私有 schema2，包含 `mode/data/configuration/databases/excluded`；文件记录种类、模式、uid/gid、大小/SHA256，链接记录原目标。两库使用 SQLite backup API，保留 WAL 事务，显式关闭连接后盘点，避免清单记录随 GC 消失的 WAL/SHM。
- `verify-backup` 无需线上 env；仅校验新格式。真实复制到独立目录，恢复权限/归属/链接并核对文件与数据库 `integrity_check`、逻辑摘要。成功返回 `status=passed, files, databases, isolated_restore=true`；不回写生产凭据或数据库。
- 备份数据文件、目录、恢复清单及发布清单先落盘，再写私有 `.v3-backup.json` schema2：`mode/verified/files_manifest_sha256/deployment/source_root/layout_version/bridge_protocol/release/completed_at`。完成标记和父目录同步后才轮换；未知、跨部署、未完成和目录链接不参与轮换。
- `storage` 默认只读。schema1 清单以 `source_root/release/plan_sha256` 绑定范围，包含 `caches/content/cli/retained`；缓存条目另绑定设备、inode、逻辑清单摘要及字节数。应用必须全停机，先验证整份清单并独占预留结果文件，再用拒绝链接的目录 fd 收口精确缓存；失败回执包含 `status=failed/error_type/free_bytes`，不冒充清理成功。正常回执含清理路径、去重结果、保留原因及文件系统前后空闲字节。
- 备份、维护及 `up` 共用 `.v3-storage-maintenance.lock`；非阻塞加锁，要求当前维护用户、0600、普通单链接空文件。读取维护元数据用有界 `O_NOFOLLOW/O_NONBLOCK`，拒绝 FIFO。应用检查本部署全部运行角色，包含验证辅助容器；不处理其他应用、Docker 卷或全局 prune。
- 账号镜像用 `vibebench.cli-install-version=2` 声明暂存安装协议。安装锁内创建新目录，真实版本校验与 root 保护且 sender 可读的 `.v3-cli-install.json` 成功后发布 `.ready` 并原子替换；回执 schema1 含 `protocol=2/version/program_sha256/lock_sha256/package_sha256`。失败保留旧程序及原退出码，锁内收口同版本精确命名的遗留暂存；下载缓存回收失败不阻断已验证就绪版本。
- 管理端只对已核验协议2及隔离布局2的程序复用私有 `bench/cli-artifacts`，大文件下限1MiB；维护入口要求匹配安装回执。旧协议、未知来源或保护不足的程序保留，优化故障沿用已验证私有 CLI，不新增 Docker 查询或改变资源/租约顺序。
- 去重仅处理同文件系统、可信所有者、文件及父目录无组/其他用户写权限的普通文件；按字节、模式及uid/gid分组，替换前复核，临时硬链接后原子替换。共享缓存0700且独立于账号路径，账号没有跨账号可写挂载；HOME、会话、凭据和候选工作副本不参与。
- 项目库在构建快照 `COPY` 前和新冻结版本发布前去重，逻辑内容及摘要不变；候选仍独立复制。不能通过在后续镜像层删除文件声称释放下层空间；镜像虚拟大小不与实际文件系统收益相加。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 任一自有角色运行／部署锁已占用 | 拒绝备份或维护，不中断工作 |
| 备份目标已存在、非规范绝对路径或与数据根重叠 | 拒绝，不覆盖 |
| 恢复文件/凭据/模式/归属/数据库摘要变化 | 校验失败，保留旧恢复点，不发布半成品 |
| CLI 来源或旧备份证明无效、浏览器来源不全 | 包含或保留原程序，不扩大排除 |
| 维护清单过期、路径越界、链接/FIFO或回执已存在 | 删除前拒绝；已有回执不覆盖 |
| CLI 安装失败、返回错误版本／仅缓存回收失败 | 保留旧程序并报安装错误／就绪程序仍可执行 |
| 同字节但权限/归属不同、可写父目录或链接 | 不共享 inode，不越界写入 |

### 5. Scenarios and Examples

- 正常：停止本部署全部角色，生成默认精简备份；独立恢复通过后轮换旧副本，再按同发布清单维护，恢复服务并核对历史数据、工具启动和实际空闲变化。
- 基础：旧 CLI 无安装证明且离线重建失败，仍备份原程序；已有完整备份按原归属参与轮换，新格式才支持 `verify-backup`。需要完整工具副本时显式使用 `--full`。
- 错误用法：直接删除整个 `.cache`、`cli` 或旧版本，或在完成新恢复验证前删除原全量副本。正确处理：只应用精确清单，来源无法核验的程序保留，成功标记落盘后才轮换。
- 错误用法：将候选工作区链接到共享依赖，或重装时原地覆盖已共享程序。正确处理：候选复制独立字节，程序写入新暂存目录并原子发布。

### 6. Tests Required

- `deploy/flower2api/test_manage.py`、`test_storage_backup.py`：默认/完整、WAL事务及GC后日志消失、文件/归属/配置/链接隔离恢复、失败保留旧副本、旧格式轮换、完成来源证明复用与篡改拒绝、回执冲突和活动部署不删除。
- `services/orchestrator/test_storage_maintenance.py`：实际inode复用、字节/权限不变、幂等、目标变化、可写父目录及链接不参与、UID1000写入拒绝、缓存损坏/锁占用/FIFO及过期维护清单拒绝。
- `test_account_runtime.py`、`test_project_scenario_content.py`：两账号实际程序共享而HOME独立、旧协议跳过、缓存故障不阻断、冻结依赖去重及候选修改不污染基线。
- `deploy/flower2api/verify_storage.py --account-image <本地账号镜像> --output <全新回执>`：真实无网络Docker验证合成安装、共享、UID1000只读、失败/错版/重装、遗留暂存与缓存故障；不调用真实账号或模型。
- 构建前后逐文件核对完整项目库、Docker COPY及安装摘要，运行代表性真实离线原生观察。生产另核对身份/历史记录/工具及文件系统空闲增量；镜像保留与回收按下方“v3 部署成功后的旧镜像回收”执行，不把本地通过宣称为已上线。


## Scenario: v3 部署成功后的旧镜像回收

### 1. Scope / Trigger

- 每次 v3 生产部署完成健康验收后必做；磁盘空间不足时也按此流程定向清理。2026-10-27 生产曾因多批旧镜像累积，仅余约 457 MiB。`manage.py pull/load/up` 没有自动回收旧镜像，部署执行者必须完成本步骤。
- 本步骤只回收已核对的旧发布镜像；数据缓存与不可变制品维护继续走上一场景的停机、归属及锁契约。

### 2. Signatures

```text
df -h <V3_DATA_ROOT>
docker system df
docker ps -a --no-trunc --format '{{json .}}'
docker image ls --no-trunc --format '{{json .}}'
docker image inspect <精确镜像引用>
docker ps -aq --filter ancestor=<精确镜像引用>
docker image rm <精确旧批次标签>
docker image rm <已核对属于同一旧镜像的仓库@sha256引用>
```

- 当前批次与镜像来自生产 `V3_RELEASE`、`V3_CONTROL_IMAGE`、`V3_ACCOUNT_IMAGE`、`V3_RELEASE_MANIFEST`；不输出配置中的秘密。
- 私有审计目录保存 `plan.json` 与 `result.json`；结果包含 `status`、`removed_images`、`before/after.{total_bytes,free_bytes}`、`freed_bytes`、`protected_releases`、`original_containers_preserved`、`running_containers_preserved`、`deployment_unchanged`。

### 3. Contracts

- 顺序固定为：盘点磁盘和全部容器/镜像 → 发布与健康验收 → 冻结保留集和精确删除清单 → 逐项复核并回收 → 复核空间、服务与部署配置。升级失败或尚未验收时不清理回退镜像；没有可回收项也要记录检查结果。 每次成功部署都必须完成这次定向回收并记录结果，旧镜像不能随发布批次无限累积。
- 保留当前已验收批次、最近两个完整历史批次的 `control/account` 镜像对，以及显式回退/恢复方案仍需要的镜像。再合并宿主**全部容器（包括已停止容器及其他部署）**实际引用的镜像 ID 和引用；不能因旧容器已停止就删除其镜像或先删容器以释放引用。
- 仅候选发布清单归属明确、产品标签 `vibebench.product=v3`、`vibebench.role=control|account`、`vibebench.release` 与精确仓库/批次相符，且不在保留集中的镜像可删除。核对清单与实际配置/OCI 身份；未知来源、额外未知标签或跨应用引用均保留。
- 每次删除前重读当前部署引用和容器占用；部署发生变化或新容器开始引用候选时停止后续删除。只执行精确引用的 `docker image rm`，不使用 `--force`、`docker system prune`、`docker image prune -a` 或 volume/container prune。
- containerd 存储可能同时保留批次标签和 `repository@sha256` 引用。只有确认它们属于同一候选镜像、无其他保护引用后，才逐个移除并确认目标镜像已不存在；只移除标签不能算实际回收。
- 全程在线，不停止或重建服务，不修改数据库、账号 HOME/凭据、会话、工作区、项目成果、冻结历史、有效备份或其他应用资源。镜像回收不能借道删除 Docker/containerd 底层文件。
- 本步骤不新建数据备份；清理前只保存不含秘密的计划与容器状态元数据，逐项记录结果，不能复制数据库或整份状态制造新快照。私有目录 `0700`、记录 `0600`。失败保留已完成事实和剩余清单，明确报告收尾未完成，不为继续清理扩大范围。
- 以同一文件系统实际 `after.free_bytes - before.free_bytes` 报告释放量，不能累加镜像虚拟大小。清理后核对原容器 ID、镜像、启动时间及重启次数，运行中容器仍运行，网关健康、页面与鉴权正常，配置摘要和受保护镜像保持。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 新批次健康、旧镜像身份匹配且无引用 | 按精确清单在线删除，复核实际释放量 |
| 当前批次、最近两个完整历史批次、容器引用或显式恢复依赖 | 保留并记录原因，不删除旧容器绕过保护 |
| 发布未验收、归属未知、额外未知引用或部署发生变化 | 不删除相关镜像；部署变化时停止剩余清单 |
| Docker 拒绝移除、超时或删除后镜像仍存在 | 记录失败与已完成项，不加 `--force`，不宣称回收完成 |
| 没有合格候选 | 记录零删除和当前空闲空间，仍完成服务复核 |

### 5. Scenarios and Examples

- 正常：2026-10-27 定向删除 8 批共 16 个无容器引用的镜像，实际释放 `27,255,869,440` 字节，磁盘占用从 100% 降至 74%；26 个原容器保留，11 个运行中容器未重启，当前批次和最近两个完整历史批次保留。
- 边界：历史账号仍有已停止容器引用旧 `account` 镜像，保留该镜像；空间统计中的 reclaimable 不等于本次授权删除清单。
- 错误用法：每次只拉新镜像而跳过收尾，或看到磁盘满就全局 prune。正确处理：每次部署健康验收后按发布身份和全部容器引用定向回收，并记录最终空间。

### 6. Tests Required

- 计划核验：当前批次、最近两个完整历史批次、显式恢复依赖及运行/已停止容器的镜像均不进入删除清单；额外未知引用拒绝删除。
- 执行核验：逐项删除前重查部署和占用，引用变化及 Docker 拒绝时不强删；确认批次标签和已核对的 digest 引用均已移除，目标镜像实际不存在。
- 生产复核：清理前后 `df` 字节差、保留镜像身份、全部原容器 ID/镜像/启动时间/重启次数、网关健康、页面 200 及未登录管理 API 401；数据库只读 `quick_check=ok`。审计不得含凭据，不调用真实模型作为探针。

