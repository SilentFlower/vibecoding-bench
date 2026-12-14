#!/usr/bin/env python3
"""从终端启动一个 Codex 主会话，由 Flower 技能在会话内调度四个子角色。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

ROLES = ("flower", "patrol", "cc-find", "agy-find", "cc", "agy")
REPO_DIR = Path(__file__).resolve().parents[4]


def build_codex_command(args: argparse.Namespace) -> list[str]:
    """组装直接传给 Codex 的命令。@param args 启动参数。@return 单个主会话的参数列表。"""
    command = ["codex", "--cd", str(REPO_DIR)]
    if args.model:
        command.extend(["--model", args.model])
    if args.effort:
        command.extend(["--config", "model_reasoning_effort=" + json.dumps(args.effort, ensure_ascii=False)])
    # 技能名中的美元符号和用户描述都属于同一条提示，不能交给 shell 展开。
    command.append(f"$flower-loop {args.role} {args.request}".rstrip())
    return command


def launch_tmux(command: list[str], session: str) -> int:
    """在独立 tmux 会话启动主控。@param command 主控命令。@param session 会话名。@return 退出码。"""
    # 由 tmux 原子创建会话，已有同名会话时沿用其错误并保留原进程。
    result = subprocess.run([
        "tmux", "new-session", "-d", "-s", session, "-n", "agent-flower",
        "-c", str(REPO_DIR), "exec " + shlex.join(command),
    ], check=False)
    if result.returncode == 0:
        print(f"已创建主控窗口，使用 {shlex.join(['tmux', 'attach', '-t', session])} 进入。")
    return result.returncode


def launch_wt(command: list[str]) -> int:
    """从 WSL 打开 Windows Terminal 主控标签页。@param command 主控命令。@return 退出码。"""
    distro = os.environ.get("WSL_DISTRO_NAME")
    terminal = shutil.which("wt.exe")
    if not distro or not terminal:
        print("此方式需要 WSL 和 Windows Terminal，可使用 --mode single。", file=sys.stderr)
        return 1

    # 固定当前发行版，避免在另一套默认 WSL 环境里加载项目和用户配置。
    subprocess.Popen(
        [terminal, "new-tab", "--title", "agent-flower", "wsl.exe", "-d", distro,
         "--", "bash", "-lc", "exec " + shlex.join(command)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print("已向 Windows Terminal 提交主控启动命令。")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """读取启动选项。@param argv 命令行参数，省略时读取进程参数。@return 解析结果。"""
    parser = argparse.ArgumentParser(
        description="启动 Codex Flower 团队，默认仅打印命令。在主控中输入 /subagents 查看进度。",
        epilog="Claude 五窗和权限参数请使用 .claude/skills/flower-loop/scripts/launch_flower_loop.py。",
    )
    parser.add_argument("--mode", choices=("print", "single", "tmux", "wt"), default="print",
                        help="打印命令、当前终端、tmux 或 Windows Terminal")
    parser.add_argument("--role", choices=ROLES, default="flower", help="主控分工范围，patrol 为只读巡检")
    parser.add_argument("--request", default="", help="附加本次任务的脱敏描述")
    parser.add_argument("--model", "--flower-model", help="指定主控模型，默认沿用 Codex 设置")
    parser.add_argument("--effort", help="指定主控模型支持的推理强度，默认沿用 Codex 设置")
    parser.add_argument("--tmux-session", default="flower-loop", help="tmux 会话名")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """选择单主控入口。@param argv 命令行参数。@return 退出码。"""
    args = parse_args(argv)
    command = build_codex_command(args)
    if args.mode == "print":
        print(shlex.join(command))
        return 0
    try:
        if args.mode == "tmux":
            return launch_tmux(command, args.tmux_session)
        if args.mode == "wt":
            return launch_wt(command)
        os.execvp(command[0], command)
    except OSError as error:
        print(f"主控启动失败，请检查启动命令和环境。{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
