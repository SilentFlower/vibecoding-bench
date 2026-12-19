# 网关后端规范

## 适用范围

services/gateway/ 的 Rust/Axum、账号池、设置及存储。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [cc2api Backend Service Architecture（总览）](./service-architecture.md) | 网关分层架构、热路径规则、设置热刷新与服务子规范导航 |
| [原生后端选择契约](./service-native-backend.md) | 按账号选择 280/293/V2 原生后端主契约 |
| [原生后端验证与 Thinking/工具进度](./service-native-backend-tests.md) | 原生后端示例测试、发送前拒绝采集、disabled thinking 与工具进度 |
| [Claude V2 认证、组织策略与辅助归属](./service-claude-v2-auth.md) | V2 会话 OAuth 文件、官方组织策略读取及会话标题/提示建议归属 |
| [原生持续预热与 AGY 跨模型 CRIU](./service-prewarm-and-criu.md) | 原生持续预热诊断与 AGY 跨模型进程复用/CRIU 启动 |
| [压缩编解码、SSE 与通用 HTTP](./service-codecs-and-http.md) | 压缩请求编解码、SSE 有界观察、通用 HTTP 边界与状态模拟 |
| [V1 上游 Session 池与峰值预热](./service-session-pool-v1.md) | 账号级上游 session 池、普通 CC Session header 对齐与峰值预热 |
| [Claude V2 原生上游 Session 池](./service-session-pool-v2.md) | Claude V2 原生上游 Session 池与绑定契约 |
| [账号槽位、RPM 准入与 Scoped 用量](./service-admission-and-limits.md) | Gateway 账号槽位、RPM Admission 顺序与 OAuth Usage Scoped 窗口 |
| [5h/7d 用量控制线与 Fable Fallback](./service-usage-and-fallback.md) | 每账号 5h/7d 用量控制线与 Fable 周用量上限 fallback |
| [OAuth 凭据解析与 v3 重授权导入](./service-oauth-credentials.md) | 受信任管理端凭据解析、永久错误停用切号与 v3 重授权导入 |
| [v3 API 稳定会话与智能准入](./service-v3-scheduling.md) | v3 API 稳定会话绑定、智能准入与平滑发送核心契约 |
| [v3 调度验证、CLI 身份导入与热更新](./service-v3-scheduling-tests.md) | v3 调度校验测试、CLI 本地身份导入与账号普通配置热更新 |
| [Claude 会话策略封禁与明确 429](./service-policy-and-429.md) | Claude 会话策略封禁机制与 Gateway 明确 429 共用决策 |
| [CC V2 WebSearch 与可靠性加固](./service-cc-v2-websearch-and-hardening.md) | Claude V2 交互式 WebSearch、拒答落盘、502 热接管与 away_summary |
| [多平台账号与 AGY 原生凭据管理](./service-agy-credentials.md) | 多平台账号、AGY 凭据管理与反重力并发上限在线调整 |
| [反重力 Messages、WebSearch 与自动压缩](./service-agy-messages-and-websearch.md) | 反重力 Messages/WebSearch 与账号自动压缩阈值 |
| [AGY 系统提示词位置与图文续问](./service-agy-prompt-position.md) | AGY 账号级系统提示词位置与 V2 Messages 图文续问 |
| [AGY V2 受管刷新与执行器错误识别](./service-agy-v2-refresh-and-errors.md) | AGY V2 受管刷新、原工具轮缺失与一轮进行中 CLI 错误识别 |
| [反重力工具续轮与开流失败（核心）](./service-agy-tool-turns-core.md) | 反重力工具续轮与开流失败边界主契约 |
| [反重力工具续轮与开流失败（合同续）](./service-agy-tool-turns-contracts.md) | 反重力工具续轮后续契约与校验错误矩阵 |
| [反重力工具续轮与开流失败（测试）](./service-agy-tool-turns-tests.md) | 反重力工具续轮场景示例与必需测试 |
| [AGY V2 续轮防死锁与历史工具分叉](./service-agy-v2-hardening.md) | AGY V2 防死锁、显式会话头、Gemini 历史分叉与账号封禁刷新 |
| [cc2api Settings & Database（总览）](./settings-database.md) | 双库栈、迁移规则、SQLite 路径、Settings Key 与 Account 字段同步 |
| [缓存设置、旧生成器退役与工具过滤](./settings-cache-and-retirement.md) | 消息缓存设置、主/子代理 TTL、旧生成器退役、空闲回收与禁用工具 |
| [账号扩展、PostgreSQL 兼容与套餐分级](./settings-accounts-and-pg.md) | 减少子代理调用、PG 可空参数缓存、提交可见性与 Ultra 分级展示 |
| [网关请求窗口费用](./settings-window-cost.md) | 网关请求窗口费用统计与计价契约 |
| [请求级诊断与发送尝试关联](./settings-request-diagnostics.md) | 请求级诊断主契约与发送尝试关联模型 |
| [请求诊断验证、零块拒答与 V2 协议头](./settings-request-diagnostics-tests.md) | 请求诊断测试矩阵、V2 零块拒答诊断与 V2 Messages 协议头 |
| [Messages 响应有界事件观察](./settings-response-events.md) | Messages 响应流式有界事件观察契约 |
| [CC 组装后私有采集与 V2 入口/写出](./settings-cc-capture-and-v2-headers.md) | CC 组装后私有采集、V2 网关入口头部与发送器最终写出 |
| [AGY 多平台请求记录与受控阶段采集](./settings-agy-records-capture.md) | AGY 多平台请求记录字段与受控阶段采集 |
| [cc2api Backend Testing & Quality](./testing-quality.md) | Rust 后端验证命令、脱敏红线、本地拒绝错误体与反过度防御清单 |
| [代理目录与账号选线](./proxy-directory.md) | 目录 API、凭据与引用边界、出口检测、版本 2/3 迁移与任务选线 |
| [账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md) | 数据身份与生命周期的权威位置 |

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
cd services/gateway
cargo fmt --check
cargo test --locked
```

- [代理目录与账号选线](./proxy-directory.md)：目录API、凭据与引用边界、出口检测及版本2/3迁移。
