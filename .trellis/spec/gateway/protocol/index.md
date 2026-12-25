# 网关协议规范

## 适用范围

services/gateway/ 的 Claude Code 画像和请求协议。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [Claude Code Profile Upgrade（总览、CCH 与 Beta）](./claude-code-profile-upgrade.md) | 版本常量、CCH 算法与 Beta 顺序主契约及协议子规范导航 |
| [Body 契约与 2.1.280 补充端点](./profile-body-and-endpoints.md) | Fable/Opus/Haiku Body 改写、2.1.280 非遥测端点与超时 |
| [版本画像升级校验与反模式](./profile-upgrade-verification.md) | 升级错误矩阵、案例、必需测试与 Common Mistakes |
| [Claude Code 版本升级跨层检查清单](../../platform/operations/claude-code-version-upgrade-sop.md) | CC V2 / AGY V2 / 网关 / new-api 跨层版本升级 SOP 与真机验收清单 |
| [Auto Mode Safeguards / Classifier 与 Fast Mode](./profile-auto-and-fast-mode.md) | Auto/Plan safeguards、classifier 版本化与 Fast Mode 透传 |
| [版本画像切换与按 UA 选择画像](./profile-switching-and-ua.md) | 版本画像切换与客户端 UA 请求画像选择 |
| [Claude Code 2.1.293 画像与准入预设](./profile-293-preset.md) | 2.1.293 画像、280/293 准入预设与原生 Messages 代理关联头 |
| [Messages 规范化与 currentDate 治理](./profile-messages-normalization.md) | currentDate 风险治理、流式选择、Beta 多值与 Git 用户名提醒 |
| [出站 TLS 对齐与画像版本绑定](./profile-tls-binding.md) | 统一出站 TLS 对齐原生 293 与 TLS 画像版本绑定冻结传输 |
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
cargo test --locked
cargo test cch
```
