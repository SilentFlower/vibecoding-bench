# 当前制品身份与消费者

## Claude V1

- `native_sender.stage_asset` 当前只接受固定版本、SHA 和大小；`manage.build` 把其返回值写进构建清单的 `native_runtime`。
- `build-runtime.ts` 已生成包含 `source.version/sha256`、`launcher.sha256/bytes`、`image.sha256/bytes` 的构建报告。
- `NativeSenderConfig` 和 `NativeRuntimeConfig` 当前携带程序路径、历史发行引用与内核代次；`ReleaseArtifact` 需要路径及分发、执行体四项身份。
- `native_runtime.artifact` 当前把四项身份直接写成常量；运行前核对分发文件，握手后核对真实 `/proc/<pid>/exe`。
- `profile.verifyRuntime` 当前通过 `COMPACT_RUNTIMES` 寻找固定身份。原版模块适配由 `PROFILE_293` 拥有。
- CRIU 和 TLS 观察器均依赖精确执行体，身份变更需覆盖相应消费者，恢复模板按原配套版本匹配。

## Claude V2

- `cli-version.sh` 的受管安装流程写入 `.v3-cli-install.json`，包含 `schema=1`、`protocol=2`、`version`、`program_sha256`、`lock_sha256`、`package_sha256`。
- `_open_program` 核对安装根、实际程序范围、文件所有者和写权限；`_verify_inode` 另用固定 SHA 核对程序。
- 当前编排在 `account_runtime.py:1046` 专门准备 293。`tui_v2` 私有配置目前只提供预留容量；Rust `SourceConfig` 使用显式字段解码。
- 采用受管登记时，编排准备、Python 启动与 Rust 私有配置消费需要同步，已有会话冻结自己的原版本。

## AGY

- `build_resources` 编译观察器和回收库，并生成 `resources/admission.json`。现有字段为 `source_sha256` 和 `resource_hashes`。
- `agy_kernel._inventory/_receipt` 校验候选，并将 `source_sha256`、`protocol_version`、文件摘要写入候选登记。
- `AgySenderConfig` 当前包含源 SHA、路径、工作根、并发和内存，`validate` 要求 SHA 与 Rust 常量相等。
- `ImagePool`、映像 broker/接收者、`storage.binary`、监督器、`native_bridge`、队列读取器和 CRIU 准入分别使用固定源身份。
- C 观察器的 `SOURCE_SHA` 和回收库的 `SOURCE_BYTES` 同时写在源码里；运行前还核对固定偏移处的机器码。版本身份可以由配套构建资料生成，偏移处的实际校验保留。
- `agy_auth`、Docker 构建和授权制品登记也绑定原版身份，需与执行制品的来源保持一致。

## 已确认的技术边界

- 制品摘要来自受管构建、安装或候选登记。公开业务请求只引用服务器已选定的环境。
- 单一登记需要分别携带分发和执行体身份，两个不同文件各自验证实际字节。
- 兼容旧配置需要有明确的历史来源。集中维护旧兼容记录可覆盖当前缺少完整登记的镜像。
- 本轮工作目录中的 TUI 交付代码早于远端已完成任务；实施时以工作区实际入口为准。
