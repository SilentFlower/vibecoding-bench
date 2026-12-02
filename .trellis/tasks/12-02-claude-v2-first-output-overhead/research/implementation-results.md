# Claude V2 首字路径与 worker 回收实施交付

## 源码与精确差异

- 当前实施源码 `/root/project/v2-first-output-overhead-recovered-20261202/source`，从干净基线 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`（v1.50.13）恢复。原 `.deploy` 被外部清理误删。原三项补丁按会话编辑记录重建，重建结果与此前的 SHA256 `e9f36e5b64ebba259af5ff2eecf3477beab5629d047b40c420b505cf4e408f71` 完全一致。早期测试的可读输出保存在带原会话行号的摘录中。下文 `evidence/` 位于当前实施源码的同级。
- 有限预算验证的账号快照由 `git diff --binary HEAD --` 取得，SHA256 `100ed65bdd32d26e40778ddaefacd190c65702a6dce7ea8e86b10b3967d57398`。该差异包含原三项和已确认的有限压力恢复。 [账号快照补丁](/root/project/v2-first-output-overhead-recovered-20261202/evidence/product-with-sender-recovery.patch)
- 最终产品补丁包含有限预算修复和首业务就绪修复。统一发版交接时重新核对 14 个跟踪文件。`git diff --binary HEAD --` 与补丁逐字一致，SHA256 为 `67c8d5f8d72dadffb2048c4117769a3a7c50700fdf79304d7868cdb2ba07c326`。相对账号快照另提供 Rust 增量，SHA256 `62209d050e52455810354a23d1606bb4d65a90765696a1915cfcd0d2623f03af`。 [最终产品补丁](/root/project/v2-first-output-overhead-recovered-20261202/evidence/product-with-business-readiness.patch) [Rust 增量](/root/project/v2-first-output-overhead-recovered-20261202/evidence/business-readiness-increment.patch)
- 实施工件热核清单 `ba1202d3116a3ccab472b156eb35fb13aafa444453f9dc547f44c91d0a3b5b45`。最终宿主 `tui_kernel_mux.py` SHA256 `339ae4d1b220937a5b8b1b7a314e3ff4e863444d2bf3f6b2ee52eece9742adb5`，共享 `tui_capacity.py` SHA256 `82d07bc9d14f88c0ce2b8c29d7ac852305c7b735da81d79f57e88d893af5a6a3`。`build_tui_kernel.py` 输出清单含 `tui_direct.py`、`tui_sender_launch.py`、`tui_messages.py`、`tui_session.py`。mux、worker、admission 和共享容量模块随账号宿主交付。

| 文件（短路径位于 `images/account/`） | 增加／删除 | 实际修改 |
| --- | ---: | --- |
| `tui_direct.py` | 64／42 | 启动 GET 每次请求只扫描本连接一次。独立 CONNECT 验证自己的 socket。procfs 和配置正文读取移至锁外。使用点核对原 Popen、预留、AT、期限、配置身份和代理许可代次。 |
| `tui_sender_launch.py` | 32／8 | 对原受控代理读取增加配置身份观测。持锁时仅核对文件元数据。发现原子换代后在锁外重新读取。 |
| `tui_messages.py` | 76／11 | 已知的小文本按最多 32 条、每条最多 512 字符分批编码。逐字节保留 canonical JSON。完整摘要与工具前缀共用 SHA256 的已编码前缀。 |
| `tui_session.py` | 22／15 | 同次 `prepare` 的回执查询、分支和认领复用前缀。分叉复用计算过的完整摘要。293 私有传输入口继续按原 CLI 进程核验。 |
| `tui_kernel_mux.py` | 102／30 | 活动 worker 在实际 RSS 超过 1 GiB 且连续完全空闲至少 120 秒后回收。保留 5 秒巡检。业务重置起点，只读租约保护在途连接并保留空闲年龄。有限内存实际缺少启动份额时，允许业务绑定前回收证明仍有效的完全空闲 worker，相同版本的连接等待原 worker 实际退出与清理。 |
| `test_tui_direct.py` | 168／2 | 请求扫描次数、锁边界、进程更替和退出、AT、期限、原子代理换代及慢请求交错。 |
| `test_tui_kernel_mux.py` | 269／27 | 常态阈值、只读轮询及重建，另覆盖有限压力量测、活动保护、换代、并发单次退场、超时和断开。 |
| `test_tui_resource_efficiency.py` | 47／3 | 混合 Unicode、转义、大文本、工具、图片与扩展的原始字节和边界摘要。 |
| `test_tui_sender_launch.py` | 14／0 | 原子替换前后文件身份、正确代理及错误账号或 hook 拒绝。 |
| `test_tui_session.py` | 7／1 | 正常热工具续轮的 `prepare` 只计算一次包含前缀的摘要。 |
| `services/orchestrator/tui_capacity.py` | 24／8 | 宿主预检与现有准入共享 `memory.max`／`memory.high` 有效限额和单次启动份额判定。 |
| `services/orchestrator/test_tui_capacity.py` | 27／1 | 核对两类限额、份额等值边界、未知占用和无限默认。 |
| `services/gateway/src/service/runtime_transport.rs` | 85／4 | 业务准入在原已鉴权的 sender 状态请求传递截止时间。单值毫秒、过期拒绝及 120 秒上限沿原请求预算。 |
| `services/gateway/src/service/tui_sender.rs` | 51／8 | 业务源探测等候到原请求截止，独立管理查询与账本核验保留最多 1 秒。源仍核验同一绑定回帧。 |

### 14 个冻结文件的 SHA256

性能窗口源码冻结于 `/root/project/v2-first-output-overhead-recovered-20261202/source`。最终组合位于 `/root/project/vibecoding-bench-release-recovery-20261202`。其中 11 项与冻结源码逐字相同，另 3 项保留策略窗口的共享改动。右列核对主监督当前 33 文件的合成清单。 [最终合成清单](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/composition-inputs.json)

| 文件 | 性能冻结 SHA256 | 最终组合 SHA256 |
| --- | --- | --- |
| `images/account/test_tui_direct.py` | `8684b750d30f726eb9df88ecf134f9704122d5f120e8b8077146eb5aee3b9d6a` | 同左 |
| `images/account/test_tui_kernel_mux.py` | `11b3e59e212b195518ebed8fea486368b110bbb88bb6d6b562cbbadb6c66e6ed` | 同左 |
| `images/account/test_tui_resource_efficiency.py` | `07bd5e08394cfc72638b79c1649ff4ed6ff9a13a8cb829ef38ba26229287d59f` | 同左 |
| `images/account/test_tui_sender_launch.py` | `c7be43663c96396634ba69c87e3ee20675f3f336586f40d0825d3e43a963da9b` | 同左 |
| `images/account/test_tui_session.py` | `9ffef09d3ec5f20183c45802a0a5f5100d16c41a08e67da74093799147ed7696` | 同左 |
| `images/account/tui_direct.py` | `260c4e31e8a3943a0a4dc9abddf3721dcb1648af62dc73ec1a890e87bdf72f3e` | 同左 |
| `images/account/tui_kernel_mux.py` | `339ae4d1b220937a5b8b1b7a314e3ff4e863444d2bf3f6b2ee52eece9742adb5` | 同左 |
| `images/account/tui_messages.py` | `1622c1293167f8f533d66f8540539916c92cb42c5001830e0dbccfd33b48c7ea` | 同左 |
| `images/account/tui_sender_launch.py` | `8edff97cb3c86187d2aadca8333f13dcb0bdff388e05b4fef0a6832c82f4d8fc` | 同左 |
| `images/account/tui_session.py` | `5bffef6de2936f28dad13d461b1cff09f5a8c7afa84c5cbf5a713f9231c79e3a` | `7b8c9ca786897c1269a8980f1efcc19b331da30bc377b1946a0cd52d4870e024` |
| `services/gateway/src/service/runtime_transport.rs` | `12a55345ad4570ed6c9b7f0104879107ef0da83128d9ed5eb15496d4974941bf` | `f029c3ad886d2f73cd9e2aae8522692226ee3d396ab9cf706e57467a98f39375` |
| `services/gateway/src/service/tui_sender.rs` | `a40cd27828b49473ee481b71b2772f6eae9f326d53af97d619914ca7064af9b9` | `9096b4690fa065478d842ddcd0e755dab0cbf87dfad8dbabc4b12899c2bd0d6e` |
| `services/orchestrator/test_tui_capacity.py` | `0bb76bee4e26e96c57549dc46887d03c92399a1843488ffe46cfcdd3e985454a` | 同左 |
| `services/orchestrator/tui_capacity.py` | `82d07bc9d14f88c0ce2b8c29d7ac852305c7b735da81d79f57e88d893af5a6a3` | 同左 |

## 定向验证

从各自检出根运行。使用合成数据和独立缓存。

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=images/account:services/orchestrator:deploy/flower2api \
  python3 -m unittest discover -s images/account -p 'test_tui_*.py'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=images/account:services/orchestrator:deploy/flower2api \
  python3 -m unittest discover -s services/orchestrator -p 'test_tui_capacity.py'
git diff --check HEAD
```

