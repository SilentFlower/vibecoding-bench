# 技术边界

检查 interactive.py 的 _answer、_model_usage、_resume_seed 和 gateway.rs 的 agy_compacted 分支。以工具前驱确认连续性，避免把并发请求按时间误拼。记录受控枚举与数字，排除业务正文和密钥。

保留旧版本缺少诊断字段的读取能力。仅以已核验的真实源用量计算缓存率。沿现有错误与事务边界收口，回滚只撤销本项增量。
