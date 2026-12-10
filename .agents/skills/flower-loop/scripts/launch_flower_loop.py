#!/usr/bin/env python3
"""Flower Loop（花环五窗协同闭环）一键拉起脚本（纯标准库）。

支持统一指定或按角色单独覆盖模型（默认 gemini-4-neon[1m]），
启动时自动通过 `-n` 设置五窗会话名（免手动 /rename），支持 print / tmux / wt 及单角色直启。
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
    cmd.append(f"/flower-loop {role}")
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
    """打印五窗可直接复制执行的启动命令。

    @param args 命令行参数对象。
    @return 退出码 0。
    """
    print(f"# Flower Loop 五窗启动命令（工作目录: {REPO_DIR}）")
    print("# 提示：已自动通过 -n 设置会话名，无需手动执行 /rename\n")
    for role in ROLES:
        print(f"# --- agent-{role} (model={resolve_role_model(role, args)}) ---")
        print(build_shell_command(role, args))
        print()
    return 0


def launch_tmux(args: argparse.Namespace) -> int:
    """在 tmux 中一次性创建五窗协同会话。

    @param args 命令行参数对象。
    @return 成功返回 0，环境不满足返回 1。
    """
    if shutil.which("tmux") is None:
        print("未安装 tmux，请改用 --mode wt 或 --mode print", file=sys.stderr)
        return 1
    check = subprocess.run(
        ["tmux", "has-session", "-t", args.tmux_session],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode == 0:
        print(f"tmux 会话 {args.tmux_session} 已存在，请先 attach 或指定 --tmux-session", file=sys.stderr)
        return 1

    for idx, role in enumerate(ROLES):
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
    print(f"已创建 tmux 会话 {args.tmux_session}（5 窗口），执行: tmux attach -t {args.tmux_session}")
    return 0


def launch_wt(args: argparse.Namespace) -> int:
    """在 Windows Terminal 中一键打开 5 个带角色标题的 WSL 标签页。

    @param args 命令行参数对象。
    @return 成功返回 0，未检测到 wt.exe 返回 1。
    """
    wt_bin = shutil.which("wt.exe")
    if wt_bin is None:
        print("未检测到 wt.exe（Windows Terminal），请改用 --mode tmux 或 --mode print", file=sys.stderr)
        return 1
    distro = os.environ.get("WSL_DISTRO_NAME", "").strip()
    wt_args: list[str] = [wt_bin]
    for idx, role in enumerate(ROLES):
        if idx > 0:
            wt_args.append(";")
        wt_args.extend(["new-tab", "--title", f"agent-{role}"])
        if distro:
            wt_args.extend(["wsl.exe", "-d", distro, "--", "bash", "-lc", build_shell_command(role, args)])
        else:
            wt_args.extend(["wsl.exe", "--", "bash", "-lc", build_shell_command(role, args)])
    subprocess.Popen(
        wt_args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    print(f"已在 Windows Terminal 拉起 5 个 Flower Loop 标签页（默认模型: {args.model}）")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。

    @param argv 可选参数列表，默认取 sys.argv[1:]。
    @return 解析后的参数对象。
    """
    parser = argparse.ArgumentParser(description="Flower Loop 五窗协同闭环一键拉起脚本")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"五窗统一模型（默认: {DEFAULT_MODEL}）")
    parser.add_argument("--flower-model", help="单独指定 agent-flower 模型")
    parser.add_argument("--cc-model", help="单独指定 agent-cc 模型")
    parser.add_argument("--cc-find-model", help="单独指定 agent-cc-find 模型")
    parser.add_argument("--agy-model", help="单独指定 agent-agy 模型")
    parser.add_argument("--agy-find-model", help="单独指定 agent-agy-find 模型")
    parser.add_argument("--permission-mode", default="auto", help="Claude 权限模式（默认: auto）")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"), help="推理强度")
    parser.add_argument("--role", choices=ROLES, help="在当前终端直接启动单个角色")
    parser.add_argument("--mode", choices=("print", "tmux", "wt"), default="print", help="全五窗启动方式（默认: print）")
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
    dispatch = {"print": launch_print, "tmux": launch_tmux, "wt": launch_wt}
    return dispatch[args.mode](args)


if __name__ == "__main__":
    raise SystemExit(main())