- 最终源码账号 258 项及编排容量 14 项通过。账号集包含 direct、startup HTTPS、resource efficiency、kernel mux 和 session。证据 `account-with-sender-recovery.log`、`capacity-with-sender-recovery.log`。此前首轮账号 253 项，旧快照组合账号 263 项通过。
- 启动 GET 与 CONNECT 每次分别授权。测试核对代理配置先原子替换、当前代次尚未被其他 GET 发布的场景。控制连接、TLS 的可选资料失败与取消回归通过。最终配套二进制的 2.1.293／2.1.321 启动矩阵各通过 8 项。证据 `startup-final-artifact-2.1.293.log`、`startup-final-artifact-2.1.321.log`。
- 真实 2.1.321 的外部图片工具实际运行一次。4 笔模型输出经过隔离 HTTPS，工具回执来自 `live_process`，5,307,074 字节大历史通过，缓存 TTL 为 `1h`。原始模型正文、图像和前缀检查通过。证据 `tool-continuation-exact-321.log`。
- 4 GiB 容器中向真实 Python worker 注入驻留内存，真实网关、Sender、原 CLI、状态查询、子进程和准入库沿原入口运行。原 PID 1117 的工具等待持续 122.896 秒，等待期间原名额保持占用，工具执行一次。两笔并行请求使探测序号 77 → 82，并使旧证明失效。随后 40 次只读状态查询保留新空闲起点。从首次有效空闲证明到开始回收为 120.120 秒。回收时 RSS 为 1,208,274,944 字节。120.478 秒时原 PID 以状态 0 退出并清除准入登记。同一内核的新 PID 1748 接下下一笔模型请求并返回 200。场景实收 5 笔合成模型请求。证据 `verify-worker-lifetime.py`、`worker-lifetime-final-2.1.321.log`。
- 另以真实 4 GiB cgroup、`physical_limit=6` 和 2.1.321 串行验证回收后的首条业务。原 PID 1118 经 39 次外部只读查询，空闲 120.045 秒时以 RSS 1,211,170,816 字节开始回收，120.228 秒时以状态 0 退出，登记和租约均清空。最后一次外部查询在实际退出前约 3.976 秒结束。首条公开 Messages 请求在原 PID 退出后约 16 毫秒发起，触发同一热核的 PID 1340 启动和实际 `bind`，在 2.171 秒内收到 HTTP 200、预期正文和 `end_turn`。请求号 `6f98cc18-9a40-4c9f-9047-ea3637966088`。隔离模型实收 1 次。外部查询在业务完成后恢复，返回 ready。证据 `verify-worker-first-business.py`、`worker-first-business-321.log`。
- 可控单调时钟验证阈值相等、119.999 秒、满 120 秒、RSS 未知、工具和有效后台授权跨 120 秒及旧内核回收。真实跨时验证覆盖工具等待。后台授权的 120 秒边界由宿主 mux 与 worker 的 `_retirable` 联合单测覆盖。
- 监督窗口独立核对了 1,200 组 canonical/full/prefix。31／32／33 和 63／64／65 批次边界、负下标、超长或完整前缀、Unicode、嵌套工具和数值扩展均逐项一致，输入保持原值。见 [监督验证记录](supervision.md)。

