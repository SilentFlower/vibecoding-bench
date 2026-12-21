# 实施与验证

1. 在 `deploy/flower2api/test_agy_artifact.py` 补齐当前缺失的普通文本取消夹具。模拟父会话已确认、终端已写、原厂无新步骤、网关标记首输出超时取消，以及退出后原会话的新输入。将已有工具续轮超时和手动取消用例作为对照。
2. 接通首输出超时的受信取消来源及原生关闭确认。按实际取消载荷、发送器和候选版本更新受影响契约。保留最后确认的可恢复上下文，并在原作业确认退出后保存防重和恢复依据。
3. 在已有会话选择和历史导入流程中消费可核验的恢复资料。校验追加输入与原尝试的身份及先后关系，覆盖进程退出、重启和相同文字的增量使用。沿保持原工作区隔离的冷导入路径完成新轮。核对旧版 `active` 记录在相同范围内的恢复和拒绝。
4. 运行候选监督器装载与恢复测试，并在 `services/gateway` 运行 `cargo test --locked --lib service::gemini` 和 `cargo test --locked --lib service::diagnostics::agy`。使用已有 `PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -m unittest discover -s deploy/flower2api -p test_agy_artifact.py` 复验正常、取消、并发、旧档案及工具接续。[监督器测试](../../../deploy/flower2api/test_agy_artifact.py#L1280)
5. 以 `deploy/flower2api/verify_agy_native_loopback.py --text-timeout-recovery` 核对 `503 → 原会话继续 → 模型结果 → 普通追问`。断网容器挂载同一源码构建的网关、账号发送器与重建的登记包，调用镜像内固定原版 AGY。按上游实收的主对话计数验证防重，合成监督器另核对恢复后的工具回填。[回环入口](../../../deploy/flower2api/verify_agy_native_loopback.py#L2508)
6. 修复混合版本回执。原生候选沿现有会话冲突码返回可选提示位。定向测试旧回执和带提示回执均投影 409，并通过真实普通日志回环核对同会话提示及新轮。
7. 在清理前采样终端和进程摘要。候选复用原尝试诊断，网关沿既有认证信封保存，请求链路按字段存在展示。通过真实 PTY、网关补写单测、前端构建及请求详情浏览器夹具核对零值、缺省与阶段标签。
8. 对照目标环境实际网关、账号发送器和候选能力。只在现有配套能够传递真实首输出超时来源时，按账号热核登记和改选入口处理。

## 回退点

用上一批已登记的控制与账号制品做混合版本和回退对照，确认旧轮仍在原身份下、持久化资料可按已有格式安全读取。按既有升级 SOP 管理实际版本安装。
