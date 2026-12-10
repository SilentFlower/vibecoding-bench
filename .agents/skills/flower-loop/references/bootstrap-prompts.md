# Flower Loop 五窗启动速查卡

## 方式一：一键脚本启动（推荐，自动带 `-n` 会话名与 `--model`）

```bash
# Windows Terminal 一键开 5 个带角色标题的标签页（默认 gemini-4-neon[1m]）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode wt --model 'gemini-4-neon[1m]'

# 换用其他模型，或按角色混搭模型
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode wt \
  --model 'gemini-4-neon[1m]' \
  --cc-model 'opus[1m]' \
  --agy-model 'opus[1m]'

# Linux tmux 一键 5 窗
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode tmux --model 'gemini-4-neon[1m]'

# 仅打印 5 条复制命令
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode print --model 'gemini-4-neon[1m]'
```

## 方式二：手动在 5 个独立终端启动（启动即指定模型与会话名）

```bash
# 窗口 1：主协调
claude -n agent-flower --model 'gemini-4-neon[1m]' --permission-mode auto '/flower-loop flower'

# 窗口 2：CC 修复调度
claude -n agent-cc --model 'gemini-4-neon[1m]' --permission-mode auto '/flower-loop cc'

# 窗口 3：CC 只读巡检
claude -n agent-cc-find --model 'gemini-4-neon[1m]' --permission-mode auto '/flower-loop cc-find'

# 窗口 4：AGY 修复调度
claude -n agent-agy --model 'gemini-4-neon[1m]' --permission-mode auto '/flower-loop agy'

# 窗口 5：AGY 只读巡检
claude -n agent-agy-find --model 'gemini-4-neon[1m]' --permission-mode auto '/flower-loop agy-find'
```

## 方式三：在已打开的 5 个会话中直接切入

在每个窗口先后输入：
1. `/rename agent-flower` → `/flower-loop flower`
2. `/rename agent-cc` → `/flower-loop cc`
3. `/rename agent-cc-find` → `/flower-loop cc-find`
4. `/rename agent-agy` → `/flower-loop agy`
5. `/rename agent-agy-find` → `/flower-loop agy-find`
