# 收缩实施计划

- [x] 恢复当前任务、用户四项授权和现有 inline 路由。
- [x] 保存回退前源文件、任务材料、规范和 Git 差异快照。
- [x] 精确撤回其余扩展并核对所有并行修改。
- [x] 实施目录名、标签集合、健康回执及 V2 既有回执四项清理。
- [x] 运行必要回归及独立监督复核。
- [x] 同步四项最小规范并核对交付门禁；原工作区 Git 分叉保留，隔离候选另行预检。

## 基线与证据

回退前快照 /tmp/runtime-admission-shrink-ue_url0q；监督快照 /tmp/runtime-admission-supervision/minimal-scope-before。原始补丁逆向预演保存于前者 inverse-state.json / inverse-log.json。既有完整方案的验证仅作为历史证据保留，最终按收缩后的实际 diff 判断有效覆盖。

## 交付边界

当前分支存在其它工作历史并与远端分叉，提交推送继续沿 trellis-push 的精确范围及历史归属门禁。

## 当前实际增量

产品文件共 7 个：

- `deploy/flower2api/manage.py`：去掉目录名包含 v3 的条件。
- `services/orchestrator/native_sender.py`：按标签集合判断当前支持的 293。
- `services/orchestrator/cluster_deployment.py`：健康只比较所需字段；该文件的其它已有镜像同步修改保留。
- `images/account/tui_sender_launch.py`：沿固定入口读取原安装回执，摘要加入原缓存键。
- `images/account/cli-version.sh`：原 npm 安装及旧私有回执的可读权限准备。
- `services/orchestrator/account_runtime.py`：原 293 准备分支识别私有回执。
- `services/orchestrator/storage_assets.py`：备份来源证明兼容 root 只读公开回执。

关联测试 4 个文件：test_tui_sender_launch.py、test_account_runtime.py、test_native_sender.py、test_storage_backup.py。既有测试内容保留，新增/调整仅覆盖当前四项。

## 收缩验证

- 账号 TUI 89 项通过：/tmp/runtime-admission-minimal-tui-final.log。
- native_sender、cluster_deployment、account_runtime 共 161 项通过：/tmp/runtime-admission-minimal-orchestrator.log；追加的私有回执准备断言定向通过：/tmp/runtime-admission-minimal-preparation.log。
- manage 与 storage_backup 共 53 项通过：/tmp/runtime-admission-minimal-deploy.log。
- 原 npm 安装在 umask 077 下的实际 UID 1001 执行，以及旧私有目录迁移包含于 5 项 ManagedProgramTests：/tmp/runtime-admission-minimal-install.log。
- Rust cargo check --locked --all-targets 通过：/tmp/runtime-admission-minimal-cargo-check.log；runtime bun run typecheck 通过：/tmp/runtime-admission-minimal-typecheck.log。
- 独立四项实际入口复验通过：/tmp/runtime-admission-supervision/minimal-check.json。实际根/健康身份错误及损坏程序均维持原拒绝。
- AGY 未跟踪生成清单沿原 build_resources(root) 重建并通过 verify_resources，恢复 source_sha256/resource_hashes 两字段及 5 资源；已撤头文件引用为零。
- 独立核对确认原 NativeCredentialProfile 逐字保留，AGY 历史工具函数逐一 AST 保留，节点部署仅目标健康比较函数有本任务语义变化。
- 当前 Check-All full 按收缩后的 PRD/设计映射，四项及撤回边界均闭合，当前 CHK/FBK 为零。原完整方案的发现和验证只作历史记录。

## 最终收口

四项产品改动限定为上述 7 文件，配套测试为 4 文件，规范仅新增四项最小合同及回执权限事实。原统一制品体系和相关新机制已撤回，其他任务语义通过独立逐段核对保留。当前源代码检查通过。

原工作区 Git 为 flower2api 领先跟踪分支 11、落后 356 个提交，含其它工作历史；按既有 Push 规则保留现场等待分支归属处理。当前任务维持 in_progress，代码阶段已完成。

## 最新正式基线上的隔离候选

- 基线为已验签正式 v1.50.6 的源码 b96e9cc35fa6b815b0ea7df47ff205a5b26937c1，签名目录序号 [315,1]。
- 本次候选沿该发行已有 _program_install(version) 与 configured_cli_version，分别读取 293 和已发布直发 2.1.321 目录中的既有回执；保持原版本选择，旧缺回执沿所选版本的原回退 SHA 核验。
- 最新基线验证：账号 TUI 199、直接编排 162、部署 53，共 414 项通过。日志分别为 /tmp/runtime-admission-release-tui.log、release-orchestrator.log、release-deploy.log（同 runtime-admission 前缀）。
- 独立实际入口验证为 /tmp/runtime-admission-supervision/release-v2-check.json 及 release-local-check.json；覆盖非直发 293、直发默认 321、直发显式 293 的回执和损坏边界，及其余三个局部改动。
- 产品仍为 7 文件、测试 4 文件、规范 1 文件。发行元数据为已确认的 v1.50.7，四条版本说明已写入并通过平台版本合同检查。

## 已确认的交付执行

用户已对精确 22 文件、两次提交推送及 v1.50.7 正式发布计划回复确认。业务提交 3941924ca277df8afc41fe528a6ea3624225396e 已成功推送至 origin/flower2api，实际文件集合与计划 13 项一致。任务记录由 task_progress.py 原子写入最终代码交付进度及确定性 Close，再按已确认的 9 个任务文件提交推送。后续执行正式 v3-release.yml（publish=true），并核对运行来源、发行附件、签名目录与版本说明。
