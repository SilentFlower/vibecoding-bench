# 主窗口监督记录

## 授权与执行位置

- 用户在完整 Brief 后指定截图中的既有窗口实施，并要求主窗口持续监督、推进、验证和完成。
- 实施会话 `01a23633-b1c8-7752-a0be-5b31b899a5fd`，监督会话 `01a2360a-ac0b-7db2-94c0-e61b0af9b706`。
- 实施目录 `.deploy/v2-first-output-overhead-20261202/source`，基线 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`；与策略任务的组合目录为同级 `composed`。
- 普通线程消息接口因目标已有活动写入者返回错误。经原项目 `CodexTransport` 与 `bind_embedded` 核对原线程、cwd、精确写锁和前台 PID 后，通过已存在的原生 `thread/queue/add` 送达交接。目标已实际执行并更新进度文件。
- 当前目标是内置前台，`read_thread` 会显示 `notLoaded`，未结束回合在读取结果中显示 `interrupted`。实际会话日志仍持续写入，当前没有相应的 `turn_aborted` 事件；以真实工具输出、事件及产物判定进度。

## 已完成监督核对

- 读取四个核心实现及测试差异，核对 `_cli_peer` 全部调用方、摘要前缀调用点、宿主/内核构建归属。
- `tui_sender_launch.py` 包含于热内核，`tui_kernel_mux.py` 为 HOST 模块，交付需同时包含宿主与内容寻址内核。
- 独立执行 1200 组 canonical/full/prefix 对照，覆盖空数组、31/32/33 与 63/64/65 批次边界、负下标、超长前缀、字符串/内容块、Unicode、转义、嵌套工具缓存标记和数值扩展。摘要均等于原规范化编码，输入对象保持原值。
- 已直接读取独立账号 253 项与组合账号 263 项通过输出。正式 Check-All 仍需以最终文件摘要判断证据有效性。

## 待闭合观察

1. 有限内存：合成 cgroup `memory.max=512 MiB`、`memory.current=400 MiB` 下，现有 `TuiProcessRoom` 的进程额度为 1，`take()` 返回 `sender_memory`。空闲 worker 保留在 1 GiB 以下时，需核对这种合法预算中已有压力路径能否释放驻留；不能仅将启动拒绝记为正确性通过。已送实施窗口要求核对可达性并提出最小方案。
2. 性能时段：18:26 本地主机 I/O 压力 avg60 some=67.78%、full=61.77%，当时本任务同时复制编译缓存并运行多组实验。已要求性能对照在本任务重型复制与编译结束后串行运行，保留已有受压和失败样本。
3. 回收后首请求：第一轮真实 worker 已完成工具等待跨 120 秒、交错证明失效、完全空闲约 123 秒后退出与名额归还。状态查询在新进程启动时出现 `readiness_source`。最终验收要闭合重建后的业务请求，解释状态查询过渡的既有行为。
4. 热续轮口径：夹具先确认网关持久化上一工具终态，再以实际 `live_process`、同一 PID/启动时刻判定热续轮。原新 PID 样本单列。缺失 `message_stop` 的流保留并说明，首输出统计与流完整性分别核对。
5. 另一窗口修改持续进行；组合证据绑定 `composition-inputs.json` 中的精确快照，最终对齐时核对后来变化。

## 当前结论

参数维持用户所选 1 GiB 与 120 秒。主窗口对 60/120 的最新答复明确选择 120 秒。正式验收与交付继续推进。

## 统一发版接管与增量修复

- 用户再次明确实施继续由两个原窗口负责。主窗口协调、独立审查、组合验证与统一发版。策略窗口已回报 19 个业务／测试文件、255 项账号测试、864 项 Rust 测试通过及 22 项原跳过，最终交接待其写入结果文件。
- 已读有限预算补充证据：真实 512 MiB cgroup 与节点共享锁均复现完全空闲约 291 MiB worker 占住启动余量。根因是既有压力候选仅覆盖 driver 的 CLI，会话数为零时无法回收宿主 worker。按 R4 保持合法有限预算的目标增补 R4a，交性能窗口实施实际启动压力下的单次安全退场。正常 1 GiB／120 秒策略继续生效。原生交接队列回执 `01a2365b-6064-7802-bc5b-3092d1066b2e`。
- 已独立逐段审阅两侧 startup／摘要／恢复账本／关键回调／私有部分用量差异，核对共享 `tui_session.py` 的组合点。正式组合与最终检查待压力修复交付。
- 签名更新目录已用仓库原公钥验签。目录提交 `9c3ccc4e2cb616f0c9f8b3f737af18a955497044`，序号 `[322,1]`，最新 `system-ci-46822523756-1`／v1.50.13。control、account 和远端 flower2api 均为 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`。原始目录、发行清单、签名与核验摘要保存在 `.deploy/v2-unified-release-20261202/evidence/published-baseline/`。读取签名使用固定 Git blob 身份，避开 Contents 对二进制载荷的转换。

## 外部清理误删后的恢复

