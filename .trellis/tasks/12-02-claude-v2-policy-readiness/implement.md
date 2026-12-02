# 实施计划

## 1. 固定基线与复现

- [x] 核对远端 a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf 和其他窗口最新状态。
- [x] 创建独立检出与修复分支；记录当前任务材料。
- [x] 复用既有断网账号镜像、固定 CLI 2.1.293 与原 Gateway/Sender；基线复现启动策略晚到与运行期错误回报丢失。
- [x] 用官方固定程序核对异步等待/取消 API、HTTP 策略检查发生在发送前的实际调用边界及现有文件写入能力。
- [x] 核对线上原轮与替代轮连续失败、后续 84 次本地 409，以及 Magpie 原生存档复用代码。
- [x] 对照当前恢复账本、原生存档与响应重读的真实定义，离线复现原轮及第一次替代均断流后的 recovery_used。

## 2. 实现

- [x] 在两个受管 Mod 的控制消息边界增加策略暂不可用的可取消等待，成功路径直接交付。
- [x] 扩展独立失败通知，覆盖关键钩子及直发回调，关联当前预留和回合；监护在启动后继续处理。
- [x] 修正失败日志取 actor 初始预留造成的关联偏差。
- [x] 增加官方 GET 的脱敏阶段诊断，验证取消、空闲复用和代理配置换代。
- [x] 同步必要的受管 Mod 与内核打包消费者，保持同一发行采用。
- [x] 将原回执提交事实与各次恢复尝试状态分开；实现可复用检查点、串行恢复、原响应重读及真实失败后的再次接续。
- [x] 保留工具交付和未知提交保护，覆盖旧恢复账本升级、进程重启、节点与代次归属；逐次登记真实尝试及用量。

## 3. 聚焦验证

所有命令在独立检出执行。正式实施时先应用 `trellis-before-dev`，读取任务与相关规范。

```bash
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest test_tui_startup test_tui_session test_tui_direct test_tui_startup_https test_tui_resource_efficiency test_tui_kernel_mux
python3 deploy/flower2api/verify_database_definitions.py
```

- [x] 新增真实固定 CLI 策略延迟、明确禁止、运行期重验及回报再次失败的离线验证。
- [x] 验证取消、过期、旧通知与下一轮交错，逐场景核对模型实收次数。
- [x] 验证工具续轮、恢复、图像、长历史、缓存、签名修复与凭据刷新隔离。
- [x] 验证原流断、替代再断、后续成功；并发重试接回同一尝试；旧 Bash 一次、截断工具零次，逐次核对模型用量。
- [x] 验证检查点有效期、旧账本、重启及迟到事件；提交未知和已交付可执行工具沿原保护处理。
- [x] 按真实生成入口验证内核和 Mod 配套发布，本机/远端身份与私有路径保持正确。
- [x] 同负载基线与修复版对照冷启动、热续轮首有效输出、CPU/RSS，记录样本与计时口径。

## 4. 交付

- [x] 更新实现记录和验证结果，进入 `trellis-check-all`。
- [x] 完成规范评估，展示精确提交范围。
- [x] 按用户确认的 Git 计划提交；发布与生产安装分别遵循对应 SOP。

## 停止与回退条件

- 出现重复模型投递、错误跨轮归属、官方组织禁用被绕过、凭据暴露或正常输入被新校验误拒时，先修复该问题并重新验证。
- 需要改变已确认的公开行为或权限边界时，先同步任务影响与决定。
- 回退对象为本任务精确变更及其配套产物，基线保持 v1.50.13；并行窗口修改保留原归属。

## 实施与验证记录（2026-12-02）

### 已实现

- 两个受管 Mod 在单个发送前策略拒绝处等待官方重验；等待结束再次核对取消、当前预留和原期限。正常投递保持一次 HTTP 调用。
- 每轮发布私有控制归属，启动和运行期持续观察独立错误文件；实际 CLI 的 begin、failed、complete 同时丢失后，1.815 秒返回 503，模型实收为 0。
- 恢复账本增加 `receipt_recovery_attempts`，将准备、实际提交、明确失败、完成和未知状态分别持久化；同一修订的活动尝试唯一。原消费记录继续保留。
- JSON 投影前中断通过私有数值摘要登记已观察到的部分用量，公开错误沿原信封。缺失计数在诊断保持未知。
- 原始 GET 只增加阶段诊断。TLS、代理、官方组织判定与账号 RT 刷新归属沿现有合同执行。

