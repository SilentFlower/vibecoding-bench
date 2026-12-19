---
applies_to: [services/runtime/**]
triggers: [运行时压缩, 第一方遥测]
---

> 本文源码路径及命令以 `services/runtime/` 为工作目录。

# 运行时压缩适配与第一方遥测

## Scenario: 官方运行时压缩与新版本适配

### 1. Scope / Trigger

- 升级官方源版本、Bun 基底、模块绑定、资源裁剪策略或打包工具时，重新执行本节准入。当前脚本只接受已核验的 Linux x64、官方 2.1.293 与 Bun 1.4.3；本节提供适配顺序，不表示脚本已支持任意新版本。
- 可复用路线为：核对来源和容器 → 从源码模块重建桥接专用依赖闭包 → 按固定环境裁剪资源 → 压缩完整执行体并加入内存加载器 → 验证独立部署、原生行为和常驻速度。先减少不需要携带的内容，再选择压缩方式；仅给完整官方程序加壳不能替代这套验证。
- 实现入口为 scripts/build-runtime.ts、scripts/runtime/{image.py,compile.ts,loader.c}；最终操作说明见 [docs/runtime.md](../../../../services/runtime/docs/runtime.md)，293 的历史方案及最终证据见 [验收记录](../../../../docs/migrations/runtime-footprint-acceptance.md)。

### 2. Signatures

- buildRuntime(args: string[]): Promise<void>：`bun scripts/build-runtime.ts --source <固定官方文件> --out <尚不存在的产物> [--sevenzip <固定7zz>] [--sdk <固定SDK归档>]`。
- 容器内部步骤：`python3 scripts/runtime/image.py extract <来源> <临时模块目录> <源SHA256>`；`python3 scripts/runtime/image.py prune <专用ELF> <执行体> <裁剪报告>`。它们由构建驱动调用，不是任意版本的通用提取器。
- benchmarkRuntime(args: string[]): Promise<void>：`bun scripts/benchmark-runtime.ts --binary <候选文件> --reference <固定标杆> --output <证据目录>`；候选及标杆均须通过脚本的身份核对。

### 3. Contracts

1. **固定每版输入**：先记录官方版本、完整 SHA256、实际 Bun 版本/revision、模块路径及原生接口定义。293 的来源在 src/runtime/293/source-profile.ts，产物在 src/runtime/compact-profile.ts。新版本必须重新定位并读取实际定义，不能只替换这两处哈希、混淆符号或版本字符串，也不能拿另一个项目的定制程序充当官方来源。
2. **核验容器后提取**：校验 ELF 架构/节表、Bun 尾标/长度/模块表、各指针和路径、编码及 loader；拒绝越界、重复和未知记录。提取到临时目录，保留可读模块/资源及逐项摘要；专用构建不复制原版整套应用字节码与共享缓存。293 的模块数、标志、ICU 偏移和摘要是版本专属断言，新版本须重新测得，不能删除断言让未知布局继续执行。
3. **闭合依赖后重建入口**：只引用桥接需要的原生构造、发送、配置和会话接口。通过 AST 转换已核验的静态 import.meta.require/辅助调用，使 JS、文本及通过路径读取的压缩资源可打包；逐项记录模块摘要、转换位置、内建模块和残余动态调用。空 metafile imports、接口 typeof 正确或一次导入成功均不代表闭包成立；残余动态路径须逐项说明可达性，并用脱离提取目录的真实请求验证。不能全局替换字符串、强改所有引用为静态 import 或为未知工厂添加纯调用标记。
4. **保留已验证的原生能力**：当前通过原版 BUN_OPTIONS 加载构建驱动，Bun.build 的 compile.executablePath 指向已核验原版；env='disable'，关闭 dotenv/bunfig/tsconfig/package.json 自动加载，保留函数名。构建前及裁剪前核对固定原生节；裁剪后 .text、.bun_builtins、.data 必须不变，.rodata 的预期变化单列。其它可追溯 Bun 基底须重新通过真实 TLS 发送、FetchSession/CCH 回归；通用 Bun 的版本相近或 trim 选项不报错都不构成兼容证据，不用 JS 补写缺失 CCH。
5. **按实际使用范围裁剪资源**：当前 LANG=C.UTF-8，保留 ICU root/en/en_*、共享池/索引、完整字符及规范化数据、全部 brkitr 规则/字典。仅清零不需要的 locale 定制资源并压紧目录，保留项地址不动；293 为 3990 项保留 801 项、移除 3189 项、清零 5839120 B。此步骤降低待压缩数据的熵，不缩短 ELF 或保证 RSS 同比例减少；不能把桥接专用产物宣传为完整多语言 Intl CLI。新增 locale 能力或升级 ICU 时重做保留集合及回归。
6. **对完整可执行产物计量**：当前固定 7-Zip 26.05 的 BCJ2 + 三路 LZMA2，主流字典 128 MiB/fb=273、其余两路 16 MiB，单线程并关闭归档时间字段；完整参数以 recipe.archive 为准。C SDK 的解码/SHA256 部分静态编入自有加载器，工具及 SDK 归档均核验 SHA256。比较的是包含加载器及全部新增专属依赖的最终 stat 字节数，不是归档大小或 Bun.build 的 BuildArtifact.size。当前上限为固定 vm2api 标杆的 27933052 B，换标杆须另行固定身份及验收目标。
7. **分开核验三种身份和空间**：官方源、外层分发文件、解码执行体各有独立 SHA256。加载器限制单个非目录载荷、检查解码长度/SHA256，写入封存 memfd，释放解码缓冲后 fexecve，同 PID 执行；控制层经核验 FD 启动，并在握手后检查 /proc/<pid>/exe。外部 manifest 只作证据，不能自行授信；接纳表内的最终身份必须绑定完整验收，失败候选不得交付。部署文件、磁盘展开、内存文件及 RSS 分列。
8. **把启动成本放在进程边界**：正常串行作业复用单账号进程，每轮仍建立新原生根和取消/日志作用域，遵守上一场景的终态加 idle 合同。当前本地构造初始化在 worker_ready 前完成且在模型发送前中止，成本计入启动至首轮完整完成；不能靠提前 ready、漏算解包或每轮重新启动来宣称达标。

构建报告为 `<out>.manifest.json`，schema_version=1；下列实际字段是每版复核入口，不应另外维护一份可自行授信的部署清单：

| 字段 | 类型与含义 |
| --- | --- |
| source.version、source.sha256 | string；固定官方来源身份 |
| kernel.version、kernel.revision、kernel.sections_before_prune | string、string、Record<string,string>；实际基底和裁剪前原生节摘要 |
| launcher.sha256/bytes、image.sha256/bytes | string/number；外层及实际执行体各自身份和字节数 |
| deployment.files、total_bytes、limit_bytes | `{name,bytes,sha256}[]`、number、number；完整必需部署集合及预算 |
| deployment.required_external_files、existing_system_libraries | string[]；新增外部依赖与既有系统库分别登记 |
| deployment.disk_expansion_bytes、memory_file_bytes | number；磁盘展开与内存文件分别登记，不能相互抵扣 |
| recipe.bridge_sources、archive、gcc、tool_sha256、sdk_archive_sha256、sdk_files、icu | 源码摘要、参数、编译器、工具/SDK 身份及资源策略；变更后重做产物验收 |
| closure.mapped_modules、rewrites、native_imports、remaining_dynamic_calls | 依赖映射、转换位置、内建模块及残余动态调用审计 |

### 4. Validation & Error Matrix

| 条件 | 行为或准入结论 |
| --- | --- |
| 来源/工具哈希错误、未知 ELF/Bun/ICU 布局、路径或资源异常 | 构建失败，不以放松断言或读取旧提取目录补齐 |
| 输出或同名 manifest 已存在 | 拒绝覆盖；来源、其它项目及旧产物保持原状 |
| 来源或桥接源码在构建期间变化、最终文件超预算 | 不输出可接纳产物，清理临时目录 |
| 归档、解码长度/SHA256、memfd 或封存/执行失败 | 加载器非零退出，不自动回退或从磁盘展开 |
| 未登记分发文件、实际执行体不符或运行时文件被替换 | 发送前拒绝或隔离进程，不能依赖 manifest 授信 |
| 缺 CCH、支持输入/Unicode 行为退化或多轮状态污染 | 兼容性不通过；不能删减原有覆盖换取体积 |
| 部署体积超预算或安全/兼容验证不通过 | 保留失败证据，候选不得作为达标版本交付 |
| 历史三项相对速度诊断未通过 | 保留原样本、passed=false 及退出状态；当前延迟已获用户接受，不据此声称旧性能目标达标，也不放宽安全/兼容约束 |

### 5. Scenarios and Examples

- 正常：固定官方输入，在两个独立临时目录以同一工具/源码/配方构建，比较分发及执行体 SHA256；审计数组可按条目集合比较，不能忽略二进制差异。当前 CLI 缓存/遥测产物为 27383864 B（26.12 MiB），它是本版结果，不是对新版本的体积保证；完整身份与证据见 docs/runtime.md。
- 边界：先隐藏原版、项目 src/scripts、提取目录与旧临时文件，再在独立 HOME/网络命名空间用合成凭据完成真实回环请求和 shutdown；部署只留下清单中的必需文件。普通 API 和原生入站分别验收。当前内存执行体约 107.60 MiB，与磁盘 26.12 MiB 分列。
- 错误用法：拿到新版本后只改 PROFILE_293.sha256，沿用旧模块名和 ICU 偏移。正确做法是先重新测定容器、原生符号及资源合同，适配构建，再对最终哈希运行全部准入；当前 293 入口继续只接受原有固定来源。
- 错误用法：用压缩包或 --version 耗时证明体积/速度达标，或把用户接受延迟改写为 benchmark 通过。正确做法是比较完整可执行部署集合，保留协议边界的总启动、就绪后首轮及暖复用实测和原诊断结论；各阶段中位数不能相加代替总耗时，不为追赶旧目标引入未验证的研究裁剪。

当前版本的可执行验证入口如下；未来适配须先更新各入口内的来源/版本绑定，不能把命令成功假定为支持新版本：

```bash
bun scripts/build-runtime.ts --source /绝对路径/固定官方文件 --out /绝对路径/新产物
CCRB_TEST_CLAUDE_BINARY=/绝对路径/新产物 bun run test:native
bun scripts/benchmark-runtime.ts --binary /绝对路径/新产物 --reference /root/project/vm2api/share/wrap-cli/cli-node --output artifacts/runtime-benchmark
```

最后一条命令为历史相对速度诊断，原 1.10 倍判断不等于当前版本的准入条件。

### 6. Tests Required

- 构建负例：损坏来源/原生节、未知标志/编码/布局、越界和重复路径、缺资源、超过预算 1 B；断言失败、不生成最终产物且来源未变。当前故障夹具及原始结果保存在上述验收目录，不把临时研究脚本当作通用产品命令。
- 闭包与独立部署：核对模块/资源摘要、原生扩展及每个残余动态调用；隐藏构建输入后完成所有支持路径，记录运行生成文件；只跑导入探针不算通过。
- 原版及最终候选分别执行 tests/native/native.test.ts，独立核对真实 TLS CCH、头部、metadata/billing、父子与压缩标识、工具/thinking、流/非流、Unicode、原始响应和单次发送。默认 Intl、en/zh/ja/th/ar 分词、组合字符及 emoji 另作原版对照。
- tests/unit/{profile,engine,worker-protocol}.test.ts 及 tests/integration/control.test.ts：未知身份/文件替换拒绝，同 PID 多轮的状态隔离，取消/错帧/迟到帧后重建且不重放，关闭不留孤儿进程。
- scripts/benchmark-runtime.ts：交错且反转顺序，两方各五个新进程、每进程六轮；同输入、回环上游和响应负载，每轮一次实际发送。直接保留 startup_to_first_complete_ms、ready_to_first_complete_ms、后五轮 elapsed_ms 及三项中位数；旧 ≤1.10 判断只作历史诊断，不改原失败样本。RSS、额外文件、页缓存及协议/控制面边界单列，计时期间不并行压缩。
- 重复构建：固定所有输入和工具，在独立构建目录至少两次生成，断言分发及执行体哈希一致、部署文件总量达标，重新核对 manifest 与实际 /proc 执行体；来源或配方变化后不能沿用旧产物的通过结论。全部验证继续只使用合成凭据、专用 HOME 和无外网回环。


## Scenario: 默认关闭的官方第一方遥测

### 1. Scope / Trigger

- 本机开关贯穿控制配置、worker 能力握手、原生事件采集及进程退出。类型和校验由 src/shared/runtime-policy.ts 持有，原生生命周期由 src/runtime/293/telemetry.ts 持有。
- 当前导出仅适用于已核验的官方 293；增加或升级遥测接口必须先读取实际定义，同步 source-profile/native 类型及构建输入，并重新验证原版与精简产物。

### 2. Signatures

- readTelemetryPolicy(value: unknown): TelemetryPolicy；TelemetryPolicy 为 off/on。
- createNativeTelemetry(bindings: TelemetryBindings, policy: TelemetryPolicy, isBusiness: () => boolean): NativeTelemetry；start(): TelemetryHandshake；close(): Promise<void>。
- TelemetryHandshake 为 `{policy:'off',state:'off'}` 或 `{policy:'on',state:'initialized'|'suppressed'}`；worker_ready.telemetry 可选，由 isTelemetryHandshake 和 decodeWorkerFrame 校验。
- Engine.telemetryState?: TelemetryState；GET /api/health.runtimePolicy 为 `{cachePolicy,telemetry,telemetryState}`。TelemetryState 为 off/pending/initialized/suppressed/unavailable。

### 3. Contracts

- CCRB_TELEMETRY 默认 off，显式只接受 off/on；readConfig、直接 NativeEngine/createEngine 及 worker 入口均校验。配置固定到引擎/物理进程，修改后关闭并重建，不能从请求头或正文启用。
- off 从模块初始化、bootstrap、业务复用到退出均保持遥测关闭，不调用官方 logger 初始化、业务采集或退出上传；不主动删除专用目录中的历史遥测文件。
- G_o 事件接收器在 initializeCli 前注册，初始化及 bootstrap 保持关闭，并使用业务 ALS 许可筛选。每轮结束撤销许可，迟到回调不能借下一作业的状态采集；on 只在 bootstrap 收口后启用。
- on 移除 DISABLE_TELEMETRY、CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC、DO_NOT_TRACK 的本轮关闭键，再调用官方 a4 检查资格。原生策略抑制时恢复关闭键，报告 suppressed；允许时先 Jb 配置第一方 HTTP 客户端的代理/CA，再 SLe 初始化 logger，成功才报告 initialized。不能只写字符串 0 或假设模型 FetchSession 已替第一方客户端配置网络。
- 自动更新、错误上报及 GrowthBook 远程功能配置分别保持禁用；不初始化含第三方通道的完整 CLI analytics sink。本轮只使用官方第一方鉴权、metadata、指标和 exporter，不补造事件或模拟进程指标。
- 官方 gyr 负责采样，模型目录 Nco/w9t 就绪后登记 gDn(tt()) 并由 Yus 脱敏，再交给 Jk。同步重入守卫防止元数据依赖递归记事件。可等待事件的接收回调也立即返回，实际采集在后台；目录等待和错误不得进入模型响应背压链。
- 最多跟踪 128 个进行中的原生采集承诺；这是退出收口集合，不是桥接自有事件队列。超限或采集失败丢弃遥测，批处理及重试仍归原生 exporter。
- close 停止接收新事件，等待已开始的采集并并行启动 MDs/bLe，整个清理预算 1000 ms，配合控制层 1500 ms 强制退出宽限。取消/强制退役可丢弃遥测，不能为补传重放模型、改变响应字节或下一轮归属。
- off 是本机关闭状态；pending 表示 on 尚无初始化完成的 worker；initialized 只证明 logger 初始化，不证明上传成功；suppressed 来自官方资格检查；unavailable 表示 demo/旧握手没有该能力。读取 health 不启动 worker，也不报告伪造的上传成功率。
- 旧握手没有 telemetry 时仅兼容 off；显式 on 缺能力或回显不同按配置错误隔离，业务发送为零。新精简身份须经双次构建、实际执行体、独立部署、完整原生回归及两项配置四组合证明后登记，外部 manifest 不授信。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| 非法配置值 | native_configuration/503，在启动或直接引擎入口失败 |
| 显式 on 而旧 worker 缺能力或回显不符 | native_configuration/503，隔离且业务请求不发送 |
| 畸形握手，如 off/initialized 或 on/pending | runtime_protocol/502，不能以配置猜测实际状态 |
| 官方 a4 返回 false | suppressed，模型服务按原策略运行，不初始化或上传 |
| 原生网络/logger 初始化同步异常 | 受控 native_configuration/503，不回显原生秘密 |
| 元数据采集失败、超限或退出上传失败/超时 | 丢弃或有界退出，模型单次发送及原始响应保持 |

### 5. Scenarios and Examples

- 正常：本机 on，bootstrap 不采集；业务主请求和子代理产生原生事件，经同一显式代理/CA 上传，事件入口 cli、身份和会话来自各自原生业务作用域。
- 边界：on 但原生策略不允许时显示 suppressed；demo 为 unavailable。接收器返回 500 或持续等待时，health 可保持 initialized，但不能说明已上传成功，模型不重试。
- 错误用法：删除关闭变量便声称遥测已开启，或补造 tengu_init/api_success 作为证明。正确做法是接入固定版本官方初始化和真实事件链，以无外网回环实收验证。
- 错误用法：在模型响应路径 await flush，或为了退出遥测等待超过进程宽限。正确做法是后台采集、总计 1000 ms 的有界关闭，允许退出时丢弃遥测。

### 6. Tests Required

- tests/unit/telemetry.test.ts：默认值与非法值、off 零调用、原生抑制、初始化异常、采样/脱敏、目录等待、同步重入、128 承诺上限及永久等待的一秒退出。
- tests/unit/{engine,worker-protocol}.test.ts：状态来自实际握手、旧能力拒绝时零作业发送、畸形配置/状态组合拒绝，默认旧握手继续兼容。
- tests/native/native.test.ts：原版和最终精简均执行 preserve/sub2api × off/on，真实 TLS 模型正文/CCH、响应、业务会话及 cli 入口一致；off 零上传、on 实收原生事件，无 bootstrap/其他 API/明文 HTTP forward。
- 同一原生套件覆盖遥测 500、慢响应、有界关闭、开启后取消/退役/重建及下一业务归属；每作业只有一次模型发送，真实上游为零。使用独立合成 HOME/config，不触发真实账号或付费推理。

