---
applies_to: [deploy/flower2api/**, services/orchestrator/cluster_*.py]
triggers: [AGY产物交付, 中央快速换版, 节点独立更新]
---

# AGY 产物交付与中央快速换版契约

## Scenario: AGY处理产物随镜像交付与发行前验收

### 1. Scope / Trigger

修改AGY固定执行映像的CI输入、Docker上下文、候选复用及正式发布完整性检查时适用。固定映像复用已处理产物，适配源码与观察资源沿当前仓库构建。

### 2. Signatures

```bash
python3 deploy/flower2api/agy_artifact.py export --source <现有agy.xz> --output <全新附件目录>
python3 deploy/flower2api/agy_artifact.py prepare --directory <构建私有目录> [--source <现有agy.xz>]
sudo "$RUNNER_TEMP/v3-update-venv/bin/python" deploy/flower2api/verify_agy_images.py --manifest releases/v3-local.json
```

- `export` 独占交付 `agy-execution-linux-x64.xz` 与 `agy-artifact.json`。清单含 `schema_version=1`、`source_version=1.5.9`、`archive{name,bytes,sha256}` 和 `image{bytes,sha256}`。
- `prepare` 返回已核验的 `agy-1.5.9`，CI通过现有 `GITHUB_ENV` 写入 `V3_AGY_AUTH_ASSET`；显式输入优先，缓存身份每次核验。
- `verify_agy_runtime.native_probe(image, *, crash=False, image_package=False)` 默认使用历史研究适配。正式验收以 `image_package=True` 验证镜像登记的 1.5.20 V1，只挂合成状态。
- 探针失败在stderr输出 `event=agy-probe-failure`，含 `phase`、`credential_generation`、`capture_failed` 及可用的 `state/event_counts/error_codes/runtime`；清理异常另输出 `event=agy-probe-cleanup-failure,steps=[connection|container|state|client]`。

### 3. Contracts

- 压缩附件固定为80922084字节、SHA256 `22ade718c0914d0a7ea14cac1e1575a78e0c8a7b337f49f3ff5c729291f7cfea`。解码执行体固定为265700040字节、SHA256 `39816d49d5ab92229952987225c23ea3fed7580699dcb4a444e0388e0ac1ce43`。
- 冷缓存仅从本仓 `SilentFlower/vibecoding-bench` 的 `agy-runtime-1.5.9-v1` Release读取固定附件。缓存键绑定完整压缩摘要。辅助制品为预发布且 `latest=false`，与系统签名目录分开；附件交付与远端身份复验先于依赖它的源码推送。
- XZ流式解码使用1MiB输出块及512MiB解码内存上限，拒绝截断、拼接、尾随、超预算及两层摘要失配。全部核验成功后原子发布构建输入，二进制保持在Git源码之外。
- Dockerfile专属白名单显式允许 `agy-auth/agy-1.5.9`、缺省标记与 `orchestrator/agy_runtime/**`。control内包位于 `/app`，account内包位于 `/opt/v3/python`；公共 `runtime_files` 位于 `/usr/local/bin`。
- 自动构建及完整手动构建共用只读附件准备 action，交付前均执行镜像验收。可信候选的必需成功步骤包含“验收镜像内AGY能力”。发布换批复核文件层、平台和运行配置，全部核验后复用该验收结果。
- 正式候选、镜像发布及系统签发使用 `require_auth_asset` 核对固定授权身份。启用 AGY 的产品构建默认配套 1.5.20 请求执行体及 V1、V2 登记。镜像验收核对两份执行体的用途、账号镜像声明及登记包。历史读取及通用本地可选构建沿原边界处理缺省能力。
- CI宿主通过sudo调用同一虚拟环境解释器，以改属私有合成状态目录和配置。实际容器继续UID1001、断网、只读根、cap-drop及有限内存；只使用镜像自带包，验收两代凭据、单次共享解码和正常/异常物理退出。外部模型调用预算为0。
- 每代准备请求使用既有120秒截止，prepared等待125秒，其他控制事件保持50秒；PID1观察窗口600秒覆盖两代准备与退出验证。成功结果增加两项 `prepare_seconds` 和 `prepare_deadline_seconds=120`，退役耗时计入该代准备。
- 正常及异常退出使用90秒物理观察窗口，覆盖监督器原85秒停止窗口；逐项核对监督器、kernel、observer和native的实际PID终止。成功结果含 `shutdown_seconds` 及 `shutdown_deadline_seconds=90`；退出失败标记 `phase=shutdown`，继续原首错和清理合同。运行时退役与停止预算保持。
- 失败诊断只投影固定协议分类、Running/OOMKilled/ExitCode、进程角色、阶段及资源计数。日志最多取末32行并在解析前截为末32768字节；固定容器诊断输出上限8192字节，宿主再次按字段白名单和非负整数投影。私有启动错误仅提取固定异常类型及已登记原因；worker提前回收后的文件阶段计数按实际为0，字段缺省表示未知。
- 连接、容器、临时状态及Docker客户端独立尝试清理；诊断或清理异常保留原验证错误。原验证成功而清理失败时返回非零状态。诊断中间提交保留后续根因验收和实际CI运行记录。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| 已核验缓存再次准备 | 核对完整身份并幂等复用 |
| 缓存链接、长度/摘要不符、XZ边界或预算失配 | 非零退出；新输入保持未发布 |
| 下载中断或解码失败 | 临时目录清理，原已核验输入保持 |
| 正式清单缺失能力或实际镜像标签失配 | 在镜像推送和签发前拒绝 |
| 镜像模块、资源或零模型退出验收失败 | 阻止候选交付及正式发布 |
| 普通runner直接调用需改属状态的探针 | PermissionError；工作流必须通过sudo调用同一解释器 |
| 探针启动/准备超时，或诊断采集失败 | 输出有界分类及采集失败步骤，原异常继续抛出 |
| 旧代退役后原请求截止已过 | `request_deadline_exceeded`，停止新代创建及原生启动 |
| 退出观察窗口内仍有目标PID存活 | 原物理收口错误，诊断标记shutdown，候选交付拒绝 |
| 单项清理失败 | 后续清理继续；保留首错，原成功路径转为清理失败 |

### 5. Scenarios and Examples

- 正常：核验并交付本仓处理产物附件 → CI恢复或下载XZ并验证两层身份 → 构建当前适配资源与镜像 → 验收镜像自身 → 手动构建保存清单，正式发布继续原兼容、签名流程。
- 边界：手动构建与正式发版分别验收各自实际镜像。正式发版的镜像验收与旧库兼容演练成功后进入交付。历史已签发行读取使用原合同。
- 错误用法：仅挂当前源码做探针就认定镜像完整，或在root本地验证后直接让普通runner执行改属。正确处理：正式探针使用 `image_package=True`，工作流以sudo调用原虚拟环境，容器身份及权限约束继续核对。
- 故障定位：正式CI准备失败时先保留受控阶段与资源摘要，再删除临时根。错误用法是把完整HOME或原生日志直接打印；正确处理是先做白名单投影，再依据正式CI证据定位根因。
- 预算边界：旧代退役45秒、新代启动约8秒仍可处于原有生命周期预算内。错误用法是给整代准备45秒截止；正确处理是使用现有120秒请求上限，并在退役后及Popen前复核原截止。
- 退出边界：45秒退役处于现有60秒预算内。错误用法是15秒仍存活即判定收口失败；正确处理是90秒有界观察全部实际PID，超过窗口继续拒绝交付。

### 6. Tests Required

- `test_agy_artifact`：现有处理产物导出、冷热缓存、双层身份、截断/尾随/拼接、解码预算、链接及中断原子交付。
- `test_agy_images`、`test_publication`、`test_system_publish`：能力缺失在副作用前拒绝、实际标签匹配及历史兼容。
- `test_system_workflow`：核对真实 YAML 的准备、构建、镜像验收和交付顺序，手动构建与正式发版各自实测，两个探针均用 sudo 调用同一解释器。全部 run 步骤执行 `bash -n`。
- `test_system_agy_probe`：敏感/未知字段排除、字节及数值预算、诊断失败、首错保留、各项清理独立执行及客户端建立失败时的状态回收；测试由CI现有 `test_system*.py` 宿主发现覆盖。
- `test_system_agy_probe`核对实际提交信封覆盖90秒启动窗口且不超过120秒，并断言两项准备耗时。`verify_release_tests.py`的publication组包含 `test_agy_supervisor`、`test_agy_artifact`、`test_agy_images`，`test_system_release_speed`同步核对模块集合。
- 宿主测试经sudo运行会清除外部PYTHONPATH。探针测试在导入编排模块前沿 `source_layout.source_path`初始化搜索路径；独立执行 `env -u PYTHONPATH <项目Python> -m unittest discover -s deploy/flower2api -p test_system_agy_probe.py`，再以相同环境执行 `verify_release_tests.py --python <项目Python>`。错误用法是仅凭预设PYTHONPATH的测试结果认定正式入口通过。
- 慢退役受控对照显式标记源码挂载夹具，核对45秒旧截止失败、120秒准备通过和零模型调用；正式完整镜像由独立CI验收，两类证据分别记录。
- 探针测试执行真实物理观察脚本，以虚拟时钟覆盖25秒退出；受控慢退出对照覆盖旧15秒失败摘要、新90秒窗口内全部PID终止及零模型。正常和异常退出另外验收镜像自带源码，并分别记录实际耗时。
- 真实Docker复现旧白名单COPY缺失；修正版镜像只读导入、资源身份及断网正常/异常退出均通过。隔离夹具与正式完整镜像CI结果分别记录。


## Scenario: 中央快速换版与节点独立更新

### 1. Scope / Trigger

修改宿主切换、推理取消、原生预热、远程节点后台换版或更新进度时适用。原签名、数据快照、迁移和回退合同同时适用。

### 2. Signatures

- `GET /admin/runtime/system-update/status` 在门禁启用时返回 `inference_cutover`、`tui_receipt_cutover` 和 `tui_inference_cutover` 能力。
- `POST /admin/runtime/system-update/cutover` 使用原管理凭据及 `X-V3-Service-Token`，正文为 `{operation_id, epoch, preserve_tui?, cancel_tui_inference?}`。两个可选字段均为布尔值且缺省false；成功回显同代身份、`accepted:true`及两个实际范围字段。
- `POST /internal/agy/cancel` 使用原发送器鉴权，正文为 `{account_id, environment_id, generation, request_id, api_token_id}`，合格的定向取消返回 HTTP 204。
- `POST /internal/v3/system-updates/snapshot` 及 `/internal/v3/system-updates/environment` 接受布尔字段 `central_only`，缺省为 false。快照返回 `scope=central|full`，环境动作沿原操作和环境代次核对。

### 3. Contracts

- 预检校验原组合和候选的实际 control、account 镜像标签 `vibebench.fast-system-update=1`，并核对当前网关能力。旧版和能力混合的组合沿兼容流程。下载和验签在关闭准入前完成。
- 同一门禁发布后才触发快切。原普通推理在入口和响应体持有关闭订阅。Claude Code 流实际被切换中断时，原请求及发送尝试保存 `outcome=cancelled`、`error_stage=system_update`。已发出的 HTTP 状态保留。
- `preserve_tui=true`保留原工具事实；协商`cancel_tui_inference=true`后同时取消已接回结果或交付工具帧的持续生成。同一epoch的范围首次调用后冻结，改范围返回409。旧调用方省略新字段继续原保护语义。首次从7554升级时，旧网关已保护的工具生成仍须原轮收尾，其余推理可按原scoped能力取消。
- 响应体维护监护独立于HTTP客户端继续读取，在同一响应锁内复核工具保护并释放上游；待交付的取消错误保持未知长度。V2后台继续持有自己的活动证明，直至回执和用量收口。维护取消在同一事务封存原结果和原请求`fork:<key>`意图，重复原请求零新增投递；同历史追加不同新问题仍沿原归属执行。
- 后台预热沿原身份向发送器取消本次 prepare，状态回到 `maintenance/system_maintenance`。已开始的凭据刷新沿原事务结清。AGY 工具等待按原请求、调用方和环境代次取消，发送端实际活动以 `job_finalized` 为终结依据。
- 宿主为快切资源收尾使用 30 秒窗口。中央快照保留本机环境、未收口持久作业和未知归属阻塞。已从中央分配记录核对的远程环境不触发同步 SSH 验收。节点镜像预取可从中央活动中剔除，节点实际写入继续持有准入且在预取后重新核对门禁。
- 中央恢复接单后，节点同步器沿持久作业、配置 revision 和实际目标发行继续。未就绪节点使用原版本准入保护。快速操作公开 `fast_transition`、`admission_blocked_at`、`admission_reopened_at` 和可选 `cluster_nodes.phase=background`。节点管理页读取实际节点进度，镜像回收可以在中央开放后重试。
- 声明`vibebench.node-image-prefetch=1`的可信候选提供`python3 -m system_update_prefetch`维护入口。宿主在原prepare中复用`NodeDeployment.prefetch_images`预取已安装SSH节点材料，原节点角色继续运行。结果绑定operation/epoch/target及节点revision，只表示材料状态；失联等待和单节点认证、主机身份或材料错误独立记录，批次可为partial。全局目标来源、入口和操作归属错误继续原准备拒绝。
- 预取维护容器按本操作的精确名称、镜像及owner收口。撤销先持久保存，入口通过只读操作目录按路径重读原子替换后的记录，沿原8MiB操作预算。取消和执行器恢复收齐迟到create、传输及已自动退出的原容器。

### 4. Validation & Error Matrix

| 场景 | 结果 |
| --- | --- |
| 快切请求缺少内部服务证明 | 拒绝并保持原活动 |
| 门禁 operation_id 或 epoch 不匹配 | 拒绝切换请求 |
| 同一epoch重新指定取消范围 | 409，保留原冻结范围 |
| 节点独立预取失败或暂时失联 | 保存该节点原因，中央按原独立换版继续 |
| AGY 原请求、调用方或绑定不匹配 | 拒绝该定向取消 |
| 快切前取消或资源收尾超时 | 核对原中央后释放本次门禁，独立节点作业继续 |
| 切换后验收失败且准入尚未恢复 | 沿原操作恢复两库快照与原程序 |
| 已恢复接单后显式回退 | 沿原快照边界保留后来写入 |

### 5. Scenarios and Examples

- 正常。中央中断挂起推理，核对本机并恢复接单。离线节点保持待更新，恢复连接后由同步器继续同一归属。
- 边界。首次接入遇到旧镜像，先走兼容换版。后续原组合与候选均支持时启用快切。
- 错误用法。将独立节点预取算作本次中央快切的节点备份。正确处理。快速取消只收尾中央门禁，兼容维护沿原节点备份账本恢复。
- 错误用法。将维护取消当作自然断流并重新生成已消费结果。正确处理。保存同一次请求意图的终态，允许原工具历史承接真正的新问题。

### 6. Tests Required

- 网关测试断言同代关闭挂起响应体、原预热定向取消和活动归还，并区分客户端断连与维护中断。
- `http_backpressure_cutover_releases_upstream_and_activity`覆盖实际慢读HTTP及V2缓存溢出。`--system-update-cancel before-tool|after-tool-start`核对真实CLI退出、活动归零、双进程重启后拒重及新问题单次投递。`maintenance_cancel_blocks_only_the_cancelled_request_intent`核对事务幂等及不同新问题。
- `test_system_update_prefetch`与宿主预取测试核对大操作原子撤销、节点独立错误及来源，实际Docker覆盖create前、传输中和执行器恢复后的迟到入口。
- 宿主测试断言旧回退路径与快速取消分支，快切期间远程待更新不阻塞中央提交。
- `verify_system_update.py --fast-transition` 验证实际 SSH 离线节点、真实挂起请求关断、中央先恢复和节点续跑。结合 `--migration-manifest` 验证双库迁移、只完成第一库后掉电恢复、显式回退及后来写入保留。