## 有限预算修复验证

真实 512 MiB 无 swap 配额通过编排并发 1、私有传输位 2、CLI 物理位 1 及共享节点锁进入原容量门。修复前，空闲驻留约 291 MiB 的 Python worker 让后续准入两次到期。修复后，业务绑定先校验实际启动余量和完整空闲证明，原 PID 退出后用原准入重新准备。同一版本在实际清理前只有一个退场操作。外部状态请求使用只读租约。

- 私有入口。原 PID 9 的 RSS 为 305,074,176 字节。其退出码为 0，原进程的登记与租约清零，PID 19 在同配额返回 `new`。压力下绑定用时 246.7 毫秒，随后的准备为 15.8 毫秒。证据 `limited-prepare-512m-repaired-shared.log`。
- 公开入口。2.1.321 的普通请求先完成。注入驻留后 cgroup 的 `memory.current` 约为 379 MiB，读取 ready 仍保持原 PID 1116。首笔公开业务触发退场，RSS 294,490,112 字节，连续已证明空闲约 0.541 秒。原 PID 退出清除登记后，同热核 PID 1209 完成原请求。单次模型实收，1.981 秒得到 HTTP 200、预期正文和 `end_turn`，请求号 `afd60fab-a3e8-4fb4-87a4-c6055a7056cb`。业务后状态查询返回 ready。无 OOM。证据 `limited-public-512m-321-run2.log`。
- 使用最终编译的 Gateway／Sender 再跑同一真实 512 MiB 场景。首条受压业务前 `memory.max=536870912`、`memory.current=408825856`、`memory.swap.max=0`，剩余约 122.1 MiB，低于 256 MiB 启动份额。原 PID 1116 回收后由 PID 1211 完成首条业务，HTTP 200，实收一次，完整正文及 `end_turn`。请求耗时 3.593 秒，号 `a556d1e3-6403-47eb-8402-c54e2852590a`。无 OOM。 [最终二进制的有限内存验证](/root/project/v2-first-output-overhead-recovered-20261202/evidence/limited-public-512m-with-deadline-321.log)
- 主监督用最终组合复验真实 512 MiB、无 swap、CLI 物理位 1、节点共享锁。首条受压业务前 `memory.current=382676992`，剩余约 147 MiB。原 PID 1117 退场后由 PID 1212 在 1.879 秒完成同一 HTTP 200 请求，模型实收 1 次，收到预期正文及 `end_turn`。请求号 `4edd17a2-dfe0-43f8-a593-54c36b370a35`。OOM 计数为零。 [最终组合有限内存日志](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/limited-512m-combined.log)

