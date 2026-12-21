# 技术边界

以 request_session.rs:125 及 runtime_transport.rs:1115、5176 和 agy_runtime.rs:743 为边界，按 x-session-id、x-conversation-id、x-astrbot-conversation-id 顺序核对。隔离回环复现 new-api 透传形态，保持 Gemini 对 Claude 专用头的处理。线上渠道变更另行确认。

保留旧版本缺少诊断字段的读取能力。仅以已核验的真实源用量计算缓存率。沿现有错误与事务边界收口，回滚只撤销本项增量。
