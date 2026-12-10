# Flower Loop v2 启动速查卡（单主控 + 弹性多具名子 Agent）

## 方式一：单主控一键启动（推荐，只需开 1 个窗口）

默认模型 `gemini-4-neon[1m]`，内部具名子 Agent（`.claude/agents/agent-*.md`）自动继承主控模型，并可按问题量横向拉起多个实例并行：

```bash
# 当前终端直接启动主控 agent-flower
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode single --model 'gemini-4-neon[1m]'

# Windows Terminal 新标签页启动主控 agent-flower
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode wt --model 'gemini-4-neon[1m]'

# tmux 会话启动主控 agent-flower
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode tmux --model 'gemini-4-neon[1m]'

# 仅打印可直接复制的命令
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode print --model 'gemini-4-neon[1m]'
```

或直接手动执行一条命令：

```bash
claude -n agent-flower --model 'gemini-4-neon[1m]' --permission-mode auto '/flower-loop'
```

若已在现有会话中：依次输入 `/rename agent-flower` → `/flower-loop`。

---

## 内部 4 个角色蓝图一览（支持按问题量与零交集文件锁横向多实例并行）

| `subagent_type` | 定义文件 | 弹性职责与权限边界 |
| --- | --- | --- |
| `agent-cc-find` | `.claude/agents/agent-cc-find.md` | CC V1/V2 与公共后台四维只读巡检，可多实例分片并行（工具层禁用 `Write`/`Edit`） |
| `agent-agy-find` | `.claude/agents/agent-agy-find.md` | AGY V2 专属四维只读巡检与缓存归因，可多实例分片并行（工具层禁用 `Write`/`Edit`） |
| `agent-cc` | `.claude/agents/agent-cc.md` | CC/公共编排修复，支持同域多实例按零交集文件锁并行；小～中修直接 2 层改码跑测，大重构按需调 Codex（≤3/6）；不自行 commit |
| `agent-agy` | `.claude/agents/agent-agy.md` | AGY V2 修复，支持同域多实例按零交集文件锁并行；小～中修直接 2 层改码跑测，大重构按需调 Codex（≤3/6）；不自行 commit |

---

## 方式二：旧版五独立窗口兼容模式（仅需多终端物理分离时使用）

```bash
# Windows Terminal 一键开 5 个独立标签页（支持按角色混搭模型）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --legacy-5pane --mode wt \
  --model 'gemini-4-neon[1m]' \
  --cc-model 'opus[1m]' \
  --agy-model 'opus[1m]'

# tmux 一键 5 窗 / 仅打印 5 条命令
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --legacy-5pane --mode tmux --model 'gemini-4-neon[1m]'
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --legacy-5pane --mode print --model 'gemini-4-neon[1m]'
```
