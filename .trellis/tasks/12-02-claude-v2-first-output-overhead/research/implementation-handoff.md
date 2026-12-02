# 指定窗口实施交接

## 当前恢复位置

外部清理误删后，性能实施继续使用 `/root/project/v2-first-output-overhead-recovered-20261202/source`；策略窗口恢复到 `/root/project/vibecoding-bench-policy-recovery-20261202`；主窗口统一候选为 `/root/project/vibecoding-bench-release-recovery-20261202`。以下 `.deploy` 路径保留为初次实施记录。基线仍为 `a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf`，分工与已批准范围继续有效。保全材料位于 `/root/.local/state/flower2api-release-recovery-20261202/supervisor-backup`。

## 授权与分工

用户已在完整 Brief 展示后明确要求截图中的 Codex 窗口实施，并要求主窗口持续监督、推进、验证和完成。任务已由主窗口激活为 in_progress。

- 实施窗口：01a23633-b1c8-7752-a0be-5b31b899a5fd，原消息为“你好”，根目录 /root/project/vibecoding-bench。
- 监督窗口：01a2360a-ac0b-7db2-94c0-e61b0af9b706。
- 本次由用户直接指定现有窗口，采用原生 codex_tui 消息交接。当前 route implement=subagent。实施者直接执行，保持现有模型配置；实现与检查均由既有两窗口完成。

## 实施所有权

你负责当前任务三项实现、对应测试和独立检出中的产品差异。主窗口负责主任务生命周期、Check-All、规范评估和 Git 交付门禁。

你与其他窗口共享文件系统。保护其他人的改动。其他窗口正在 .deploy/v2-policy-readiness-20261202/source 修复策略就绪、错误通知和连续恢复。当前任务不写入该检出。对共享模块的改动采用独立基线，最终核对组合兼容；发现整合依赖时通知主窗口。

根目录主分支代码停留在较早版本，且已有大量无关变更。当前基线 a2fcb0ada59c6be6dbc17048ab47cf26c0af6bdf 在 .deploy/v2-runtime-performance-20261202/source。先核对来源与状态，再建立独立实施检出，例如 .deploy/v2-first-output-overhead-20261202/source。优先用已有适合的检出，具体建检出方式按项目规范。不要覆盖原性能任务或策略任务检出。

开始时读取 .codex/agents/trellis-implement.toml 的角色约束、trellis-before-dev、implement.jsonl 及 PRD/design/implement/brief。如果你的会话尚未绑定本任务，可按已有人工授权运行 task.py start 同一目录。该窗口是被用户选定的实施者，直接实施并将结果交回主窗口。

## 范围与关键边界

1. 启动许可：消除同一次 GET 内重复 peer 扫描，缩小锁内 procfs/文件 I/O；保持真实 CLI/socket、handle/AT/期限/代理换代与独立 CONNECT 核验。禁止跨请求凭据放行缓存、静默降级与削弱身份约束。任何锁外观测都需使用点重验。
2. 历史摘要：优化密集短消息逐条编码，原 canonical JSON 字节和 SHA256 必须完全相同；实测选择有界编码批次。减少同次 prepare 内重复前缀摘要。合法大消息、Unicode、工具、图片和嵌套扩展继续支持。
3. 当前活动 Python worker 回收：独立 1 GiB（1024 MiB）阈值 AND 连续完全空闲 120 秒。5 秒巡检保留。CLI 容量常量保持原值。新业务重置空闲，状态轮询等只读连接保留业务空闲年龄；全部在途连接仍保护本次回收。工具等待、driver 会话和有效后台授权阻止回收。旧版本清理沿原规则。

先阅读相关类与实际方法定义，所有新增公共 API 和复杂逻辑注释使用中文。设计需随实际发现同步给监督者；业务取舍变化先报告。

## 交付与验证

- 先回复实际检出、基线和准备修改的文件。
- 持续写 research/implementation-progress.md，报告当前阶段、可复现的问题和下一步；每项完成记录具体文件、测试命令与结果。
- 执行 implement.md 中相关定向测试；使用合成数据、本地 HTTPS 和隔离真实 CLI/worker 验证。证明 120 秒边界、只读轮询期间能够回收、并发新请求使旧证明失效、真实退出后名额归还。
- 同负载对照冷/热首输出与两类历史 CPU/分配，记录原始证据。必要时复用 .deploy/v2-runtime-performance-20261202 的固定 CLI 与验证镜像，并核对实际来源。
- 组合另一窗口未提交变更时采用隔离副本，核对输入摘要。保留它的原文件。
- 写 research/implementation-results.md，包含实际源码目录、基线、精确 diff、有效验证、待处理点和风险。实现交回监督窗口后由主窗口执行正式检查和收尾。
- 产品提交、推送及正式发行由主窗口按用户授权和原 Git 门禁处理。
