#!/usr/bin/env python3
"""Flower Loop v2（单主控 + 内部具名子 Agent 协同闭环）一键拉起脚本（纯标准库）。

默认采用高效单主控模式：仅拉起 1 个 `agent-flower` 交互窗口（默认模型 `gemini-4-neon[1m]`），
4 个具名子 Agent（`agent-cc` / `agent-cc-find` / `agent-agy` / `agent-agy-find`）
通过 `.claude/agents/agent-*.md` 在主控会话内并行调度并自动继承主控模型。
如需退回旧版五独立窗口协作，可传入 `--legacy-5pane`。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

ROLES: tuple[str, ...] = ("flower", "cc", "cc-find", "agy", "agy-find")
DEFAULT_MODEL = "gemini-4-neon[1m]"
REPO_DIR = Path(__file__).resolve().parents[4]


def resolve_role_model(role: str, args: argparse.Namespace) -> str:
    """解析指定角色实际使用的模型名称。

    @param role 角色标识（flower|cc|cc-find|agy|agy-find）。
    @param args 命令行参数对象。
    @return 该角色最终模型名（优先角色专属覆盖，其次全局 --model）。
    """
    override_attr = f"{role.replace('-', '_')}_model"
    return getattr(args, override_attr) or args.model


def target_roles(args: argparse.Namespace) -> tuple[str, ...]:
    """根据是否启用旧版五窗模式决定本次拉起的角色窗口集合。

    @param args 命令行参数对象。
    @return 本次需要拉起的角色元组（默认仅单主控 flower）。
    """
    if args.legacy_5pane:
        return ROLES
    return ("flower",)


def build_claude_args(role: str, args: argparse.Namespace) -> list[str]:
    """构造单个角色窗口的 claude CLI 参数列表。

    @param role 角色标识。
    @param args 命令行参数对象。
    @return 传递给 claude 的完整参数列表（不含可执行文件名）。
    """
    cmd = [
        "-n", f"agent-{role}",
        "--model", resolve_role_model(role, args),
        "--permission-mode", args.permission_mode,
    ]
    if args.effort:
        cmd.extend(["--effort", args.effort])
    slash_cmd = "/flower-loop" if (role == "flower" and not args.legacy_5pane) else f"/flower-loop {role}"
    cmd.append(slash_cmd)
    return cmd


def build_shell_command(role: str, args: argparse.Namespace) -> str:
    """生成可直接粘贴或交给 tmux / wt 执行的单行 shell 命令。

    @param role 角色标识。
    @param args 命令行参数对象。
    @return 带目录切换与安全引号转义的启动命令字符串。
    """
    claude_cmd = shlex.join(["claude", *build_claude_args(role, args)])
    return f"cd {shlex.quote(str(REPO_DIR))} && {claude_cmd}"


def launch_single(role: str, args: argparse.Namespace) -> int:
    """在当前终端直接替换进程启动单个角色会话。

    @param role 角色标识。
    @param args 命令行参数对象。
    @return 若未 exec 则返回退出码。
    """
    os.chdir(REPO_DIR)
    os.execvp("claude", ["claude", *build_claude_args(role, args)])
    return 0


def launch_print(args: argparse.Namespace) -> int:
    """打印可直接复制执行的启动命令。

    @param args 命令行参数对象。
    @return 退出码 0。
    """
    roles = target_roles(args)
    if args.legacy_5pane:
        print(f"# Flower Loop 旧版五窗启动命令（工作目录: {REPO_DIR}）")
        print("# 提示：已自动通过 -n 设置五窗会话名，无需手动执行 /rename\n")
    else:
        print(f"# Flower Loop v2 单主控启动命令（工作目录: {REPO_DIR}）")
        print("# 提示：仅需 1 个主控窗口；4 个具名子 Agent（.claude/agents/agent-*.md）由主控内部并行调度并继承模型\n")
    for role in roles:
        print(f"# --- agent-{role} (model={resolve_role_model(role, args)}) ---")
        print(build_shell_command(role, args))
        print()
    return 0


def launch_tmux(args: argparse.Namespace) -> int:
    """在 tmux 中创建单主控（或旧版五窗）协同会话。

    @param args 命令行参数对象。
    @return 成功返回 0，环境不满足返回 1。
    """
    if shutil.which("tmux") is None:
        print("未安装 tmux，请改用 --mode single / --mode wt / --mode print", file=sys.stderr)
        return 1
    check = subprocess.run(
        ["tmux", "has-session", "-t", args.tmux_session],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode == 0:
        print(f"tmux 会话 {args.tmux_session} 已存在，请先 attach 或指定 --tmux-session", file=sys.stderr)
        return 1

    roles = target_roles(args)
    for idx, role in enumerate(roles):
        win_name = f"agent-{role}"
        shell_cmd = build_shell_command(role, args)
        if idx == 0:
            subprocess.run(
                ["tmux", "new-session", "-d", "-s", args.tmux_session, "-n", win_name, "-c", str(REPO_DIR), "bash", "-lc", shell_cmd],
                check=True,
            )
        else:
            subprocess.run(
                ["tmux", "new-window", "-t", args.tmux_session, "-n", win_name, "-c", str(REPO_DIR), "bash", "-lc", shell_cmd],
                check=True,
            )
    subprocess.run(["tmux", "select-window", "-t", f"{args.tmux_session}:agent-flower"], check=True)
    print(f"已创建 tmux 会话 {args.tmux_session}（{len(roles)} 窗口），执行: tmux attach -t {args.tmux_session}")
    return 0


def launch_wt(args: argparse.Namespace) -> int:
    """在 Windows Terminal 中打开单主控（或旧版五窗）WSL 标签页。

    @param args 命令行参数对象。
    @return 成功返回 0，未检测到 wt.exe 返回 1。
    """
    wt_bin = shutil.which("wt.exe")
    if wt_bin is None:
        print("未检测到 wt.exe（Windows Terminal），请改用 --mode single / --mode tmux / --mode print", file=sys.stderr)
        return 1
    distro = os.environ.get("WSL_DISTRO_NAME", "").strip()
    roles = target_roles(args)
    wt_args: list[str] = [wt_bin]
    for idx, role in enumerate(roles):
        if idx > 0:
            wt_args.append(";")
        wt_args.extend(["new-tab", "--title", f"agent-{role}"])
        if distro:
            wt_args.extend(["wsl.exe", "-d", distro, "--", "bash", "-lc", build_shell_command(role, args)])
        else:
            wt_args.extend(["wsl.exe", "--", "bash", "-lc", build_shell_command(role, args)])
    # 独立分离句柄与会话，避免父进程因继承 Windows Terminal 管道而阻塞超时。
    subprocess.Popen(
        wt_args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    mode_label = "旧版 5 窗" if args.legacy_5pane else "v2 单主控"
    print(f"已在 Windows Terminal 拉起 Flower Loop {mode_label}标签页（模型: {resolve_role_model('flower', args)}）")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。

    @param argv 可选参数列表，默认取 sys.argv[1:]。
    @return 解析后的参数对象。
    """
    parser = argparse.ArgumentParser(description="Flower Loop v2（单主控 + 具名子 Agent）一键拉起脚本")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"默认模型（默认: {DEFAULT_MODEL}）")
    parser.add_argument("--flower-model", help="单独指定 agent-flower 模型")
    parser.add_argument("--cc-model", help="旧版五窗模式下单独指定 agent-cc 模型")
    parser.add_argument("--cc-find-model", help="旧版五窗模式下单独指定 agent-cc-find 模型")
    parser.add_argument("--agy-model", help="旧版五窗模式下单独指定 agent-agy 模型")
    parser.add_argument("--agy-find-model", help="旧版五窗模式下单独指定 agent-agy-find 模型")
    parser.add_argument("--permission-mode", default="auto", help="Claude 权限模式（默认: auto）")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"), help="推理强度")
    parser.add_argument("--role", choices=ROLES, help="在当前终端直接启动指定单个角色")
    parser.add_argument(
        "--mode",
        choices=("print", "single", "tmux", "wt"),
        default="print",
        help="启动方式：print（仅打印）/ single（当前终端直启主控）/ tmux / wt（默认: print）",
    )
    parser.add_argument("--legacy-5pane", action="store_true", help="退回旧版 5 个独立窗口拉起模式")
    parser.add_argument("--tmux-session", default="flower-loop", help="tmux 会话名（默认: flower-loop）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """脚本主入口。

    @param argv 可选参数列表。
    @return 退出码。
    """
    args = parse_args(argv)
    if args.role:
        return launch_single(args.role, args)
    if args.mode == "single":
        if args.legacy_5pane:
            print("--mode single 仅用于单主控直启，旧版五窗请改用 --mode wt / tmux / print", file=sys.stderr)
            return 1
        return launch_single("flower", args)
    dispatch = {"print": launch_print, "tmux": launch_tmux, "wt": launch_wt}
    return dispatch[args.mode](args)


if __name__ == "__main__":
    raise SystemExit(main())
