# 平台构建与部署规范

## 适用范围

deploy/、images/ 与 .github/workflows/；跨模块升级和发行合同。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [Auth Design (Cookie Session)](./auth-design.md) | WebUI Cookie Session 鉴权与中间件豁免 |
| [Worker 与 Sidecar 运行契约](./worker-sidecar-contract.md) | 上游代理协议、完成判定、Auto 引导与 Managed OAuth |
| [Claude Code 官方协议抓包](./official-protocol-capture.md) | 正式抓包链路、权限模式矩阵与限频隔离 |
| [v3 平台在线更新合同](./platform-online-update.md) | 双镜像构建、签名发行、在线更新与回退 |
| [线上 SSH 排查与运维入口](./remote-deploy.md) | US/new-api SSH 助手、题库同步与运维导航 |
| [账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md) | 数据身份与生命周期的权威位置 |

> 历史归档（不纳入活规范巡检）：[旧三镜像包退役归档](../../archive/legacy-images-retirement.md)、[AGY 1.5.9 原版凭据研究合同](../../archive/agy-credential-contract.md)。

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
python3 deploy/flower2api/verify_database_definitions.py
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -m unittest discover -s deploy/flower2api
```
