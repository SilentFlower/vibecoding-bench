# Codex 五角色试跑依据

调研时间为 2026 年 12 月 14 日，工作分支为 `flower2api`。

## 现状与能力

- `.claude/agents/agent-{cc-find,cc,agy-find,agy}.md` 各自负责一条业务线的排查或修复。主控由会话承担。提交 `8c25cbef5` 中 `.agents/skills/flower-loop/` 和 `.claude/skills/flower-loop/` 的四个文件逐一同内容。现有 Codex 侧入口使用 Claude 的启动命令和专属调度工具，并把发布、线上升级、周期任务相连。
- 本地主程序 `codex-cli 0.177.4`。官方[子代理说明](https://learn.chatgpt.com/docs/agent-configuration/subagents)列出项目级 `.codex/agents/*.toml` 的 `name`、`description`、`developer_instructions` 三项必需字段。子线程沿用父会话的权限。仅写“只读”属于角色行为约束，生产取数由主控集中执行。官方[终端命令](https://learn.chatgpt.com/docs/developer-commands?surface=cli)提供 `/subagents` 查看子线程。通用聊天选择器是 `/agents`。
- `.codex/config.toml` 现有深度设置为 1。本次会话提供主控及三个同时运行的子线程位置。可在同一主控下分两轮完成四个角色。四个已注册的 Trellis 角色承担 Trellis 原有职责。自定义 Flower 角色需要显式接收任务范围及证据。
- 亲测 `codex app-server --print-startup-config` 可读。全局严格检查命中用户级配置第 4 行的 `network_access` 未知项。团队文件的验证使用独立临时配置和离线命令，避免更改个人配置。主会话中的子角色工具枚举以当次实测为准。
- `deploy/flower2api/SYSTEM-UPDATES.md:26–49`、`.github/workflows/v3-release.yml:1–40、108–137`、`.trellis/spec/platform/deploy/platform-online-update.md:291–313` 分开发行与安装。分支推送触发构建检查，正式发版由主控在范围和来源确认后调度 `v3-release.yml`。发布产物和受信目录可核验后，向用户交接。
- `.trellis/spec/platform/deploy/remote-deploy.md:13–29` 规定了两条线上取证入口。用户控制生产升级。主控交付版本、源码和发行验证结果即完成发布职责。

## 本轮试跑

四个原生子线程在主控下分两轮运行，线程名为 `agent_cc_find`、`agent_agy_find`、`agent_cc`、`agent_agy`。原会话使用默认子线程显式指定职责。两名排查角色复核线上证据与代码，两名修复角色评估最小改动与验证路径。

在隔离的用户目录和本地回环响应服务中，使用 Codex CLI 0.177.4 的真实终端启动器和 tmux 验证四个项目角色。逐一对照角色文件确认每个新线程都收到对应的完整指令。`/subagents` 列出 `Main` 和四个子线程。回车可查看执行记录，`Alt+←` 和 `Alt+→` 可以切换，输入在主控进行。Windows Terminal 使用命令替身核对参数。

同组样本分别演练正式 Loop、`patrol` 和 `agy-find`。正式 Loop 自主选择已复现的会话中断进入修复批次，单列尚待验证的工具恢复策略和 CC 线上停止原因。另两个入口只交付所选范围的调查结果。发版演练包括重复触发、来源漂移、已有运行和已验签交接。

团队脚本 7 项测试通过。部署侧按模块隔离执行 35 个测试模块共 451 项，包含本机 Docker 回环。使用系统 Python 3.12 供不同 UID 的子进程执行，依赖沿用仓库虚拟环境。按上一批登记依据使用单独解包的 GCC 13.3.0-6ubuntu2~24.04.1 核验冻结的 AGY V1。系统自带 24.04.2 的 V1 摘要不同。数据库定义核对覆盖 bench 6 份与 gateway 27 份。

## 使用约束

- 已有 `.claude/` 保持独立。只处理 Codex 的技能、子角色和入口示例。用户可用当前会话发起工作。调用方授权范围和发布产物范围相符时由主控执行整段已授权工作。
- 不创建周期任务。只读排查本身不引出自动修改。仅发生工作流文档或角色配置变化时，跳过平台版本递增和真实发版。
