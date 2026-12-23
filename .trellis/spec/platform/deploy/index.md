# 平台构建与部署规范

## 适用范围

deploy/、images/ 与 .github/workflows/；跨模块升级和发行合同。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [Auth Design (Cookie Session)](./auth-design.md) | WebUI Cookie Session 鉴权与中间件豁免 |
| [Worker 与 Sidecar 运行契约](./worker-sidecar-contract.md) | 上游代理协议、完成判定、Auto 引导与 Managed OAuth |
| [Claude Code 官方协议抓包](./official-protocol-capture.md) | 正式抓包链路、权限模式矩阵与限频隔离 |
| [v3 平台在线更新合同（总览）](./platform-online-update.md) | 核心更新门禁、数据环境合同、校验矩阵及子规范导航 |
| [自动数据库迁移与版本展示](./update-database-migrations.md) | 双库自动迁移、原操作恢复与平台语义版本展示兼容 |
| [构建发布解耦与单仓布局兼容](./update-ci-release-and-layout.md) | 构建/手动发布解耦、v3 升级连续性与冻结资源布局 |
| [构建缓存与有限并发验收](./update-build-cache-and-naming.md) | flower2api 构建缓存与有限并发验收合同 |
| [部署命名切换与两阶段兼容](./update-deployment-compat.md) | 单部署名称切换、CLI 临时文件与历史账号集群升级 |
| [AGY 产物交付与中央快速换版](./update-agy-delivery-and-quick.md) | AGY 产物随镜像交付、发行前验收与中央快速换版 |
| [准备切换耗时与候选项目库](./update-timing-and-rollout.md) | 系统更新准备/切换耗时口径与候选项目库准备验收 |
| [分步下载、账号更新与镜像回收](./update-staged-download-and-gc.md) | 分步下载、本机账号后台更新与平台候选镜像回收 |
| [节点更新容错与停用账号保留](./update-node-resilience.md) | containerd 摘要标签、节点回退退避与停用 Claude 账号保留 |
| [全链路无感升级与 AGY 热切核](./update-zero-downtime-and-hot-switch.md) | sender 解耦、AGY 双监督器热切核、远端逐号滚动与控制面蓝绿切流 |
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
