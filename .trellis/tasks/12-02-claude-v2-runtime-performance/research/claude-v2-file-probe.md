# 固定版 Claude Code 文件凭据探测

## 环境

使用 v1.37.0 发行账号镜像中运行环境，官方程序来自已有发行验收制品，CLI 版本为 2.1.293。程序 SHA256 为 8968405e26db478af44eabc4635ab5ca557057b702a54460a59c13e1b253e978。容器仅有回环网络，非 root，根文件系统只读。Python 临时夹具在真实 PTY 驱动 CLI，每个探测使用独立 HOME 和 CLAUDE_CONFIG_DIR。两个 OAuth AT 均为合成值，所有输出用 A 或 B 表示。HTTP 夹具核对实际 Authorization 和 OAuth 请求标记。文件用临时文件和 rename 原子替换。使用现有发行传输所用的 ANTHROPIC_BASE_URL 路径前缀，关闭非必要网络流量。

## 结果

| 场景 | 观察 |
| --- | --- |
| 环境变量对照，同时替换凭据文件 | 同一 PID 两轮都用 A |
| 文件模式，A 仍有效时切换 B | 同一 PID 第二轮用 B |
| 文件模式，A 只剩 120 秒时切换 B | 同一 PID 第二轮用 B |
| 文件模式，A 在两轮间过期后切换 B | 同一 PID 第二轮用 B |
| 进程启动时文件里的 A 已过期，缺少 RT | CLI 仍然尝试用 A 发模型请求 |
| 等待 Read 工具时替换文件，A 尚有效 | 同一 PID 带原工具 ID 和真实夹具内容完成，续轮发 B |
| 等待 Read 工具直到 A 过期后替换文件 | 同一 PID 带原工具 ID 和真实夹具内容完成，续轮发 B |

普通第二轮在真实 Stop hook 回执后输入。工具场景由回环发原生 Read tool_use，临时 PreToolUse hook 在已确认进入工具时暂停，原子替换后解除，检查原 tool_use_id、合成文件内容、Stop 和终端最终输出。普通轮另用只含 accessToken、expiresAt 和 user:inference scope 的最小文件重复验证，结果一致。工具夹具使用的文件含真实到期时间及对应 OAuth 元数据。完整夹具在 /tmp/flower-tui-file-probe.aeCtObRw，结果仅保留合成值标签。

这是官方 CLI 对文件与回环头的验证。新 Gateway 与 Sender 的集成、产品守卫和真实账号发版验收分别由实施验证覆盖。发行 v1.37.0 的独立证据记录了同一账号活跃 B 连续三次投递，孤儿 A 的迟到回执产生零次投递。当时的本地发行隔离证据保存在 `.deploy/qa-tui-orphan-20261125/signed-runtime/result.json`。
