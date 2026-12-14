# 来源专项运维规范

## 适用范围

保留原运行时仓库的专项恢复知识；按来源工具和实际触发条件执行。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [Codex Flower 团队](./codex-flower-team.md) | 单主控启动、巡检范围与发行材料验签 |
| [Auto loop 多仓恢复](./auto-loop-recovery.md) | 当前合同与验证要求 |
| [账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md) | 数据身份与生命周期的权威位置 |

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
先读取专项规则中的来源说明，核对实际工具版本、基线及授权。
```