- 18:50 起发现策略与发行证据目录消失，18:52 核实整个 `.deploy` 已删除。WSL 清理协调窗口随后从 Windows 原生会话 `01a2364a-d472-7351-a5b9-b9c56d03d5aa` 的实际记录定位到逐项清理及整目录删除。相关清理进程已退出。
- 主窗口保全两任务材料、三个会话完整 JSONL、清理范围记录及存留测试日志，位置 `/root/.local/state/flower2api-release-recovery-20261202/supervisor-backup`，含逐文件 SHA256 清单。原证据目录中的文件以实际恢复结果逐项核对；仅凭旧路径不视为仍然可读。
- 从真实 GitHub flower2api 重新建立干净统一检出 `/root/project/vibecoding-bench-release-recovery-20261202`，HEAD 仍为 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`。
- 两个原实施窗口继续各自恢复。性能源码当前位于 `/root/project/v2-first-output-overhead-recovered-20261202/source`，已恢复既有改动并实现 R4a，258 项账号测试及 14 项容量测试通过。策略窗口在 `/root/project/vibecoding-bench-policy-recovery-20261202` 按实际文件改动记录恢复 22 个交付路径，并以原冻结补丁摘要核对。
- 验证按精确源码和实际输出复用：命令、环境、退出码及结果可从原 JSONL 核验时保存带行号摘录；缺失的必要验证补跑。统一签名基线重新下载验签，最终组合独立验收继续由主窗口负责。

## 最终组合独立验收

- 最终源码 `/root/project/vibecoding-bench-release-recovery-20261202`，基线仍为 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`。33 个业务／测试／规范文件包含三个共享合并点：`tui_session.py`、`runtime_transport.rs`、`tui_sender.rs`。唯一额外整合格式修改是 `cfg(test)` 内 status 调用链拆行，逐字核对其余内容一致。
- 主窗口运行账号 268 项、容量 14 项、编排／分发 47 项，通过。编排节点测试在含 Docker Python 依赖的项目虚拟环境补跑；其余 37 项使用系统 Python 通过。最终组合默认 feature 的完整 Rust 测试为 866 通过、22 原有跳过，命令与原输出已核对。原验收 feature 缺 CA 的失败日志独立保留。
- 主窗口重新执行 1,200 组历史／前缀随机等价验证及 160 万字符 Unicode 大历史，结果一致，输入对象保持原值。数据库定义 bench 6、gateway 20 通过。Rust 格式仅保留基线已有差异。
- 组合两固定 CLI 的 6 秒策略延迟场景通过；连续两次断流加 sender 重启通过，7 笔生成对应 7 条用量，两个工具各一次，竞争及重读零新增提交。独立 begin/failed/complete 通道失联时，最终组合约 2.77 秒由控制文件唤醒并以 503 收口，模型实收零次。
- 真实 512 MiB 下首业务压力恢复通过。主窗口在 4 GiB 下独立观测约 120.17 秒实际退场、登记与租约归还，并用正确的 `verify-worker-business-deadline.py` 对替代 worker 注入 1.250 秒延迟。首条原业务约 3.181 秒完成，HTTP 200、预期正文、end_turn 和模型一次。较早的 `first-business-delayed-combined.log` 实际为正常重建，显式延迟证据以 `first-business-delay1250-combined.log` 为准。
- 公平 ABBA 使用同一 Bookworm Rust 1.96、dev profile、两个验收 feature、封存前端与固定 CLI，共 60 笔请求，全部尾帧完整且输入一致，每场景每版本 6 样本。首输出中位数毫秒：冷文本 1448.23→1434.64；冷工具 1429.01→1383.88；热工具 181.88→187.35；密集短历史 1686.19→1716.24；大历史 2010.17→1868.83。结果按场景报告。
- 组合证据根为 `/root/.local/state/flower2api-release-recovery-20261202/release-evidence`，含 `composition-inputs.json`、各实际命令 `.run.json`、`benchmark-final-summary.json` 与 PSI 记录。Check-All 为 full、三个维度通过、无剩余 CHK／FBK。Update-Spec 为 written，更新启动许可、摘要复用、回收与业务期限合同。
- 签名目录与远端分支再次回读保持原 v1.50.13 来源。拟定补丁版 v1.50.14，发行元数据预览已通过原校验器与版本递增校验。任务保持 in_progress，下一步为精确计划确认、同批 CI 发行及签名来源回读。

## 已确认计划的执行进度

- 用户在完整 v1.50.14 发行与精确 Git 计划后回复“确认”。授权材料保存在安全证据目录的 `human-authorization.json`。
- 34 个业务与发行文件已形成提交 `8b243670e270ba4c9fe0688c968c0437119c5507` 并推送至 `origin/flower2api`。实际代码树与已确认的 `1f4f9f2ef18322929203ab1f2b8974c764d2500b` 完全一致。
- 正式运行 https://github.com/SilentFlower/vibecoding-bench/actions/runs/46877676805 已启动，headSha 与上述提交一致。签名预检和系统更新合同通过，正在构建双镜像。
- 继续位置：安全证据目录 `ci-watch.log`、`ci-run.json`、`verify-published-release.py`。发行与目录验签通过后，按已确认 22 文件执行 `finish-task-records.py`，再提交推送任务记录。

## 正式发行完成

- 版本 `v1.50.14`，发行 `system-ci-46877676805-1`。
- 源码 `8b243670e270ba4c9fe0688c968c0437119c5507`，受信目录 `0ca47e8ae06e39ede0a24db8ee03b72fe9ea679b`，序号 `[323, 1]`。
- GitHub Release、签名清单、目录、说明及附件摘要一致；最近 8 个来源的升级／回退证据均通过。
- 发行链接：https://github.com/SilentFlower/vibecoding-bench/releases/tag/system-ci-46877676805-1。验证摘要：/root/.local/state/flower2api-release-recovery-20261202/release-evidence/system-ci-46877676805-1/verified-summary.json。
