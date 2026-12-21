# 实施与验收计划

## 状态

性能窗口的 14 文件已冻结，主窗口已生成 33 文件最终组合候选。第三项采用用户选定的 1 GiB 与连续完全空闲 120 秒。主窗口已完成最终组合公平 ABBA、完整检查与规范同步，正在整理统一发行计划。 [实施交接](research/implementation-results.md)

## 顺序

1. [x] 固定独立实施检出、基线和另一窗口在途差异。读取本任务与账号运行、启动许可权威规范，核对类型和调用方。
2. [x] 提取新旧历史摘要函数，比较有界批次候选在密集短消息、少量大消息和混合输入上的 CPU、分配与编码次数，冻结方案依据。
3. [x] 优化启动许可的重复 procfs 核验与锁内 I/O；保留独立连接与每次读取的授权边界，补齐并发和换代回归。
4. [x] 实现摘要批量编码及同次准备中可安全复用的摘要结果，核对完整规范化字节合同。
5. [x] 实现独立 worker 回收阈值、连续空闲计时及业务/观测活动区分，覆盖 5 秒巡检下的 120 秒边界。
   - [x] 修复真实 512 MiB sender 下空闲 worker 占住启动余量的回归。验证压力恢复、并发单次退场、活动保护、退出后原准入、取消与未知观测，串行复验公开链路。
   - [x] 网关和 Sender 在原业务期限内检查同一事件源。补齐私有期限参数和管理源探测的短期限回归，核对账本预算，完成回收后的延迟首业务验证。保留旧 1 秒 HTTP 503 和新路径 HTTP 200 的两侧日志。 [首业务复验](research/implementation-results.md#常态回收后的业务就绪复验)
6. [x] 核对另一窗口实际交付，验证策略修复与本任务启动路径、工具续轮及连续恢复的组合。
7. [x] 运行有意义的定向测试和隔离真实 CLI/worker 验证，记录首有效输出、CPU、分配峰值、PID、模型与工具实收次数。
8. [x] 运行任务 Check-All，完成规范评估，再进入精确 Git 交付计划。
9. [x] 收齐两个实施窗口的最终差异及结果，核对组合候选并由主窗口独立验收；代码问题交回对应窗口修复。
10. [x] 核对签名目录与远端分支，生成单版本完整发布预览；完成适用确认后发布，并回读 Action、Release、签名清单和受信目录来源。

## 主要文件

- `images/account/tui_direct.py`、`tui_sender_launch.py` 及对应测试：启动许可和配置读取；按实际必要性修改启动 HTTPS 消费者。
- `images/account/tui_messages.py`、`test_tui_resource_efficiency.py`：摘要编码等价与分配控制。
- `images/account/tui_session.py`：同次历史摘要复用，先核对另一窗口同文件修改。
- `images/account/tui_kernel_mux.py`、`test_tui_kernel_mux.py`：1 GiB /120 秒状态与回收竞争。
- `services/gateway/src/service/runtime_transport.rs` 的 `ready_tui_sender`、`tui_status` 及 `tui_source_deadline` 传递和核验原业务期限。`services/gateway/src/service/tui_sender.rs` 的 `TuiSender::status` 分别约束账本查询与源探测。
- 现有 `deploy/flower2api/` 验证入口：复用真实 CLI、Sender 和 Gateway 回环；必要实验脚本保存在任务私有证据目录。
- 权威规范：网关启动许可与编排 worker 生命周期合同。

## 定向验证

在实际实施检出根运行，使用独立缓存与合成数据：

```bash
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_direct.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_startup_https.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_resource_efficiency.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_kernel_mux.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_session.py'
```

参数边界用可控单调时钟验证，另使用真实 worker 跨越宽限期核对退出、名额归还和下一请求重建。状态查询每隔一段时间执行，确认其保护正在使用的连接且不刷新业务空闲年龄。新业务恰好在回收探测前、中、后到达分别验证。

Rust 定向验证覆盖私有请求头缺省、单值格式、重复、到期、预算上限和 1.25 秒延迟时管理与业务源期限的区别。真实链路暂停外部状态轮询，等待原 worker 实际退出后直接发首条 Messages 请求。核对同一请求的 `status`、`bind`、HTTP 200、完整正文、`end_turn` 和隔离模型实收一次。账本仍受最多 1 秒核验期限约束。

摘要验证覆盖空数组、文本字符串与块数组等价、嵌套扩展字段、中文/非 BMP/转义、有限数字、工具结果与大消息。任何优化都应得到原摘要；请求正文和原对象保持不变。

启动许可验证覆盖原 CLI/错误 PID、已结束预留、AT 轮换、代理更新、取消、旧协议和两个固定 CLI 版本。模型逐轮许可保持真实单次发送。

## 完整行为与交付验收

- 相同请求工作量对照优化前后入口至首有效输出，分别记录冷、热、密集短历史和大历史。最终组合 ABBA 由主窗口在本任务构建与并行测试结束后串行执行，保留各组 CPU/I/O 压力、实际实收次数和不完整样本。
- 原工具等待和后台子代理跨 120 秒继续原归属；完全空闲高 RSS worker 按新策略退出。
- 常态下 RSS 不超过 1 GiB 的 worker 持续保留；阈值相等、未知采样和间歇业务均有结果。真实启动内存压力另按 R4a 的安全恢复合同验收。
- 有限资源与默认无限配置分别核对，CLI 名额和已有压力回收合同维持原值。
- 用内核构建清单核对宿主与热内核文件归属，组合验证另一窗口的实际修复产物。

## 回退与证据

实施前保存基线与精确差异。三项改动分别具有测试证据和可审查差异，回退保留其他窗口的修复。最终记录实际命令、来源提交、输出位置和测量边界。
