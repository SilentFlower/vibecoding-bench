---
applies_to: [.github/workflows/**, deploy/flower2api/**]
triggers: [手动发布, 构建发布解耦, 单仓源码布局]
---

# 构建与手动发布解耦及单仓布局兼容

## Scenario: 构建与手动发布解耦及 v3 升级连续性

### 1. Scope / Trigger

准备正式发行，或修改 v3-build.yml、v3-release.yml、两个 Python 发布入口、发行序号或固定宿主源码包时适用。v3/Flower2API 按小版本沿原部署演进。

### 2. Signatures

- `release_ci.validate_publish_source(build: dict | None = None) -> str`：校验来源，返回当前 `ci-<run_id>-<attempt>`。
- `publish_system_release.check_signing_key() -> None`、`python3 deploy/flower2api/publish_system_release.py --check-signing`：核对实际手动入口和 Ed25519 签名配置。
- `gh workflow run v3-build.yml --ref flower2api`：只构建验证。
- `gh workflow run v3-release.yml --ref flower2api -f publish=true`：明确发布。
### 3. Contracts

- 发版先预览、再执行。读取签名更新目录中的最新发行及其源码 SHA，并读取目标远端分支当前 SHA。按两者的实际提交和文件差异拟定版本及更新说明，区分用户可见改动、维护改动和候选之外的本地提交。预览应注明目标分支、候选 SHA、更新说明、数据库迁移或安装注意事项、验证状态及待确认范围。先展示完整说明，等待发起人确认本次版本和范围。
- 经确认后，将预览的版本与说明写入并校验 `deploy/flower2api/platform-release.json`。若另建发版准备提交，推送前核实候选到最终发行 SHA 的新增差异仅为已确认的发行元数据和文档。触发发布前重新读取目标远端引用，确认它指向最终发行 SHA。候选内容、版本或说明变化时重新展示并确认。触发后核对 Action 的 `headSha`，偏离时立即尝试取消并核对实际远端发行状态。
- 正式发行使用原签名流程。成功后核对 GitHub Release、受信目录、签名清单、版本说明和来源 SHA 对应一致。生产实例安装沿独立授权流程。
- v3-build 的 push/目标 PR 分支为 v3、flower2api，另有手动构建。权限 contents:read，checkout 关闭持久凭据。push/PR 执行数据库定义与发行合同代码检查。只有 workflow_dispatch 继续准备缓存、原生/AGY制品、构建双镜像、验收AGY并上传原本地清单；发布副作用为零。
- v3-release 仅 workflow_dispatch；布尔 input `publish` 默认 false，必须明确选中。本仓 v3/flower2api 分支可发布，同一runner冻结实际SHA。每次平台发布直接完成一次代码检查、缓存与制品准备、双镜像构建、镜像验收、最近四或八来源（按数据合同分级）真实旧库升级/回退演练，再推送与签名；仍是单个 4 核 job，job 内并发见下方构建缓存与有限并发验收场景。只有发布job取得contents/packages写权限。独立V2内核job沿原入口和条件运行。
- 跨运行候选的导出、上传、解析、等待、换批和兼容证据复用已撤去，`full_build` 与演练CLI的 `--reuse` 同步退役。手动构建用于提前诊断，随后发版仍完整执行本次发布路径，Docker/Cargo缓存继续帮助复用编译结果。
- 两路推送与离线gzip归档在全部标签预检并创建原started标记后并行执行；上下文等待全部作业退出，全部成功才原子交付最终包及完整清单。失败保留原attempt标记，最终交付路径不暴露临时包。大包只上传正式Release，Actions发行artifact保存诊断清单及兼容证据；签名发行与原子目录完成即具备安装条件，构建缓存post独立收尾。
- 两个 Python 发布入口共用来源校验：`GITHUB_ACTIONS=true`、`GITHUB_EVENT_NAME=workflow_dispatch`、`V3_PUBLISH_CONFIRMED=true`、精确 repo/ref，以及 `GITHUB_WORKFLOW_REF=<repo>/.github/workflows/v3-release.yml@<ref>`。run/attempt 为正整数串、SHA 为40位小写hex；清单批次、revision和clean标记必须匹配。
- 发布预检要求有效 `V3_SYSTEM_RELEASE_PRIVATE_KEY`，用实际 DER 格式确认 Ed25519。缺配置/错误类型在构建及推送前失败。签名私钥仅供手动发布侧使用。
- CI历史目录读取显式使用发布任务的`GH_TOKEN`，sudo仅追加保留该现有临时令牌。`fetch_bytes(...,github_token=None)`及`fetch_repository_file(...,github_token=None)`默认公开读取；显式认证只发往`https://api.github.com/repos/SilentFlower/vibecoding-bench/`，拒绝编码/相对路径绕过及全部认证重定向。分支引用、Contents元数据及Git blob均传递同一令牌；发行附件沿原公开下载，原大小、blob身份、摘要、签名和历史兼容校验保持。
- 工作流拆分后的 run_number 不用作发行序号；从同信任根已验签目录主序号最大值加1，第二项使用实际 attempt。历史目录按签发时刻校验原合同，主序号达到2^53-1时拒绝新发行。完整附件后才普通 fast-forward 推进目录，保留原版本递增与批次不可覆盖规则。
- 原仓库、v3镜像名、system-ci/v3-ci身份、updates/v3-migrations及updates/v3语义、信任根与双库兼容合同保持。管理员从原系统更新页准备/安装；旧底座按既有SOP原地补齐能力。
- `install_system_updater.SOURCE_FILES` 含 manage 的直接依赖 platform_version.py、release_ci.py；固定源码复制后必须能在仓库外独立导入。
- 旧三镜像docker-publish在main与flower2api保留只读退役提示。包清理遵循[旧三镜像包精确退役](../../archive/legacy-images-retirement.md#scenario-旧三镜像包精确退役)。手动入口需在默认main注册；分支同步、正式发布和线上安装分别验收。

### 4. Validation & Error Matrix

| 场景 | 结果 |
| --- | --- |
| 更新说明尚未确认，或预览后的候选内容、版本、说明发生变化 | 停在预览阶段，重新核对范围后再确认 |
| 本地存在未纳入候选的改动，或发布前远端引用偏离确认的 SHA | 本地改动单列说明；远端引用偏离时停止触发 |
| push/PR/构建入口调用发布脚本 | ValueError，Docker/GitHub发布副作用为零 |
| 错误分支、仓库、SHA、工作流或缺确认标记 | 发布前拒绝 |
| 缺私钥、密钥非Ed25519 | 预检失败 |
| CI读取固定历史目录 | 显式传递当前job临时令牌，避免匿名API配额 |
| 带认证访问附件/外仓/编码路径或发生跳转 | 读取前拒绝，认证材料保持在原固定仓库API |
| 历史目录主序号700，新工作流run_number=1 | 发行主序号701，原发行继续可读 |
| 历史签名损坏或序号达到上限 | 正式发行写入前失败 |
| 附件上传或目录并发推送失败 | 原目录受保护，已完成事实保留，无force覆盖 |
| 更新器源码包缺直接依赖 | 独立导入回归失败 |
| push/PR | 只执行代码检查，镜像及制品步骤跳过 |
| 手动构建后正式发版 | 各自完整验证，沿原缓存复用编译结果 |
| 正式构建、镜像验收或兼容演练失败 | 以非零状态停止，阻断镜像发布和签名 |
| 任一路推送或打包失败 | 等待其余作业收口，保留started标记，换新attempt重跑 |

### 5. Scenarios and Examples

正常：读取签名基线和目标远端候选→展示补丁版本与说明→确认→校验并推送发行元数据→核对远端 SHA 后手动发布→核验发行与签名目录→原 v3 管理员按独立授权检查并安装。

边界：迁移通道首发承接原v1签名历史，并在原序号之后生成新序号。

正常：日常push/PR完成代码检查→按需手动构建诊断镜像→正式手动发布完整构建与验收→原升级入口复用本地镜像准备安装。

错误用法：仅修改flower2api中的工作流就宣称v3/main远端自动发布已关闭。正确处理：将精确修复同步至各目标分支并分别验证实际触发规则。

错误用法：把本地 HEAD 当作远端发行范围，或在说明审核后接受新的业务提交。正确处理：以实际远端候选为准，并对变化后的内容重新确认。

### 6. Tests Required

- 发版预检：核对上一份已签名发行及其源码、实际远端候选、版本递增与完整说明；使用 `platform_version.read_version` 和 `signed_changes` 检查预览与元数据投影一致。发布后核对同批发行、运行源码及受信目录。
- test_publication：两分支手动来源通过，自动/未确认/错误入口零Docker副作用，原批次与digest保护成立。
- `test_publication`三方屏障证明两路推送与归档并行，原失败/半批次保护继续通过；`test_system_workflow`覆盖日常检查、手动构建、正式发布的触发边界、权限和顺序，并对实际run步骤执行`bash -n`。
- test_system_publish：真实临时签名、高历史序号、迁移通道首发继承、签名损坏、目录竞争和安全整数上限。
- test_system_workflow：实际YAML事件、权限、零发布步骤、签名预检/兼容演练顺序，以及固定源码包仓库外独立导入。CI测试依赖固定PyYAML 6.0.3。
- actionlint覆盖三个工作流；原系统更新、双库合同及宿主恢复回归继续通过。


## Scenario: 单仓源码布局与冻结资源兼容

### 1. Scope / Trigger

移动 deploy、services、apps、resources 下的源码，或修改构建快照、固定宿主源码复制和 Git 属性规则时适用。源码物理位置由本节定义，部署数据身份继续遵循原 v3 合同。

### 2. Signatures

```python
source_layout.source_path(root: Path, logical: str | Path) -> Path
system_release.component_content(root: Path, role: str) -> str
manage.restore_upstream_checkout_bytes(root: Path) -> list[str]
```

`install_system_updater.SOURCE_FILES` 使用原相对逻辑路径，并包含 `deploy/v3/source_layout.py`。安装器与升级器从映射后的源码读取，写入固定宿主包的原目标路径。

### 3. Contracts

| v3 逻辑路径 | 单仓源码路径 |
| --- | --- |
| deploy/v3 | deploy/flower2api |
| cc2api/web | apps/web |
| cc2api | services/gateway |
| orchestrator | services/orchestrator |
| webui | apps/legacy-web |
| project_library | resources/project-library |
| topics.md | resources/topics.md |
| research/github-projects | resources/project-research |

- 部署逻辑路径 `deploy/v3` 独立以 `deploy/flower2api/` 目录识别迁移；兼容旧独立源码、已有 `services/` 的上一版单仓及固定宿主包。新目录存在时，缺失文件保持缺失，拒绝回落到残留旧副本。
- 其余模块映射先匹配 `cc2api/web`，再匹配 `cc2api`。根目录存在 `services/` 时采用新映射；旧构建快照及固定宿主包采用原逻辑路径。未匹配路径相对原根解析。
- 仓库源码命令使用 `deploy/flower2api/` 和 `scripts/flower2api-stack`。旧 `scripts/v3-stack` 原样转发参数和退出状态。固定清单、systemd ExecStart、Compose 策略及底座归属仍使用 `source/deploy/v3/`，安装模板摘要从映射来源计算；构建快照保留原逻辑版本文件路径。
- 根工作流统一维护构建与明确手动发布，网关导入的两份嵌套 workflow 归历史来源。根 `v3-build.yml`、`v3-release.yml` 文件身份及发行校验沿原合同；默认 main 注册同步实际源码命令及缓存指纹，并保留目标分支准入。
- `manage.build` 在暂存快照中沿用逻辑目录名。Rust 构建位置为 `/source/services/gateway`，Vue 产物复制到 `/source/apps/web/dist`，匹配 `RustEmbed` 的 `../../apps/web/dist`。
- `component_content` 从物理来源读字节，以原逻辑路径参与摘要。纯搬迁保持组件内容身份，真实内容变化仍触发重建判断。数据库定义及登记使用同一来源映射并核对原冻结合同。
- 根 `.gitattributes` 必须包含 `resources/project-library/** -text eol=lf` 和 `resources/project-library/projects/**/verification/*.patch whitespace=-blank-at-eol`，保留冻结输入的换行及补丁上下文。迁移验证同时比较工作区字节、Git blob 与 Git 模式。
- 上游嵌套属性造成的两处 python-dateutil 检出转换，由既有 `restore_upstream_checkout_bytes` 在旧逻辑布局的交付快照内按已登记 SHA 恢复。该函数只接受登记原件或已知转换字节，保持冻结资源与生产数据的边界。
- 来源追溯分别记录统一父仓提交和导入组件原提交。v3 镜像、签名通道、固定宿主路径、账号环境及用户数据身份继续沿用现有合同。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| logical 为绝对路径或含 `..` | `source_path` 抛出 `ValueError` |
| 新布局对应文件缺失，旧位置存在残留 | 返回新位置；实际读取或组件依赖检查失败 |
| 组件依赖缺失或文件是符号链接 | `component_content` 抛出 `ValueError` |
| 工程库入库转换导致 seed 摘要改变 | 工程库验证失败，修正属性后重新核对 Git 对象 |
| 已登记上游原件出现未知内容或链接 | 快照恢复拒绝，构建失败 |
| 固定宿主包遗漏直接依赖 | 仓库外独立导入回归失败 |

### 5. Scenarios and Examples

正常：`source_path(repo, 'orchestrator/main.py')` 在单仓返回 `services/orchestrator/main.py`；构建快照继续提供 `orchestrator/main.py`，原 v3 更新器读取原目录。

边界：旧固定宿主包根目录中存在 `orchestrator/`，由相同适配器按旧布局解析。搬迁前后内容相同的两套来源具有相同组件摘要。

部署示例：`source_path(repo, 'deploy/v3/manage.py')` 在新源码树返回 `deploy/flower2api/manage.py`；上一版单仓和冻结宿主包仍返回各自根下的 `deploy/v3/manage.py`。

错误用法：仅凭 `services/` 存在就认定部署源码已迁移，导致上一版单仓读取缺失目录。正确处理：部署映射独立检查 `deploy/flower2api/`，新目录中缺文件时保留缺失状态。

错误用法：仅比较搬迁前后的工作区文件，遗漏 Git 入库时的 CRLF 转换。正确处理：同步根属性路径，核对候选 Git blob 与模式，再从新检出副本构建快照并验证工程库摘要。

### 6. Tests Required

- `test_source_layout`：新旧布局的两种组件身份相同；真实账号源码修改产生不同摘要；独立源码、上一版单仓、新部署目录和固定宿主包分别读取正确；新来源缺失时保持新路径；越界路径拒绝；新旧脚本在外部及含空格目录原样转发参数与退出状态。
- `test_system_workflow`：真实 Git 在 `core.autocrlf=input` 下保留工程库 CRLF 字节，补丁空白上下文通过检查；固定源码包在仓库外独立导入。
- 工程库迁移：逐项核对 Git blob、执行位及内容清单；新检出副本经正式快照的已登记上游补偿后，完整工程库验证通过。
- `verify_system_update.py --migration-manifest <同批候选清单>`：离线真实 Docker 验证旧底座升级、同仓库同内容三角色复用、跨仓库或内容变化重建、环境身份及停止状态保留、新正式基线内回退和首次迁移失败恢复。

