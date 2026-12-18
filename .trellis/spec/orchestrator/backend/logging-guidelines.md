---
applies_to: [services/orchestrator/**/*.py]
kind: spec
triggers: [orchestrator日志, 脱敏, logging]
---

# Orchestrator 日志与脱敏约定

## 基本约定

- 使用 Python 标准库 `logging.getLogger(__name__)` 记录进程生命周期、边界异常与非致命降级告警（如 `main.py`、`account_runtime.py`、`cluster_*.py`、`agy_environment.py` 等）；不引入第三方日志框架（`loguru` / `structlog`），禁止将调试 `print(...)` 留到提交。
- **业务状态真相源在 SQLite、SSE 与 sidecar `stats.jsonl`**，不靠文本日志重建状态。不要在 1Hz SSE 轮询、常规 HTTP 请求（uvicorn access log 已记录）或逐条 SQL 中打噪音日志。
- 异常日志优先用 `logger.exception(...)` 或 `exc_info=True`，避免手拼 `traceback.format_exc()` 导致重复堆叠；结构化排查字段按需带 `run_id`、`acc`、`sid`、`operation`、`error_type`。

## 禁止进日志的敏感字段（硬红线）

以下字段严禁出现在任何日志输出、异常摘要或公开错误正文中：

| 敏感字段 / 来源 | 处理要求 |
| --- | --- |
| `upstream_socks5_pass` / 代理账密 | 脱敏为 `***` 或仅记录 `scheme + host:port`；不得直接 `logger.info(f"{body}")` |
| OAuth `access_token` / `refresh_token` / Cookie / `Authorization` | 禁止读取并打印原值，只允许记录 HTTP 状态、OAuth 短错误码与脱敏摘要 |
| MITM 解密后的 Anthropic/AGY API 原文（`.flow`） | 仅留存私有抓包目录，不得输出到 stdout/stderr |
| 完整 `transcript` 与 `TaskIn.prompt` 正文 | 仅记 `topic_no` / `account_id` / `run_id` |
| `.env` / 宿主私钥与内部令牌值 | 启动诊断仅记键名与是否非空，绝不打印值 |