### 验证证据

所有业务验证使用合成凭据、固定 CLI 2.1.293 和断网回环容器。实际线上首输出与资源趋势属于发布后验收。

| 验证 | 实际结果 |
| --- | --- |
| `PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui*.py'` | 255 项通过；图像、长历史、缓存、签名、凭据/出站、取消、恢复、并发与通知归属均在套件内 |
| 编排与分发：`test_tui_node_transition test_tui_workspace_launch test_tui_tool_receipts test_tui_direct_admin test_tui_handoff test_tui_kernel_release test_tui_kernel_delivery` | 47 个场景覆盖；项目虚拟环境通过 46 项；uid 1001 检查改用可执行的系统 Python 单独通过 |
| `cargo test --offline --locked`，Rust 1.96、账号工具镜像、tmpfs `/tmp` | 主测试与集成共 864 项通过，22 项沿原套件跳过；子进程输出按父套件去重 |
| `python3 deploy/flower2api/verify_database_definitions.py` | bench 6、gateway 20 个定义通过 |
| `verify_tui_startup_policy.py --policy-delay 6` | Team/Enterprise 策略延迟后 200，各实收一次；Pro/Max 200；401、403、明确禁用均 503 且模型零次；随后新会话恢复 200 |
| 真实 CLI 连续两次断流 | 7 次模型实收对应 7 条用量；两条失败均 partial；子代理完成；原 Bash 一次，截断工具零次；原响应重读与竞争请求新增尝试为 0 |
| 同一连续断流用例加 `--restart-sender-on-recovery` | 通过；发送器重启后继续完成相同工具与用量断言 |
| 格式及差异 | `git diff --check` 通过；全仓 fmt 在基线和候选均退出 1；逐文件比较 rustfmt 编辑块，本次新增格式差异为 0 |

Python 部分原始输出位于 `/tmp/v2-policy-python-final.log`、`/tmp/v2-policy-delivery-tests.log`、`/tmp/v2-policy-delivery-uid.log`。断网 CLI、Rust、打包及性能证据在 `.deploy/v2-policy-readiness-20261202/observe-live/`。

Rust 首轮使用精简工具镜像时，环境缺 Python/openssl 等工具；后续在完整账号工具环境通过全量。编排 uid 测试的虚拟环境解释器位于 root 私有目录，系统解释器复验通过。前端使用已有构建产物作为后端嵌入夹具。

### 速度与资源对照

固定 v1.50.13 提交 `a2fcb0ada`，两版分别构建配套 Gateway/Sender，并按“旧、新、新、旧”串行运行。每轮 16 次模型请求，8 次冷启动（并发 2）、1 次热会话首轮、7 次原进程工具续轮；输入历史约 64 KiB。下表分别汇总两轮，冷启动各 16 个样本、热续轮各 14 个样本。

| 指标 | v1.50.13 | 修复版 |
| --- | ---: | ---: |
| 入口至首有效输出：冷启动中位数 | 2950 ms | 3060 ms |
| 入口至首有效输出：热续轮中位数 | 211.5 ms | 224 ms |
| 热续轮 p95（本组等于最大值） | 252 ms | 465 ms |
| 每轮所有子进程 CPU 时间均值 | 37.397 s | 37.956 s |
| 观察到的 Python worker 峰值 RSS | 43.8 MiB | 43.3 MiB |
| 子进程峰值 RSS | 345.5 MiB | 344.5 MiB |

冷启动和热续轮中位数分别增加约 3.7% 和 5.9%，CPU 均值增加约 1.5%。热续轮有一个 465 ms 尾样本。确定性控制测试确认正常路径定时等待次数为 0。样本来自同一开发主机的合成提供方；它们用于比较本地路径开销。生产上游负载、代理链路以及大规模并发的首输出与 RSS 需在发布后观察。

### 兼容与发布边界

- 新账本中明确失败的恢复可以继续串行申请。只有旧消费标记的记录继续按提交未知保护；升级保留其原提交事实。旧库未消费的工具组仍走既有恢复入口。
- 发布时核对 Gateway/Sender、配套内核及两个受管 Mod 的实际摘要。多节点身份、代次与私有目录通过本地合同检查。
- 发布后由原发布流程核对德国节点策略阶段、回调终态、真实首输出、CPU/RSS 和恢复尝试数；预期策略等待及时收口、工具计数和原归属一致。
