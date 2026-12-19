> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 固定280/293原生运行时合同

本目录按主题拆分 280/293 原生运行时子规范：
- 结构化 API 到单次原生发送（契约）：[runtime-native-submission.md](./runtime-native-submission.md)
- 原生发送验证、原始消费者与首响应预算：[runtime-native-submission-tests.md](./runtime-native-submission-tests.md)
- 前置上游选择与 293 原生正文接入：[runtime-ingress-and-headers.md](./runtime-ingress-and-headers.md)
- 入站兼容、CLI 用途归因与请求头白名单：[runtime-compat-and-attribution.md](./runtime-compat-and-attribution.md)
- 官方压缩适配与第一方遥测开关：[runtime-compaction-and-telemetry.md](./runtime-compaction-and-telemetry.md)
- sub2api 消息缓存策略与子代理提醒锚定：[runtime-cache-and-subagent.md](./runtime-cache-and-subagent.md)
- 原生进程池 CRIU 热模板恢复协议：[runtime-criu-template.md](./runtime-criu-template.md)

## Scenario: 双版本自动选择与平台内置准入

### 1. Scope / Trigger

- 280新增适配及网关自动选择属于来源、私有协议、并发和升级跨层合同。下文既有293专属符号、TLS模拟和CRIU画像继续按其源版本使用。
- 实现依据：`src/runtime/280/{source-profile,native,preload}.ts`、共享293桥接；gateway的`native_contract/native_runtime/runtime_transport/gateway`；orchestrator的`native_sender/native_kernel_upgrade/account_runtime`。

### 2. Signatures

- `NativeSourceVersion`仅为`2.1.280|2.1.293`，缺省293。`NativeSubmission/NativePreparation/NativePreparationControl/NativeReadinessStatus.source_version`使用此枚举；293序列化省略该字段，280显式发送。
- `NativeSenderConfig.runtimes: BTreeMap<NativeSourceVersion,NativeRuntimeConfig>`；每项含`binary_path`及历史兼容的`release?,kernel_generation?`；后两项在加载边界清除。旧根配置表示293。
- `PreparedTransport::native_ready_for_version(version)`检查冻结目标。`NativePool::for_version(version)`只分配版本子状态；调用本身不启动进程。
- `readNativeInput(body,policy='strict',sourceVersion='2.1.293')`、`parseInput(raw,headers=[],policy='strict',sourceVersion='2.1.293')`、`prepareInput(input,sourceVersion='2.1.293')`及`prepareNativeBody`最后一个版本参数只由已核验运行时提供。
- 旧独立版本发现及操作接口保持鉴权并统一410。环境摘要保留`native_kernel`为293别名，`native_kernels`只读提供平台配套身份，`native_preparation.versions`提供实际观察。
- 仓库根执行`python3 services/runtime/scripts/prepare-ci-runtime.py --source-version 2.1.280|2.1.293 --directory <目录>`，省略版本保持280。两版均从固定官方npm来源隔离构建；本地联合构建显式提供`V3_NATIVE_RUNTIME_280_ASSET`及`V3_NATIVE_RUNTIME_ASSET`，缺输入明确失败。

### 3. Contracts

