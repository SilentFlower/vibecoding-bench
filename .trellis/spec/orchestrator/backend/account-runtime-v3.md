# v3 固定账号运行环境契约（总览与导航）

> 本文件是 v3 固定账号运行环境、Claude V2、AGY 1.5.20 与节点集群的跨模块共同契约入口；各子领域完整合同已按主题拆分为同目录 `v3-*.md` 专注规范。

## Claude V2 发送器与工具续轮

- V1/V2 切换、后台流式交接与思考签名 400 恢复：[v3-claude-v2-lifecycle.md](./v3-claude-v2-lifecycle.md)
- 慢工具回执与空闲 worker 回收/临时历史：[v3-claude-v2-idle-and-slow-tools.md](./v3-claude-v2-idle-and-slow-tools.md)
- 启动首错分层等待、工具流停滞与私有回调分段：[v3-claude-v2-startup-and-callbacks.md](./v3-claude-v2-startup-and-callbacks.md)
- V2 工具续轮断线恢复与直接工具回执：[v3-claude-v2-reconnect-and-controls.md](./v3-claude-v2-reconnect-and-controls.md)
- V2 工具回执原轮续接与独立历史：[v3-claude-v2-tool-receipts.md](./v3-claude-v2-tool-receipts.md) · [场景回归与 v1.60 加固](./v3-claude-v2-tool-receipts-tests.md)
- V2 冷导入已闭合工具历史：[核心合同](./v3-cold-import-contracts-1.md) · [合同续](./v3-cold-import-contracts-2.md) · [校验与测试 1](./v3-cold-import-tests-1.md) · [测试 2](./v3-cold-import-tests-2.md) · [测试 3 与局部准入](./v3-cold-import-tests-3.md)

## 固定 Docker 账号环境、凭据与登录草稿

- 固定 Docker 与 API/CLI 独立调度：[核心合同](./v3-docker-runtime-core.md) · [合同续与校验](./v3-docker-runtime-contracts.md)
- 凭据单一所有者、关联重授权与 US 口令例外：[v3-credentials-and-reauth.md](./v3-credentials-and-reauth.md)
- 授权码投递回执与未提交登录草稿：[v3-login-drafts-and-codes.md](./v3-login-drafts-and-codes.md)
- 原生 TLS 身份同步与独立账号动作：[v3-identity-and-actions.md](./v3-identity-and-actions.md) · 悬空绑定收口：[v3-dangling-bindings.md](./v3-dangling-bindings.md)

## 隔离布局、物理画像、资源池与运维

- 三角色 Docker 隔离与常规内核/CPU 画像：[v3-isolation-and-cpu-profile.md](./v3-isolation-and-cpu-profile.md)
- 持久计算机身份/DMI 与只读物理特征面板：[v3-machine-identity-and-panel.md](./v3-machine-identity-and-panel.md)
- 精简备份与旧镜像回收：[v3-backup-and-image-gc.md](./v3-backup-and-image-gc.md)
- 账号 CLI 版本抓包与 ClientHello 私有证据：[v3-cli-version-and-clienthello.md](./v3-cli-version-and-clienthello.md)
- 原生 sender 共享映像池与资源预算：[核心合同](./v3-native-sender-pool.md) · [测试与内核交付](./v3-native-sender-pool-tests.md)
- 在线 CPU、请求内容采集、CRIU 选择与官方遥测：[v3-resources-capture-and-criu.md](./v3-resources-capture-and-criu.md)
- 代理保存、有界汇总与 CLI scratchpad：[v3-proxy-and-scratchpad.md](./v3-proxy-and-scratchpad.md) · 独立接单停用：[v3-independent-work-control.md](./v3-independent-work-control.md)

## 人工节点集群与迁移

- 人工节点集群、所属执行与停机迁移：[核心合同](./v3-cluster-migration-core.md) · [节点改名/SSH](./v3-cluster-nodes-and-ssh.md) · [暂停维护兼容](./v3-cluster-pause-compat.md)
- 节点迁移后额度交接、上传续接、历史抓包与网络自愈：[v3-cluster-post-migration-and-net.md](./v3-cluster-post-migration-and-net.md)

## AGY 运行环境与 Gemini/V2 接入

- AGY 运行环境与 Gemini 业务接入：[核心合同](./v3-agy-runtime-core.md) · [校验与测试](./v3-agy-runtime-tests.md)
- AGY 1.5.20 候选登记改选与系统文本同形体策略：[v3-agy-candidate-and-homoglyph.md](./v3-agy-candidate-and-homoglyph.md)
- AGY 1.5.20 V2 提示词和请求兼容：[核心合同](./v3-agy-v2-compat-core.md) · [合同续](./v3-agy-v2-compat-contracts.md) · [校验与测试](./v3-agy-v2-compat-tests.md)
- AGY 1.5.20 统一认证、设备骨架、监督器治理与写前恢复：[v3-agy-v2-governance-and-recovery.md](./v3-agy-v2-governance-and-recovery.md)

> 历史归档：[旧独立部署永久退役](../../archive/legacy-deployment-retirement.md)。
