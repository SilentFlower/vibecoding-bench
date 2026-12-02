# Claude V2 性能优化实施计划

## 状态

用户在完整 Brief 和技术概览展示后明确批准实施。全部工作和验收在当前单一任务内跟踪。技术依据见 [design.md](design.md)，需求对应见 [prd.md](prd.md)。技术实验先于相关生产路径改造。

## 顺序与技术验证

1. [x] 固定权威源码、组件摘要和隔离验证制品，衔接已有启动长等待与 409 恢复任务，核对同文件变更。
2. [x] 建立代表性基线：冷启动、热工具续轮、长历史、父子代理并发及空闲回落；预算复用现有固定运行份额，完整账号已完成两轮固定负载对照。
3. [x] 验证固定 CLI 的启动 Agent 与本机 CONNECT 授权绑定，覆盖复用后的请求、取消、策略缓存和模型逐请求许可；补齐私有协议。
4. [x] 核对刷新目标与出口限制，验证账号统一换票和原 PID 文件重读；实际换票保持唯一归属，首错沿已有通知快速收口。
5. [x] 将启动读取接入 CC 原生 HTTPS，并完善启动连接的复用与失效清理，记录连接计数。
6. [x] 按 handle／step 归属实现终态临时数据释放，保留最终用量、签名修复、工具和重读消费者。
7. [x] 改造短回复编码交接、逐项历史摘要和历史分块原子写盘，核对原协议、摘要及发布语义，补齐旧宿主兼容。
8. [x] 扩展 mux 活动版本 worker 的空闲高 RSS 回收，验证租约、serial、后台授权、实际退出及重新启动；CLI 回收沿现有 checkpoint 与容量机制治理。
9. [x] 原生 Agent 连接复用已交付；测量空执行器开销后保留现有转发方式，额外线程池与预连接按独立收益决定。
10. [x] 完成相关回归、节点归属与换代合同验证及相同负载对照。实际节点更新后的迁移、线路与长期驻留观察记入发布阶段验证。收益和测量边界见 [验证证据](research/verification.md)。

## 预期修改位置

| 责任 | 核心文件／调用链 |
| --- | --- |
| 启动请求和传输许可 | `images/account/tui-mod/hooks/opening-usage.cjs`、`tui_direct.py`、`tui_session.py`、受管 Mod；按实验结果完善启动与能力协商入口 |
| worker 与 CLI 生命周期 | `images/account/tui_kernel_mux.py`、`tui_kernel_worker.py`、`tui_kernel_admission.py`、`tui_session.py` |
| 数据释放与编码 | `images/account/tui_session.py`、`tui_direct.py`、`tui_messages.py` |
| 历史写盘 | `images/account/tui_cold_history.py`、实际工作区历史发布接口、`services/orchestrator/runtime_files.py` |
| 代理与资源复用 | CC 启动 Agent、`tui_direct._relay`、`images/account/passthrough.py` 及实际网络生命周期入口 |
| 制品和回退 | 内核构建、账号宿主模块、受管策略摘要和相关发行核验 |

## 聚焦验证入口

在固定实施检出中按实际修改选择以下已有用例：

```bash
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_direct.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_session.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_kernel_mux.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_kernel_admission.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_cold_history.py'
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_passthrough.py'
```

新增用例覆盖原生启动连接授权与复用、刷新出口计数、worker 回收竞争、终态消费者与原子历史写入。现有 `deploy/flower2api/verify_tui_startup_policy.py` 支持 `--gateway`、`--sender` 和 `--version`，按隔离制品实际位置分别验证两个固定版本。相关历史、恢复、guard 及文件发布验证沿已有入口补齐。

## 交付与回退检查

- [x] 每项需求有对应结果与实际提交／交换／工具执行计数；本地正确性与资源改善分别记录。
- [x] 核对 HOST 模块的宿主制品归属、完整内核包及策略摘要兼容；制品发行沿项目流程。
- [x] 回收中的 worker 以真实退出归还名额，原会话与工具的持久归属可恢复。
- [x] 记录旧组件兼容、新能力启用、在途收尾、双节点更新和回退条件。
- [x] 技术实验、私有协议及预算依据已回填设计，Brief 同步实际实现。
