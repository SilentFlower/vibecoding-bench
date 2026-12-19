# 原生运行时规范

## 适用范围

services/runtime/ 的 TypeScript 控制层、原生适配和日志协议。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [请求日志合同（总览与采集查询）](./logging-guidelines.md) | 采集、持久化与只读查询主契约及日志子规范导航 |
| [TLS 旁路与最终写出采集](./logging-tls-capture.md) | Linux x64 原生 TLS 接受边界与最后本地写出采集 |
| [本地常驻池联调与最终采集](./logging-local-pool.md) | 本地 Claude Code 常驻池联调与最终采集 |
| [本地池启动诊断与测试采集](./logging-pool-startup.md) | 测试专用 TLS 采集与本地池双客户端故障隔离 |
| [代理关联视图与失败现场取证](./logging-agent-and-forensics.md) | 客户端启动证据代理关联视图与手工本地池失败取证 |
| [发送器异常摘要与 CRIU 失败诊断](./logging-diagnostics-and-criu.md) | 原生发送器安全异常摘要与 CRIU 模板/恢复失败诊断 |
| [固定 280/293 原生运行时合同（总览）](./runtime-contract.md) | 双版本自动选择、平台内置准入、293 签名分发及运行时子规范导航 |
| [结构化 API 到单次原生发送](./runtime-native-submission.md) | 单次原生发送签名、核心契约与错误矩阵 |
| [原生发送验证与首响应预算](./runtime-native-submission-tests.md) | 单次原生发送示例/测试、原始输入消费者与首响应预算 |
| [前置上游选择与 293 原生正文接入](./runtime-ingress-and-headers.md) | 前置上游选择、按需 TLS 验证与 293 正文构造失败收口 |
| [入站兼容与 CLI 用途归因](./runtime-compat-and-attribution.md) | 服务端 Base URL 兼容、CLI 原生用途归因与请求头白名单 |
| [运行时压缩适配与第一方遥测](./runtime-compaction-and-telemetry.md) | 官方运行时压缩适配与默认关闭的第一方遥测 |
| [消息缓存策略与子代理提醒](./runtime-cache-and-subagent.md) | 可选 sub2api 缓存策略与 native293 子代理提醒锚定 |
| [原生进程池 CRIU 热模板恢复协议](./runtime-criu-template.md) | CRIU 热模板恢复协议 1 准入与生命周期 |

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
cd services/runtime
bun install --frozen-lockfile
bun run typecheck
bun test tests/unit
bun run test:integration
```
