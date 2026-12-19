---
kind: sop
triggers: [线上排查, ssh, remote deploy, us, new-api, 远程部署, 题库同步]
---

# 线上 SSH 排查与运维入口

> 正式 Flower2API 平台的部署、备份与更新由 [deploy/flower2api/README.md](../../../../deploy/flower2api/README.md) 与 [平台在线更新合同](./platform-online-update.md) 所有；旧三镜像（`vibebench-{orchestrator,worker,sidecar}`）与旧独立 `cc2api` 远程部署流程已退役。

## 线上 SSH 排查入口

开发机的终端和各类代理共用 `/root/.config/flower-ops/ssh <环境> '<远端命令>'`。先按服务选择 SSH 入口。

| 环境 | 排查范围 | SSH 目标 | 仓库外配置 |
| --- | --- | --- | --- |
| `us` | US 主服务、Flower2API 网关和 Claude V2 热核 | `us.flower-cli.com:22` | `/root/.config/flower-ops/us.env` |
| `new-api` | new-api 渠道、转发和请求日志 | `main.flower-cli.com:22` | `/root/.config/flower-ops/new-api.env` |

配置目录归 root 所有，权限为 `0700`。两个 env 文件权限为 `0600`。仓库里的 `.deploy/cc2api.env` 是受 Git 忽略的 US 配置入口，可以指向仓库外的 `us.env`。在任意检出目录排查时直接使用 SSH 助手，口令由助手读取并经文件描述符交给 SSH。配置缺失或主机密钥校验失败时，按本机私有配置核对后再试。

```bash
/root/.config/flower-ops/ssh us 'docker ps --filter label=vibebench.deployment=us'
/root/.config/flower-ops/ssh new-api 'docker ps --filter name=new-api'
```

只读验证分别确认 US 网关和编排容器、`new-api` 容器存在。涉及两层转发的故障按请求 ID 和时间对齐两侧记录。不要把密码、token 或原始凭据写入 spec、README 或任务日志。

## 相关运维契约导航

- **平台构建、签名发行、在线更新与回退**：见 [平台在线更新合同](./platform-online-update.md) 与 `deploy/flower2api/SYSTEM-UPDATES.md`。
- **账号级 CLI 版本 / 模型 / 思考预算快照与页面覆盖优先级**：见 [database-run-identity-snapshot.md](../../orchestrator/backend/database-run-identity-snapshot.md#scenario-run-claude-code-运行身份快照与继续对话)（页面覆盖值优先于 `.env` 兜底，抓包 run 不受普通页面覆盖影响）。
- **Topic 题库同步（`scripts/sync-topics-db.py`）**：
  - `resources/topics.md` 仅在 SQLite `topics` 表为空时首次 seed；已有实例更新题库须显式运行：
    ```bash
    python3 scripts/sync-topics-db.py --topics resources/topics.md --db data/db.sqlite [--validate-only] [--apply]
    ```
  - 默认 dry-run；`--apply` 前自动生成同目录 `db.sqlite.bak-YYYYMMDD-HHMMSS`（SQLite backup API），按 `topics.no` 原位 upsert 并保留既有 `id` 及本地自定义 `no > 600`。
  - 600 题校验规则、解析兼容与定向恢复边界见 [topic-prompt-contract.md](../../orchestrator/backend/topic-prompt-contract.md)。
