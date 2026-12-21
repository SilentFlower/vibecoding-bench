# 已核对基线与最小责任范围

## 来源

- 正式提交 `7554d9d8273ed329e45502c722419474de00c5d8`，发行 v1.50.8 / `system-ci-46567942971-1`。
- 原始私有观测 `/tmp/flower2api-v1.50.8-online-check`；新增只读观察 `/tmp/flower2api-fast-update-private/latency-readonly.json`，读取脚本同目录。原始内容保持私有。
- 主窗口监督矩阵 `/tmp/flower2api-fast-update-supervision-matrix.md`。

## 实际时序

| 边界 | 时间/耗时 |
| --- | --- |
| 准备操作 | 23秒 |
| 安装操作 | 44秒 |
| 中央关闭→开放 | 03:46:39Z→03:47:10Z，31秒 |
| draining→switching | 20秒 |
| 双库快照 | 阶段约3秒，468,914,176字节 |
| 切换→verifying | 约2秒 |
| verifying→committing | 约6秒 |
| 新网关监听 | 03:47:03.883Z |
| 编排进入/完成startup | 03:47:06.831Z / 03:47:09.645Z |
| 节点账号首成功请求进入 | 03:47:52.748Z |
| 所属节点control启动 | 03:48:08.435Z |
| 该账号network / CLI / sender启动 | 03:48:26.177Z / 03:48:29.633Z / 03:48:29.903Z |
| 所属节点同步ready | 03:48:31.362Z |
| 首次attempt开始 | 03:48:31.852Z，较请求进入晚39.104秒 |
| attempt内原生worker准备 | checkout/start 2620ms，prepared 2676ms |

另一SSH节点至03:50:00.497Z才ready。中央开门与节点/账号恢复分别计时。

## 已定位机制

1. `images/v3/Dockerfile:124` 的 control 快切标签为0；已核对线上原版与目标镜像均为0。`system_update_host.py:570` 先检查该标签，故不调用取消。`rolling_accounts` 为true，仍只切中央并把节点留待后台。
2. `system_update.rs:405` 两原有cutover能力为true。原保护逻辑在 `InferenceCutover::should_cancel`，已接回工具结果及交付工具组后保护持续生成。原sender cancel保持已提交流，取消预留与取消推理是不同合同。
3. `tui_reconnect.rs:800` 已有维护取消和持久回执终态。原真实Unix流断开触发 `tui_source` / `tui_session` 监护退出和容量回收。主窗口对原中断工具恢复及准备期断开两个测试方法独立复验通过（0.772秒）。
4. `NodeSynchronization.install:566` 在节点后台安装中才预取；`_restore_accounts:792` 随后恢复原账号并投影真实绑定。`ClusterService._prepare_remote:935` 沿环境锁及实际节点版本准入。39秒跨越这些节点换版/恢复工作，具体子步骤在实施前测量。
5. `NodeDeployment.prefetch_images:260` 已有固定来源和平台的不可变镜像准备，可在原更新prepare内复用。完整 `prepare_node` 会进入排空和换版，预取阶段需保留旧角色运行。
6. `AccountRuntime` 请求快照清理已在独立后台线程；编排startup约2.8秒应细计恢复/对账及导入，保持必要恢复后才开放。

日志另有03:48:35.610第二worker的CRIU预热失败，晚于首个attempt开始。它不属于39秒前置等待。只在本轮零模型准备实际依赖该路径时按依赖核对最小修复。

## 首次旧源影响

刷新宿主后可用旧scoped接口取消未保护推理。旧版已进入保护的工具结果续轮或工具组交付仍按原轮收尾。新网关协商后取消这些生成，并保留既有回执和消费事实。此首次影响由主窗口最终Brief明确展示。

## 实施前继续细分

- 只对照原入口测量节点镜像准备、control启动、保留恢复与再次prepare的耗时和重复关系。
- 核对可信候选维护入口的节点预取模式，确保首次旧中央也可准备材料，原角色和节点状态保持实际来源。
- 分别测量中央双库快照、Compose、导入、lifespan恢复/对账和健康探测。只据真实时点决定局部去重/并行。
