# 启动和查看 Codex Flower 团队

## 当前 Codex 会话

在项目里输入以下任一种请求。单条故障可以直接附上脱敏错误或时间。

```text
$flower-loop
$flower-loop patrol
$flower-loop agy-find 先查最近的 AGY原生请求失败，按外部请求去重
$flower-loop cc-find 核对 CC V1 和 V2 的流内错误和切渠道结果
$flower-loop flower 修复本批已确认的问题，验收后由主控发版，线上升级交给我
```

直接输入 `$flower-loop` 即可把本轮修复、提交、推送、版本号、更新说明和发版交给主控。主控验签后交接，生产升级由你决定。只看线上分类时使用 `patrol`。要优先处理某个会话，可以把时间或脱敏请求短号附在 `$flower-loop flower` 后面。

在 Codex CLI 中输入 `/subagents`，用方向键选择线程，按回车查看命令、进度和结果。已经完成的线程也能回看。在 0.177.4 中，还可以用 `Alt+←`、`Alt+→` 切换。子线程视图只读，回到 `Main` 向主控补充要求。

`Main` 承担 `agent-flower` 的职责。四个子角色按需出现，例如线程 `/root/agent_agy_find` 对应角色 `agent-agy-find`。新会话从项目 `.codex/agents/` 加载角色。旧会话缺少新角色时按技能中的临时映射工作。

## 新终端

在仓库根目录执行。Shell 示例用单引号保留字面量 `$flower-loop`。

```bash
codex '$flower-loop'
codex '$flower-loop patrol'
python3 .agents/skills/flower-loop/scripts/launch_flower_loop.py --mode print
python3 .agents/skills/flower-loop/scripts/launch_flower_loop.py --mode single --role agy-find --request '排查上次更新后的工具回执'
python3 .agents/skills/flower-loop/scripts/launch_flower_loop.py --mode tmux --role patrol
python3 .agents/skills/flower-loop/scripts/launch_flower_loop.py --mode wt
```

默认只打印命令。`single` 在当前终端打开 Codex，`tmux` 创建一个会话，`wt` 从 WSL 打开 Windows Terminal 标签页。三种方式都只启动一个主控。使用 `--role` 选择工作范围，`--request` 追加本次请求。参数可在终端历史或进程列表中出现，请使用脱敏描述。模型和推理强度默认沿用 Codex 设置。

原有 Claude 启动器仍位于 `.claude/skills/flower-loop/scripts/launch_flower_loop.py`。五窗及 Claude 权限参数属于该入口。
