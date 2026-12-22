# 编排服务规范

## 适用范围

services/orchestrator/ 的 Python 服务、数据库、账号运行环境和工程调度。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [v3 固定账号运行环境契约（总览）](./account-runtime-v3.md) | 跨模块身份/生命周期导航入口与全部 v3 子规范目录 |
| [Claude V2 切换、后台交接与思考签名](./v3-claude-v2-lifecycle.md) | V1/V2 切换、后台派工流式交接与思考签名 400 同轮恢复 |
| [Claude V2 慢工具回执与空闲回收](./v3-claude-v2-idle-and-slow-tools.md) | V2 慢工具回执、空闲 worker 回收与临时历史生命周期 |
| [Claude V2 启动首错与私有回调分段](./v3-claude-v2-startup-and-callbacks.md) | V2 启动首错分层等待、工具流停滞与私有回调双向分段 |
| [Claude V2 工具续轮断线恢复与默认工具](./v3-claude-v2-reconnect-and-controls.md) | V2 工具续轮断线恢复、直接工具回执与原版默认工具控制 |
| [V2 工具回执原轮续接（核心）](./v3-claude-v2-tool-receipts.md) | V2 工具回执原轮续接与独立历史主契约 |
| [V2 工具回执回归与 CC V2 加固](./v3-claude-v2-tool-receipts-tests.md) | V2 工具回执场景回归、正文上限、断流防重与缓存断点保护 |
| [V2 冷导入已闭合工具历史（合同 1）](./v3-cold-import-contracts-1.md) | V2 受管账号从普通 Messages 冷导入核心契约 |
| [V2 冷导入已闭合工具历史（合同 2）](./v3-cold-import-contracts-2.md) | V2 冷导入后续合同细则 |
| [V2 冷导入校验与测试（一）](./v3-cold-import-tests-1.md) | V2 冷导入错误矩阵、案例与第一批测试 |
| [V2 冷导入测试（二）](./v3-cold-import-tests-2.md) | V2 冷导入第二批回归测试 |
| [V2 冷导入测试（三）与局部准入](./v3-cold-import-tests-3.md) | V2 冷导入第三批回归测试与四项局部准入兼容 |
| [固定 Docker 与 API/CLI 独立调度（核心）](./v3-docker-runtime-core.md) | 固定 Docker 环境、API/CLI 独立调度与证据恢复核心合同 |
| [固定 Docker 与证据恢复（合同续与校验）](./v3-docker-runtime-contracts.md) | 固定 Docker 后续合同、校验矩阵、示例与测试 |
| [v3 凭据单一所有者与关联重授权](./v3-credentials-and-reauth.md) | 凭据交接协议 1、关联重授权提交恢复与 US 口令例外 |
| [v3 授权码投递与未提交登录草稿](./v3-login-drafts-and-codes.md) | 授权码投递回执与未提交登录草稿完整清理 |
| [v3 原生 TLS 身份同步与独立账号动作](./v3-identity-and-actions.md) | 原生 TLS 账号身份同步、独立账号动作与进程指标 |
| [cc2api 删除后悬空绑定收口](./v3-dangling-bindings.md) | cc2api 删除后悬空绑定收口与凭据交接 |
| [v3 三角色隔离与 CPU 型号画像](./v3-isolation-and-cpu-profile.md) | 三角色 Docker 隔离、OAuth 出口与常规内核/CPU 画像 |
| [持久计算机身份、DMI 与物理特征面板](./v3-machine-identity-and-panel.md) | 持久计算机身份、DMI 读取与只读物理特征面板 |
| [v3 精简备份与旧镜像回收](./v3-backup-and-image-gc.md) | 精简备份、不可变制品维护与部署后旧镜像回收 |
| [账号 CLI 版本抓包与 ClientHello 证据](./v3-cli-version-and-clienthello.md) | 账号 CLI 版本迭代抓包与 ClientHello 私有证据摘要 |
| [V3 原生 Sender 共享映像池（核心）](./v3-native-sender-pool.md) | 原生 sender 共享映像池与资源预算核心契约 |
| [原生 Sender 池测试与内核交付](./v3-native-sender-pool-tests.md) | 原生 sender 池验证及请求内核随平台版本交付迁移 |
| [在线 CPU、内容采集、CRIU 与遥测](./v3-resources-capture-and-criu.md) | 三角色在线 CPU、内容采集开关、CRIU 选择与官方遥测 |
| [代理保存、有界汇总与 Scratchpad](./v3-proxy-and-scratchpad.md) | 交互式任务代理保存、环境列表有界汇总与 CLI scratchpad |
| [独立接单与账号整体停用](./v3-independent-work-control.md) | 独立接单开关与账号整体停用状态机 |
| [人工节点集群与停机迁移（核心）](./v3-cluster-migration-core.md) | 人工节点集群、所属执行与停机迁移主契约 |
| [远程节点管理与 SSH 认证兼容](./v3-cluster-nodes-and-ssh.md) | 停机迁移示例测试、节点改名移除与 SSH 密码/密钥兼容 |
| [节点升级 CLI 预下载与账号恢复隔离](./v3-node-cli-preload-and-isolation.md) | 停机前共享 CLI 预下载、进程组锁清理、有序超时阶梯与单账号恢复放行 |
| [集群迁移兼容与暂停维护](./v3-cluster-pause-compat.md) | 集群迁移暂停维护兼容与平台升级衔接 |
| [迁移后额度交接、上传续接与网络自愈](./v3-cluster-post-migration-and-net.md) | 迁移后额度游标、上传续接、历史抓包、PMTU 与 SSH 隧道自愈 |
| [AGY 运行环境与 Gemini 业务接入（核心）](./v3-agy-runtime-core.md) | AGY 账号运行环境与 Gemini 业务接入核心合同 |
| [AGY 运行环境校验与测试](./v3-agy-runtime-tests.md) | AGY 运行环境错误矩阵、案例与必需测试 |
| [AGY 1.5.20 候选改选与同形体策略](./v3-agy-candidate-and-homoglyph.md) | AGY 1.5.20 候选登记改选与系统文本同形体策略 |
| [AGY 1.5.20 V2 提示词兼容（核心）](./v3-agy-v2-compat-core.md) | AGY 1.5.20 V2 提示词与请求兼容核心契约 |
| [AGY 1.5.20 V2 提示词兼容（合同续）](./v3-agy-v2-compat-contracts.md) | AGY 1.5.20 V2 兼容后续合同 |
| [AGY 1.5.20 V2 提示词兼容（测试）](./v3-agy-v2-compat-tests.md) | AGY 1.5.20 V2 兼容校验矩阵与必需测试 |
| [AGY 1.5.20 统一认证与写前恢复](./v3-agy-v2-governance-and-recovery.md) | AGY 1.5.20 `/usage` 额度、设备骨架、监督器治理与写前凭据恢复 |
| [反重力账号节点迁移](./agy-node-migration.md) | 网关归属、排空、双向迁移与平台换批 |
| [迁移目标撤销与重试](./node-migration-revocation.md) | CC 和 AGY 的旧目标隔离证明、同版本重试 |
| [Database Guidelines](./database-guidelines.md) | SQLite 核心查询、迁移、软删除与 cc2api 绑定/养号状态机 |
| [Run 运行身份快照与继续对话](./database-run-identity-snapshot.md) | run 的 CLI 版本/模型/思考预算快照与续聊继承 |
| [被动额度等待与原任务恢复](./database-quota-passive-wait.md) | 限额等待状态机与原任务恢复 |
| [账号级额度阈值与被动采集](./database-quota-thresholds.md) | 任务/养号额度阈值与 rate_limits 被动采集 |
| [v3 账号当地运行窗口与准备后复查](./database-account-schedule-window.md) | 账号时区固定与当地运行窗口调度 |
| [Directory Structure](./directory-structure.md) | 当前合同与验证要求 |
| [Error Handling](./error-handling.md) | 当前合同与验证要求 |
| [Logging Guidelines](./logging-guidelines.md) | stdlib logging 约定与敏感字段脱敏红线 |
| [项目迭代模式契约（总览与逐仓研究 SOP）](./project-iterations.md) | 真实 GitHub 百项目逐仓研究 SOP 及项目迭代子规范导航 |
| [Legacy Schema 1 线性步骤](./projects-schema1-legacy.md) | legacy 内容 schema 1 线性步骤与计划执行 |
| [Schema 1 验证与有界只读查询](./projects-schema1-tests-and-query.md) | schema 1 验证及项目/账号管理状态有界只读查询 |
| [Schema 2 多场景执行与串行评审](./projects-schema2-execution.md) | 内容 schema 2 多场景任务、policy 3 与串行资源交接 |
| [Schema 2 原生验证与套件校准](./projects-schema2-native-verify.md) | verify_native、原生套件布局、真实子测试与 Git 字节保真 |
| [Schema 2 错误矩阵与验证](./projects-schema2-verification.md) | 内容 schema 2 校验矩阵、案例与必需测试 |
| [Schema 3 与 Pi 单目标指挥](./projects-schema3-and-single-goal.md) | 内容 schema 3 开发周期、动态需求方与 Pi 单目标指挥 |
| [Pi 上下文隔离与中断恢复](./projects-pi-context-and-recovery.md) | Pi 按工程目标隔离上下文、中断自动恢复与断流诊断 |
| [验收反馈与自动复验](./projects-review-feedback.md) | 观察器三键诊断协议与验收反馈自动复验契约 |
| [验收反馈与自动复验验证矩阵](./projects-review-feedback-tests.md) | 验收反馈错误矩阵、案例与必需测试 |
| [目录命名、事件唤醒与同代恢复](./projects-naming-and-events.md) | 自然目录命名、Pi 事件唤醒与 CLI 同代恢复尝试隔离 |
| [Python 补丁兼容与持久启动故障](./projects-runtime-startup-errors.md) | ProjectRuntimeError 恢复语义与持久启动故障契约 |
| [Quality Guidelines](./quality-guidelines.md) | 当前合同与验证要求 |
| [Topic Prompt Contract](./topic-prompt-contract.md) | Topic 默认提示词生成模式、去重指纹与持久化一致性 |
| [自包含题库与有限业务补充](./topic-followups-library.md) | 600 题自包含题库校验与冻结有限业务补充契约 |
| [题库补充随机时间投递](./topic-followup-scheduling.md) | 定时补充随机时间窗口投递与阶段证据契约 |

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -m unittest discover -s services/orchestrator
```
