# 技术边界

从 services/orchestrator/agy_environment.py:385 的 clear_work_copies、节点原地换批、tui_supervisor.py:712 的代次作用域和 gemini.rs 的发送前重试核对。先分清仅控制端更新与环境重建。只有换代授权、账号环境与会话归属可核对且原工作已收口时，才考虑移交可用检查点。原生 HOME 和凭据继续按原生命周期清理。

保留旧版本缺少诊断字段的读取能力。仅以已核验的真实源用量计算缓存率。沿现有错误与事务边界收口，回滚只撤销本项增量。