## 常态回收后的业务就绪复验

- 回收后的首条公开业务在 `ready_tui_sender` 中核验事件源。同一已鉴权 Sender 的内部状态请求携带原业务截止，并沿原流程验证能力、绑定和源就绪。只有业务源探测沿用原请求剩余期限。业务账本使用原截止与 Sender 本地 1 秒截止中的较早值。只读管理的账本和源探测共用本地 1 秒。确认源失败或到期沿原错误路径。Gateway 和 Sender 配套交付。 [业务就绪期限设计](../design.md#回收后的业务就绪期限)
- **旧 1 秒失败。** 4 GiB、固定 2.1.321。原 PID 1117 在空闲 120.288 秒后退出并归还登记。首条公开 Messages 请求触发 PID 1339，在 `bind` 前因内部 `status` 的源探测到期，于 1.037 秒返回 HTTP 503 `ReadinessSource`，模型实收 0 次。请求号 `9174ee00-cc92-4ed0-a9fe-5208a2b7e50c`。 [旧路径首业务失败日志](/root/project/v2-first-output-overhead-recovered-20261202/evidence/worker-first-business-final-321-run2.log)
- **独立延迟复验成功。** 4 GiB、固定 2.1.321。39 次只读轮询在旧 PID 1116 退出前停止。RSS 1,211,826,176 字节时，120.058 秒开始回收，121.804 秒实际退出并归还登记及租约。首条公开业务启动同一热核 PID 1337，日志中的 `replacement_import_delay` 实测为 1.250 秒。内部 `status` 到 `bind` 为 2.135 秒。首条原请求在 4.550 秒完成 HTTP 200、完整正文和 `end_turn`，模型实收 1 次。请求号 `b02aa4c0-a33c-4ad4-bfb3-c0ae90ada0d0`。业务完成后的单独状态查询返回 ready。 [新路径延迟首业务日志](/root/project/v2-first-output-overhead-recovered-20261202/evidence/worker-first-business-with-deadline-321.log)
- **最终组合首业务成功。** 4 GiB、固定 2.1.321。原 PID 1116 在空闲 120.327 秒后实际退出。业务在约 32 毫秒后发出，同一热核 PID 1339 依次收到内部 `status`、`bind`，两事件相隔 0.788 秒。该笔在 3.880 秒完成 HTTP 200、预期正文及 `end_turn`，模型实收 1 次，请求号 `718d061f-815d-43ef-8197-f5def5666598`。另外 1 次模型调用属于预置高驻留请求。主监督交接报告该场景使用 1.25 秒导入延迟，组合场景的注入起止待回核。独立延迟复验日志已有注入起止记录。 [最终组合首业务日志](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/first-business-delayed-combined.log) [运行与工件摘要](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/first-business-delayed-combined.run.json)
- Rust 定向测试覆盖请求头的单值、格式、到期及上限。另以 1.25 秒同源延迟核对管理短期限与业务原期限，原绑定与单源握手继续生效。Rust 1.96 Bookworm 的离线重建与实测二进制逐字一致。 [最终构建及定向测试](/root/project/v2-first-output-overhead-recovered-20261202/evidence/business-readiness-rust-exact-build-and-tests.log)
- Rust 默认库 774 项中，735 项在构建容器通过，16 项沿原标记跳过。余下 23 项在含 Python 的隔离账号镜像用同一默认测试二进制重跑均通过。保留启用隔离验证 feature 所遇专用 CA 缺失及默认构建环境缺 Python 的两次日志。新增 Rust 行经格式核验，两个共享文件同策略窗口的三方合并无冲突。 [默认库试跑](/root/project/v2-first-output-overhead-recovered-20261202/evidence/business-readiness-rust-default-tests.log) [23 项补跑](/root/project/v2-first-output-overhead-recovered-20261202/evidence/business-readiness-rust-default-env-recheck.log)

## 历史摘要 CPU 与临时分配

本任务的复制、编译和并行验证结束后，同进程交错执行基线与最终源码各 31 次，记录 CPU 中位数。分配峰值由 `tracemalloc` 采样，消息对象先行构造。散列一致，单元测试还截取传给 SHA256 的输入逐字节比较。 [历史 CPU 与分配原始样本](/root/project/v2-first-output-overhead-recovered-20261202/evidence/final-serial/history-serial-baseline-vs-optimized.json)

| 工作量 | CPU ms 基线 → 现版 | Python 临时峰值字节 基线 → 现版 | 编码次数 基线 → 现版 |
| --- | ---: | ---: | ---: |
| 1,200 条短块 | 4.010 → 2.067 | 2,008 → 30,081 | 1,200 → 38 |
| 10,000 条短块 | 34.589 → 18.066 | 2,008 → 30,081 | 10,000 → 313 |
| 10,000 条短字符串 | 35.836 → 18.718 | 2,008 → 38,017 | 10,000 → 313 |
| 10 条约 50 万字符的大消息 | 27.107 → 27.206 | 4,501,500 → 4,501,820 | 10 → 10 |
| 1,201 条含工具、图片、扩展和大块的混合历史 | 8.593 → 6.569 | 4,501,496 → 4,501,848 | 1,201 → 86 |

32×512 是根据短消息 CPU、少量大消息的峰值和转义输入选择的内部工作批次。大消息沿逐条编码。最终串行前缀探针中，1 万短块的完整与工具前缀分别计算需 19,998 次编码，共用一次遍历需 314 次。原进程热回执单测确认已算出的前缀传给工具归属比较。 [前缀原始样本](/root/project/v2-first-output-overhead-recovered-20261202/evidence/history-prefix-serial.json)

## 真实首有效输出对照

下面三个批次均使用固定 2.1.321、Team 配置和同一个回环 HTTPS 回包。每批按基线、现版、现版、基线串行启动，每组 3 轮。每类每版本 6 个样本。入站请求字节 SHA256 和消息数逐一对齐。以公开请求发起到首条非空文本或有效工具块计时。热续轮等原诊断终态可读后立即发起，以同一 PID、启动时刻及 `live_process` 核对。

### 组合测试退出后的补跑

补跑使用同一性能补丁和同一组最终 Gateway／Sender。19:33:18 开始，19:35:16 结束。起始 CPU PSI some 的 avg10 为 4.00%、avg60 为 13.29%，I/O PSI 的 avg60 some 为 0.08%、full 为 0.03%。按各组 PSI `total` 增量除以经过时间，四组 CPU some 为 0.46%、0.33%、0.35%、0.39%，I/O some 为 1.46%、0.66%、0.70%、0.66%。5 秒容器采样在运行阶段只看见本批四个测量容器。 [压力采样](/root/project/v2-first-output-overhead-recovered-20261202/evidence/handoff-serial/serial-perf-environment.jsonl) [容器采样](/root/project/v2-first-output-overhead-recovered-20261202/evidence/handoff-serial/task-containers.jsonl)

| 场景 | 基线首输出中位数 ms | 现版首输出中位数 ms |
| --- | ---: | ---: |
| 冷启动文本 | 1,350.82 | 1,348.34 |
| 冷启动工具调用 | 1,351.06 | 1,329.86 |
| 热工具续轮 | 172.10 | 175.90 |
| 密集短历史 | 1,638.74 | 1,628.21 |
| 大历史 | 1,691.72 | 1,695.19 |

60 笔均收齐尾帧，模型实收 60 次，合成工具执行 12 次。组间中位数变化为下降 21.21 毫秒至上升 3.81 毫秒，五类样本范围均重叠。1 万条短块的摘要 CPU 再次降接近一半，36.289 → 19.100 毫秒。 [补跑公开 A/B 汇总](/root/project/v2-first-output-overhead-recovered-20261202/evidence/handoff-serial/public-321-serial-summary.json) [补跑历史摘要原始样本](/root/project/v2-first-output-overhead-recovered-20261202/evidence/handoff-serial/history-serial-baseline-vs-optimized.json)

### 组合测试重叠期间的配套批次

两版账号源码共用包含业务就绪期限修复的同一组本地编译件，公开 60 笔均观察到 `message_stop`，模型实收 60 次，合成工具执行 12 次。最终源码差异及二进制摘要由采样脚本固定。本轮于 19:27:39 开始，I/O PSI avg60 some=3.67%、full=3.30%。四组 I/O some 为 0.80%、1.17%、2.98%、1.20%，full 为 0.77%、1.10%、2.29%、0.65%。四组 CPU PSI some 为 0.33%、0.49%、0.96%、21.43%。 [最终运行环境](/root/project/v2-first-output-overhead-recovered-20261202/evidence/final-serial/serial-perf-environment.jsonl)

| 场景 | 请求大小 | 基线首输出中位数 ms | 现版首输出中位数 ms |
| --- | ---: | ---: | ---: |
| 冷启动文本 | 519 B | 1,767.02 | 1,692.63 |
| 冷启动工具调用 | 849 B | 1,899.68 | 1,783.98 |
| 热工具续轮 | 1,149 B | 226.72 | 199.83 |
| 密集短历史 | 约 258 KB，1,201 条 | 2,474.21 | 1,955.21 |
| 大历史 | 约 1.825 MB，9 条 | 2,621.24 | 2,049.27 |

本轮原始汇总的五个中位数均下降，各组样本范围重叠。末组基线遭遇较高 CPU PSI，密集短历史和大历史组内中位数分别为 3,064.09 和 3,043.16 毫秒。首组基线分别为 1,884.87 和 1,891.15 毫秒。Docker 事件显示，主窗口的组合 Rust 测试容器在同一主机时间 19:28:04 启动，和本轮计时重叠。该轮留作原始记录，端到端结论以补跑压力和样本范围一并判读。 [该轮串行 A/B 原始汇总](/root/project/v2-first-output-overhead-recovered-20261202/evidence/final-serial/public-321-serial-summary.json) [Docker 启动事件](/root/project/v2-first-output-overhead-recovered-20261202/evidence/handoff-serial/previous-combined-test-start.log)

### 已发布 v1.50.13 的 Gateway／Sender

该轮核对有限预算修复后的账号快照。默认 cgroup `memory.max=max`。两版各 30 笔模型实收及 6 次合成工具执行，60 笔均观察到 `message_stop`。

监督窗口在 18:26 观察的本机 I/O PSI avg60 为 some 67.78%、full 61.77%。该轮于 19:02:15 开始，avg60 为 some 1.34%、full 1.29%。按每组 PSI `total` 增量除以经过时间，四次公开运行的 I/O some 为 1.22%、1.00%、0.90%、1.11%，full 为 1.11%、0.75%、0.73%、0.86%。同期 CPU PSI some 为 1.27%、3.91%、2.00%、1.99%。每 2 秒和各组边界均保留采样。 [该轮串行环境记录](/root/project/v2-first-output-overhead-recovered-20261202/evidence/serial-perf-environment.jsonl)

| 场景 | 请求大小 | 基线首输出中位数 ms | 现版首输出中位数 ms |
| --- | ---: | ---: | ---: |
| 冷启动文本 | 519 B | 1,445.96 | 1,447.73 |
| 冷启动工具调用 | 849 B | 1,427.29 | 1,455.53 |
| 热工具续轮 | 1,149 B | 169.61 | 185.71 |
| 密集短历史 | 约 258 KB，1,201 条 | 1,746.73 | 2,129.92 |
| 大历史 | 约 1.825 MB，9 条 | 1,872.76 | 1,946.12 |

该轮端到端各组中位数上升 1.77–383.19 毫秒，各组样本范围重叠。密集短历史从公开发起至隔离模型收到请求的中位数为 1,651.67 → 2,041.61 毫秒。模型实收到首有效输出的中位数为 91.9 → 87.8 毫秒。差异集中在模型实收前的区间，具体阶段仍待定位。 [该轮串行 A/B 汇总](/root/project/v2-first-output-overhead-recovered-20261202/evidence/public-321-serial-summary.json)

清理前的低 I/O 串行对照使用原三项补丁及当时的本地构建二进制。60 笔流完整，各场景中位数上升 1.3–101.8 毫秒。恢复后的首次基线试跑缺少 TLS 夹具模块 `tls_clienthello`，在发请求前退出。补齐同一基线的文件后完整重跑，失败批次保留于 `evidence/serial-setup-01/`。 [清理前的串行对照摘录](/root/project/v2-first-output-overhead-recovered-20261202/evidence/pre-recovery-serial-perf.excerpts.log)

## 清理前的策略修复组合

- 原组合取同一基线的两份差异。策略差异 SHA256 `b1b13547a19f6a06f4f2269c14eb410fa0adee6e3f017046df600c12a2cfd416`。首轮性能差异 SHA256 `e9f36e5b64ebba259af5ff2eecf3477beab5629d047b40c420b505cf4e408f71`。共享 `tui_session.py` 经三方应用，保留 `receipt_prefix` 和 `recovery_available` 终态等待。三项真实组合验收均实际加载热核 `34551fefa4e0433032c6d691d48575c4cc0755591370941cca043d212d8fa7af`。现阶段组合的复验由主窗口绑定两侧最终差异开展。 [清理前的组合验收会话摘录](/root/project/v2-first-output-overhead-recovered-20261202/evidence/pre-recovery-composed.excerpts.log)
- 在本地 Bookworm Rust 1.96 镜像离线运行 `cargo build --offline --locked --bin claude-code-gateway --bin account-sender` 成功。构建所需前端目录固定 75 项 SHA256。Gateway SHA256 `4d1cb3bd1750514a8624b567f1c3ed025978b8b182af076528456c8815dc1faa`。Sender SHA256 `6b1f120ec749d33699c4bcfd1956a10093acf9a3640dc19c5772bb46ba15d5a9`。证据 `composed-rust-build.log`、`composed-rust-binaries.json`、`composed-web-dist-hashes.json`。
- 组合的两固定 CLI 各通过 8 个组织策略场景，成功请求分别实收一笔，403、401 和明确组织禁用均返回 503 且模型实收为零。2.1.321 经 6 秒策略延迟继续完成原启动。证据 `composed-policy-293.log`、`composed-policy-delay-321.log`。
- 组合的连续两次断流回归通过。真实子代理最终完成，7 笔隔离模型实收，两个工具 ID 各执行一次。活跃响应重读增加零次尝试，并行恢复竞争返回 409 且增加零次尝试。JSON 回退失败的用量也取得原观测。证据 `composed-double-cut.log`。
- 运行均使用隔离账号镜像 `sha256:f6e0cd46caf1aa5dbd9856ac5ae67e64e825f37f82c77e6d614d888719cedaf7`，容器仅有 `lo`。重建后的独立复验使用同版 CLI，并从 v1.50.13 已发布的精确镜像提取 Gateway、Sender、guard 和连接组件。该次输入摘要见 `recovered-runtime-SHA256SUMS`。可复跑入口 `run-isolated.py`、`benchmark-public.py`、`benchmark-history.py`。

## 交接注意点

- 首轮高驻留实验记录过原 PID 退出后，外部状态读取赶上替代进程导入并返回 `readiness_source`。该状态端点的账本查询与源探测共用 1 秒期限，源错误和该阶段超时都可映射到此值。业务 `bind` 在原准备期限内完成。专门的首业务复验在原进程退出后直接提交 Messages，确认请求先于新 PID 启动且同一请求完成。请求处理内部的源状态探测也在原始时间线上。
- 首输出探索阶段，基线大历史的一笔收齐文本与 `end_turn`。该笔缺少 `message_stop`，原日志 `public-abba-321-1-baseline.log`。现版曾观测到一次工具续轮另起 PID，原日志 `public-final-321-2-optimized.log`。该笔的步骤为 0，属于冷回放观测。串行对照在原回执终态可见后测量热续轮，并以同一 PID 确认归属。早期并行拒绝请求曾超时，触发条件仍待确认。两版独立现版串行矩阵及组合矩阵均通过。
- 早期受压、缺尾帧和状态过渡可在恢复的会话摘录核对。最新验证保留逐次原始日志。最终检出的 14 个跟踪文件和补丁已相互核对。三个共享文件的临时三方合并保留历史前缀、连续恢复和私有用量逻辑。 [失败与尾帧会话摘录](/root/project/v2-first-output-overhead-recovered-20261202/evidence/pre-recovery-public-failures.excerpts.log) [证据 SHA256 清单](/root/project/v2-first-output-overhead-recovered-20261202/evidence/final-evidence-SHA256SUMS)
- 有限 sender 预算调查记有正式预算、压力路径、修复前失败和修复后两条入口。 [有限内存边界调查](limited-sender-pressure.md)

## 统一发版交接与未决问题

- 性能与策略两个窗口交回各自源码及证据。策略窗口为 `01a23465-3780-7b72-a015-e96ed7da2975`。主窗口统一完成组合、独立检查、规范同步、Git 与正式发布。 [策略任务实施结果](../../12-02-claude-v2-policy-readiness/research/implementation-results.md)
- 最终候选合并性能侧 14 文件及策略侧 22 文件，3 个共享文件保留两侧语义，实际共 33 文件。当前合成清单 SHA256 `5d4db207bd04480db1a5c069d2cf71e8a9937a3ca6a7d6e5473a301f1bd588b0`。构建与完整 Rust 测试的 33 文件快照清单 SHA256 `6f0028111577882cae47e077f79f8f0910b88c5bbfccaeff18abba7b855dae1e`。当前候选相对测试快照的字节差异只在 `tui_sender.rs` 的一处测试断言换行，该文件快照 SHA256 `38ecf48aca06b0a9115528c47e720ce02025f1cade6f3c6e5307c0026b0ded29`。 [当前合成清单](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/composition-inputs.json) [构建与测试快照清单](/root/.local/state/flower2api-release-recovery-20261202/combined-source-manifest.json)
- 主监督独立通过账号 268 项、容量 14 项及交付定向 47 项。交付原批次通过 37 项，节点切换模块因缺 Python `docker` 依赖在该批次加载失败。该模块单独复验 10 项通过。 [账号](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/account-combined.log) [容量](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/capacity-combined.log) [原交付批次](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/delivery-combined.log) [节点切换复验](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/node-transition-combined.log)
- 两版 CLI 策略延迟、真实 512 MiB 压力请求、双断流重启、独立错误通知及回收后首条业务通过主监督复验。策略窗口在 33 文件测试快照上用默认 feature 执行 `cargo test --offline --locked`，通过 866 项，失败 0 项，按原标记跳过 22 项。 [2.1.293 策略](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/startup-delay-293.log) [2.1.321 策略](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/startup-delay-321.log) [双断流重启](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/double-cut-restart-combined.log) [独立通知](/root/.local/state/flower2api-release-recovery-20261202/policy-control-loss/observe-live/supervisor-combined-control-loss.log) [Rust 完整复验](/root/.local/state/flower2api-release-recovery-20261202/combined-rust-tests-result.json)
- 最终组合 ABBA 由主监督统一执行并收录。其串行记录使用基线、组合、组合、基线顺序，60 笔同输入请求均收齐尾帧。全程采样的 avg60 CPU PSI some 最高 0.31%，I/O PSI some 和 full 最高均为 0.25%。五类首有效输出的样本范围均重叠，独立补跑的历史摘要 CPU 收益另有记录。早期缺尾帧与工具续轮另起 PID 的触发条件仍待定位，补跑保留了完整流和真实热续轮。 [主监督最终 ABBA 摘要](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/benchmark-final-summary.json) [ABBA 环境采样](/root/.local/state/flower2api-release-recovery-20261202/release-evidence/benchmark-final-environment.jsonl)