- 历史账号后端键`native293`表示原生自动匹配。客户端模式精确匹配原始Claude UA；其它已准入版本的普通API沿已冻结默认画像，出厂293。账号模式沿最终账号画像。版本冻结在原生投递之前；账号并发、RPM及凭据仍由原账号所有者管理。
- 280官方源SHA为`1e08503dbdf3c2cb0d706d32f3408277388d1c76ef108673e8fe42c1b322925b`，Bun1.4.3 revision为`f08e57bec002878c0281e86fbf9c76f53c20a117`。Bun节144806548字节、2196模块、记录52字节、entry5、flags0x1bff；节摘要和ICU偏移按280独立断言。
- 280分发体27097232字节/SHA`186b1e9a77738d11584e5fb9da293634a8a6ab68df146666ce81c16ab596de88`；执行体111603784字节/SHA`4f70823748fe2a64d4c346877b59b31383d3cbca76bf6f9519dd4d5d8128d8e4`。293现用beta.7分发体27392144字节/SHA`11b466e18b5070812d8ac6fc2ac155a0c4fa3e6ce0efb49384d1acea3f3cabd4`，执行体112852152字节/SHA`32c4b0903ebe32100ff2350f32949470c58f73ad8aa63b8671048597b939094c`。
- 280原生SDK默认global fetch，映射到共享发送槽；turnOrigin/turnPosition沿280省略语义。280工具工厂create保留初始化权限声明，仅封闭返回对象的call执行入口。280保持原生正文工厂；293静态正文复用沿原配方。
- 完整原生billing的版本必须匹配冻结运行时。普通API仍由所选原生版本构造，保持CCH、上下文、工具/thinking、原始响应及唯一发送合同。
- 每账号只有一个物理容量所有者，各版本共享live/starting许可，合计遵守max_workers。版本子状态隔离映像FD、暖进程、补位、模板及核验缓存；凭据/代理/环境公共身份变化统一撤销两版旧空闲状态。取消其它版本补位或退役空闲进程后，必须等待真实退出归还许可。
- 额外进程默认空闲120秒回收，各版合计保留最近使用的一个基础暖进程及执行映像缓存。全局`native_idle_timeout_secs`支持30–3600秒，后台独立管理接口同步到两版池；完整合同见[空闲回收时间热配置](../../gateway/backend/settings-cache-and-retirement.md#scenario-原生额外空闲进程回收时间热配置)。普通exec的双版与历史293单版均不按固定MiB公式限制并发；memory_mib=0表示无限，正数冻结实际有限额度，具体角色总额与资源归属沿orchestrator合同。CRIU恢复预算独立判断。
- 新镜像标签`vibebench.native-runtime-versions=2.1.280,2.1.293`；固定安装路径分别为`/usr/local/bin/ccrb-runtime-280`和`/usr/local/bin/ccrb-runtime`。缺标签或显式单版标签的历史镜像提供293。新平台管理镜像声明`vibebench.native-platform-managed=1`，重建就绪核验覆盖整个目标安装表。各版能力独立报告，293缺失时可继续准入已核验280。
- 两版随平台版本及账号镜像固定，分发摘要、执行体及实际握手须同时一致。旧root／每版独立选择退出执行；历史记录、升级完整登记、维护租约和回退沿[平台内核迁移](../../orchestrator/backend/v3-native-sender-pool-tests.md#scenario-请求内核随平台版本交付与历史迁移)，公共身份失效继续统一排空。
- 准备投影按每版独立核对环境/代次、内核代次及45秒新鲜度。293失败或过期时保留280独立观察，错误版本和旧回执不能授予ready。诊断来源为`native280_cc_prepared|native293_cc_prepared`，完整快照入口接纳两者。
- 280尚未接纳CRIU模板，固定293恢复画像不借用；280使用同版受限exec。293独立TLS模拟verifier拒绝280。真实TLS采集按执行体摘要选SSL_write偏移：280为0x2308523，293为0x232d5b3；ABI与接受字节核对沿采集器合同。
- CI使用固定官方npm归档SHA512和源文件SHA256，隔离构建后严格核对上述分发及映像身份；缓存命中同时核对来源、构建报告和当前bridge_sources，损坏、缺报告及输入漂移明确失败。桥接构建输入变化后，两版均须重新构建并验收。分发和执行体身份同步覆盖`native_sender.py`、Rust `native_runtime/native_criu`、`compact-profile.ts`、CI准备脚本与缓存键、Docker两版校验、TLS采集映像表及CRIU构建画像；源码提交后按原顺序正式导出两个镜像输入束。`test_prepare_ci_runtime`的跨消费者回归核对当前两版身份一致，防止构建及运行准入仍引用旧摘要。正式采集束沿canonical提交干净后export的原有顺序生成，开发清单显式development=true。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 私有源版本省略 / 未知枚举 | 历史293 / 解码拒绝 |
| 完整原生billing与目标版本冲突 | 422，模型发送为0 |
| 目标制品缺失、来源/摘要/握手不符 | 受控503，模型发送为0 |
| 单版/双版有限额度低于旧公式且配置合法 | 普通exec配置准入；正max_workers、版本/制品核验及跨版物理上限保持 |
| 旧版本快照、旧环境/内核代次或检查过期 | unknown及受控原因，PID保持未观测 |
| 280 side_reply / 280 CRIU模板 / 280固定TLS模拟 | 类别422 / 模板拒绝并走同版exec / 模拟验证器启动拒绝 |

### 5. Scenarios and Examples

- 正常：同账号交错280与293，分别命中各自暖进程；六路混合Haiku的物理进程合计为6。
- 边界：历史配置及省略source_version的信封继续293。仅293损坏时280沿自身制品核验继续接单。
- 错误用法：把UA293的完整280 billing交给293或在公开信封中指定source_version。正确处理：由受信画像冻结版本，入口严格核对billing并拒绝控制字段。
- 错误用法：复制293混淆符号、ICU偏移或熵恢复画像到280。正确处理：独立读取固定官方源定义，完成实际原生矩阵、执行体及TLS准入。

### 6. Tests Required

- 两版原版及精简适用原生矩阵、真实TLS CCH独立复算；工具/thinking、Unicode、多轮、流式、取消和26MiB正文。
- 真实Gateway→私有sender→两版执行体：UA/默认/账号画像、六路混合容量、暖命中、凭据轮换、版本冲突及部分制品缺失的零发送拒绝。
- 共享物理许可、取消其它版本补位及真实退出归还；历史293序列化、未知枚举、单版/双版低额度配置准入和升级资源身份。`native_exec_accepts_finite_budget_and_preserves_config_validation`核有限/零额度、零worker、非法路径与缺制品；`native_version_selection_preserves_finite_budget_and_installation_boundary`核两版选择、128MiB实际额度保持与旧单版安装边界。
- 平台签名及旧平台回退回归、两份历史选择归一、退役入口已鉴权410及零副作用；各版准备代次／时效独立投影。
- `verify_native_runtime_versions.py`：版本冻结、旧发行回执失效、部分就绪、280诊断入口及明暗390/1280px。
- 固定源重复构建、CI准备路径、脱离源码/Bun的独立部署，以及两版真实TLS旁路探针与独立实收摘要对照。


## Scenario: 固定 293 内核修订的签名分发

### 1. Scope / Trigger

- 为 V3 单账号在线升级生成受信附件，固定官方版本和来源。账号排空及 sender 轮换由 bench 的 account-runtime-v3 合同所有。

### 2. Signatures

- sealRuntimeRelease(release,binary,keyPath,output): Promise<RuntimeRelease>；CLI 为 bun scripts/seal-runtime-release.ts <发布标签> <分发文件> <Ed25519私钥文件> <新目录>。
- 输出 runtime-release.json、runtime-release.sig（64字节原始签名）、ccrb-runtime-linux-x64。

### 3. Contracts

- 只接受 v0.1.0-beta.N（正整数且至多9位）、Linux x64、官方2.1.293及当前来源SHA256，worker_schema=2、raw_input_protocol=1、resource_contract=1。
- 清单 schema_version=1，包含 release、platform、asset、source_version/source_sha256、launcher_sha256/launcher_bytes、image_sha256/image_bytes。分发不超过27933052字节，执行体不超过128MiB。
- 签名覆盖 UTF-8 JSON 与末尾换行的精确字节。私钥仅在发布端，部署信任根提前固定；未验证的外部构建清单不能直接获得受信身份。签署前必须完成最终产物的行为准入。
- 工具从分发文件旁读取构建清单，签名前与复制后均核对实际分发SHA；输出目录必须全新。异常清理本轮新目录。
- 配方10给外层加载器加ELF Build ID用于制品定位，实际内存执行体仍独立核验。每个新配方重复构建并比较分发/执行体摘要。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 来源、大小、摘要、标签或私钥类型不符 | 拒绝签署 |
| 输出目录已存在 | 拒绝覆盖 |
| 复制后摘要不符 | 清理新输出并失败 |
| 仅构建或签署成功 | 仍需最终产物行为准入 |

### 5. Scenarios and Examples

- 正常：两次独立构建摘要相同，对最终哈希完成原生及消费者离线验证后签署，部署预登记公钥。
- 边界：外层加载器不同、执行体相同，仍须实际运行每份候选加载器并核验真实进程。
- 错误用法：签署任意下载清单后直接上线。正确处理：先核来源、重建配方和行为证据，再由发布者批准对应实际SHA。

### 6. Tests Required

- tests/unit/runtime-release.test.ts：签名覆盖原始字节、字节改动使签名失效、分发文件被替换时拒绝。
- scripts/testing/cc2api-native.ts：签名候选的切换/回滚真实PID，零模型预热，HTTP/SOCKS TLS实收及私有协议保真。
- scripts/testing/standalone-native.py：新候选显式传入 expected-launcher/expected-executable，在无外网固定容器核验真实映像和有限资源。

