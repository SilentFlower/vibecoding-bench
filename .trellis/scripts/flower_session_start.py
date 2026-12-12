#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""复用 Trellis 原生 SessionStart，将启动上下文分成三个独立输出。"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


PARTS = ("state", "rules", "stages")
HOOKS = (".codex/hooks/session-start.py", ".claude/hooks/session-start.py")
MAX_PART_CHARS = 8000
MAINTENANCE_MESSAGE_MAX_CHARS = 600
MAINTENANCE_DIAGNOSTIC_RELATIVE = ".trellis/.runtime/task-maintenance-hook.json"
WORKFLOW_BLOCK = re.compile(r"<trellis-workflow>\n(.*?)\n</trellis-workflow>\n*", re.DOTALL)
ASTRA_MODEL = "gpt-6-astra"
SOL_MODEL = "gpt-6-sol"
SOL_6_1_MODEL = "gpt-6.1-sol"
GPT_MODEL = re.compile(r"gpt-[A-Za-z0-9][A-Za-z0-9._-]*")
MODEL_HINT_MAX_BYTES = 2048
WORKFLOW_STATE_REFRESH_ARG = "--trellis-session-start-refresh"
CODE_DESIGN_HINT = """<trellis-code-design>
Prefer simple, clear code for confirmed needs (KISS, YAGNI). Apply SOLID and DRY when they reduce complexity or duplicated business knowledge; favor clarity if these principles conflict. Reuse project patterns. Avoid premature abstractions, extra layers, excessive splitting, and speculative config or dependencies. Preserve behavior, compatibility, required verification, workflows, review gates, and templates.
</trellis-code-design>"""
CODEX_USER_INTERACTION_HINT = """<trellis-codex-user-interaction>
Ask via synchronous request_user_input when tool instructions and schema allow. Otherwise ask in final and wait.
Do not call request_user_input_async, send_user_message_async or equivalents. Use commentary for progress and final for results.
Preserve review and approval gates. Never switch modes to unlock tools or infer consent from silence.
</trellis-codex-user-interaction>"""
CONFIRMATION_HINT = """<trellis-confirmation>
Before final Brief/Check-All/Push output, follow .trellis/scripts/confirmation.md: resolve --entry, attempt eligible prepare, background wait, full display, end turn. Manual fallback needs an exclusion or actual failure reason. Generic commit intent does not approve a later plan. Execute only on valid human/runner authorization or policy_timeout claim plus started receipt. Human decisions and host approvals stay manual.
</trellis-confirmation>"""
MODEL_WORKFLOW_HINT_BODY = """Applies only to active {model}. Keep free-form replies brief.
- Read required references in full. Before acting or replying, check the actual command, diff or response against scope, exact text, format and evidence.
- Fill the applicable template once. Copy the returned display verbatim on success. On failure reread and copy the prepared body verbatim. Change only the footer to manual confirmation with the actual reason.
- Planning/work/Git intent is not final-plan approval. Follow the gate owner BEFORE ending the turn: eligible prepare, background wait, full display; exclusions or actual failure use manual confirmation. Execute only on a verified user reply, valid runner authorization, or policy_timeout claim AND started receipt. Silence/display are not approval; unresolved decisions and host approvals stay manual.
- Verify records/artifacts before claiming read, checked or complete. Reading is not compliance. On correction, inspect rules/evidence, state gaps, never invent causes.
- Code: no speculative guards/caps or silent fallbacks. Justify new/inherited checks, fallbacks and timeouts by requirements, concrete evidence, measured resource budgets or dependency contracts; keep scope minimal. Prefer streaming/batching and progress-aware waits over larger caps.
- Validate relevant inputs at trust/use boundaries; tolerate irrelevant metadata by contract. Surface errors and actionable recovery. Test valid large/long-running, version and recovery paths across related entry points alongside rejection. Preserve identity, authorization, integrity and single execution."""
ASTRA_WORKFLOW_HINT = (f'<trellis-astra-workflow-hint model="{ASTRA_MODEL}" version="1">\n'
                       f'{MODEL_WORKFLOW_HINT_BODY.format(model=ASTRA_MODEL)}\n'
                       '</trellis-astra-workflow-hint>')
SOL_WORKFLOW_HINT = (f'<trellis-sol-workflow-hint model="{SOL_MODEL}" version="1">\n'
                     f'{MODEL_WORKFLOW_HINT_BODY.format(model=SOL_MODEL)}\n'
                     '</trellis-sol-workflow-hint>')
SOL_6_1_WORKFLOW_HINT = (f'<trellis-sol-6-1-workflow-hint model="{SOL_6_1_MODEL}" version="1">\n'
                         f'{MODEL_WORKFLOW_HINT_BODY.format(model=SOL_6_1_MODEL)}\n'
                         '</trellis-sol-6-1-workflow-hint>')


def _model_workflow_hint(root: Path, config_key: str, hint: str, label: str) -> str:
    """读取指定模型的项目开关，返回该模型提示或空串。

    @param root: 当前部署项目根目录。
    @param config_key: codex 配置下的模型开关键。
    @param hint: 对应模型的完整提示块。
    @param label: 用于诊断的模型名称。
    @return: 完整提示块；显式关闭时为空串，非法配置或超预算时抛出异常。
    """
    scripts_dir = str(root / ".trellis" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from common.trellis_config import read_trellis_config

    config = read_trellis_config(root)
    codex = config.get("codex", {})
    if not isinstance(codex, dict):
        raise ValueError("codex 配置必须为映射")
    # 总开关优先；旧型号继续尊重独立开关，避免升级后重新开启用户关闭的提示。
    for key in dict.fromkeys(("gpt_workflow_hint", config_key)):
        enabled = codex.get(key, True)
        # 上游无依赖 YAML 读取器返回字符串，不能把字符串 false 当作真值。
        if isinstance(enabled, str) and enabled.lower() in ("true", "false"):
            enabled = enabled.lower() == "true"
        if not isinstance(enabled, bool):
            raise ValueError(f"codex.{key} 必须为 true 或 false")
        if not enabled:
            return ""
    if len(hint.encode("utf-8")) > MODEL_HINT_MAX_BYTES:
        raise ValueError(f"{label} 工作流提示超过 2048 字节预算")
    return hint


def _astra_workflow_hint(root: Path) -> str:
    """读取 Astra 独立开关并返回提示。

    @param root: 当前部署项目根目录。
    @return: Astra 提示块；关闭时为空串。
    """
    return _model_workflow_hint(root, "astra_workflow_hint", ASTRA_WORKFLOW_HINT, "Astra")


def _sol_workflow_hint(root: Path) -> str:
    """读取 Sol 独立开关并返回提示。

    @param root: 当前部署项目根目录。
    @return: Sol 提示块；关闭时为空串。
    """
    return _model_workflow_hint(root, "sol_workflow_hint", SOL_WORKFLOW_HINT, "Sol")


def _sol_6_1_workflow_hint(root: Path) -> str:
    """读取 Sol 6.1 独立开关并返回提示。

    @param root: 当前部署项目根目录。
    @return: Sol 6.1 提示块；关闭时为空串。
    """
    return _model_workflow_hint(root, "sol_6_1_workflow_hint", SOL_6_1_WORKFLOW_HINT, "Sol 6.1")


def _gpt_workflow_hint(root: Path, model: str) -> str:
    """为已校验的 GPT 模型生成对应工作流提示。

    @param root: 当前部署项目根目录。
    @param model: 已通过 GPT_MODEL 完整匹配的事件模型名称。
    @return: 完整提示块；总开关关闭时为空串。
    """
    hint = (f'<trellis-gpt-workflow-hint model="{model}" version="1">\n'
            f'{MODEL_WORKFLOW_HINT_BODY.format(model=model)}\n'
            '</trellis-gpt-workflow-hint>')
    return _model_workflow_hint(root, "gpt_workflow_hint", hint, "GPT")


def split_workflow(summary: str) -> dict[str, str]:
    """按完整章节拆分工作流，保持原文和顺序。

    @param summary: 原生 hook 生成的工作流摘要。
    @return: rules 与 stages 的无损分段。
    """
    boundary = re.search(r"^### Planning Artifacts\s*$", summary, re.MULTILINE)
    if boundary is None:
        # 不能猜测新模板的边界，否则可能静默遗漏未知的工作流规则。
        raise ValueError("工作流摘要缺少 Planning Artifacts 分段边界")
    return {"rules": summary[:boundary.start()], "stages": summary[boundary.start():]}


def _load_hook(root: Path, hook: str):
    """加载已部署的原生 hook，避免复制平台状态与会话绑定逻辑。"""
    path = root / hook
    spec = spec_from_file_location("flower_native_session_start", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"无法加载原生 hook：{hook}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PROJECT_DIR_ENV_VARS = (
    "CLAUDE_PROJECT_DIR",
    "CODEX_PROJECT_DIR",
    "CURSOR_PROJECT_DIR",
    "GEMINI_PROJECT_DIR",
    "QODER_PROJECT_DIR",
    "CODEBUDDY_PROJECT_DIR",
    "TRAE_PROJECT_DIR",
    "FACTORY_PROJECT_DIR",
    "KIRO_PROJECT_DIR",
    "COPILOT_PROJECT_DIR",
    "ZCODE_PROJECT_DIR",
)


def _nearest_git_root(start: Path) -> Path | None:
    """向上查找最近的 Git worktree 或仓库根目录。

    @param start: 起始目录或文件路径。
    @return: 最近的 Git 根目录；未处于 Git 仓库中时返回 None。
    """
    current = start.parent if start.is_file() else start
    while True:
        if (current / ".git").exists() or (current / ".git").is_symlink():
            return current
        if current == current.parent:
            return None
        current = current.parent


def _resolve_session_root(script_root: Path, hook_input: dict) -> Path:
    """解析本次 SessionStart 的有效项目根；切入其他 worktree 时优先跟随 cwd。

    @param script_root: 当前脚本所在项目根。
    @param hook_input: 宿主传入事件 JSON。
    @return: 有效项目根目录。
    """
    raw_cwd = hook_input.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd:
        cwd_git_root = _nearest_git_root(Path(raw_cwd).resolve())
        if cwd_git_root is not None and _nearest_git_root(script_root) != cwd_git_root:
            return cwd_git_root
    return script_root


def _child_hook_env(root: Path) -> dict[str, str]:
    """构造子进程环境变量，将已存在的 *_PROJECT_DIR 同步到当前有效项目根。

    @param root: 当前有效项目根目录。
    @return: 供下游 Hook 与维护脚本使用的环境变量副本。
    """
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"
    root_text = str(root)
    for name in _PROJECT_DIR_ENV_VARS:
        if environment.get(name):
            environment[name] = root_text
    return environment


def _run_native_hook(root: Path, hook: str, hook_input: dict) -> dict | None:
    """在独立解释器中执行原生 hook，保留真实标准流边界。

    @param root: 当前部署项目根目录。
    @param hook: 已验证的原生平台 hook 相对路径。
    @param hook_input: 宿主传入并已规范化 cwd 的事件 JSON。
    @return: 原生标准 SessionStart 输出；原生 hook 跳过时返回 None。
    """
    environment = _child_hook_env(root)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(root / hook)],
        cwd=root,
        env=environment,
        input=json.dumps(hook_input, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        check=False,
    )
    stderr = result.stderr.decode("utf-8", errors="replace")
    if stderr:
        # 原生诊断属于真实 Hook 证据，不能因包装器捕获输出而被吞掉。
        sys.stderr.write(stderr)
        sys.stderr.flush()
    if result.returncode != 0:
        raise ValueError(f"原生 hook 退出码 {result.returncode}")
    stdout = result.stdout.decode("utf-8-sig")
    if not stdout.strip():
        return None
    output = json.loads(stdout)
    if not isinstance(output, dict):
        raise ValueError("原生 hook 输出必须为 JSON 对象")
    return output


def _run_workflow_state_refresh(root: Path, hook: str, hook_input: dict) -> str:
    """在独立解释器中刷新当前完整 workflow-state 与会话基线。

    @param root: 当前部署项目根目录。
    @param hook: 已验证的原生平台 SessionStart hook 相对路径。
    @param hook_input: 宿主传入并已规范化 cwd 的事件 JSON。
    @return: workflow-state Hook 返回的完整 additionalContext。
    """
    workflow_hook = hook.replace("session-start.py", "inject-workflow-state.py")
    environment = _child_hook_env(root)
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(root / workflow_hook),
            WORKFLOW_STATE_REFRESH_ARG,
        ],
        cwd=root,
        env=environment,
        input=json.dumps(hook_input, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        check=False,
    )
    stderr = result.stderr.decode("utf-8", errors="replace")
    if stderr:
        sys.stderr.write(stderr)
        sys.stderr.flush()
    if result.returncode != 0:
        raise ValueError(f"workflow-state hook 退出码 {result.returncode}")
    stdout = result.stdout.decode("utf-8-sig")
    if not stdout.strip():
        raise ValueError("workflow-state hook 未返回刷新内容")
    output = json.loads(stdout)
    if not isinstance(output, dict):
        raise ValueError("workflow-state hook 输出必须为 JSON 对象")
    hook_output = output.get("hookSpecificOutput")
    context = hook_output.get("additionalContext") if isinstance(hook_output, dict) else None
    if not isinstance(context, str) or not context:
        raise ValueError("workflow-state hook 缺少 additionalContext")
    return context


def _maintenance_diagnostic(root: Path, message: str, stdout: str = "", stderr: str = "") -> str:
    """保存最后一次完整诊断，并返回有长度上限的单行提示。

    @param root: 当前部署项目根目录。
    @param message: 面向用户的错误或警告。
    @param stdout: maintenance 子进程的完整标准输出。
    @param stderr: maintenance 子进程的完整错误输出。
    @return: 不超过提示预算的摘要，包含诊断位置或保存失败说明。
    """
    diagnostic = root / MAINTENANCE_DIAGNOSTIC_RELATIVE
    temporary = None
    try:
        diagnostic.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".maintenance-", dir=str(diagnostic.parent))
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"message": message, "stdout": stdout, "stderr": stderr}, handle, ensure_ascii=False)
        os.replace(temporary, str(diagnostic))
        suffix = f"；完整诊断：{MAINTENANCE_DIAGNOSTIC_RELATIVE}"
    except OSError:
        suffix = "；完整诊断保存失败"
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    # 原始输出只落盘；systemMessage 和 stderr 都不能再次回显整份文件列表。
    summary = " ".join(message.splitlines())
    budget = MAINTENANCE_MESSAGE_MAX_CHARS - len(suffix)
    if len(summary) > budget:
        summary = summary[:budget - 1] + "…"
    return summary + suffix


def _run_task_maintenance(root: Path) -> str:
    """运行旧任务收敛与三天物理 GC，并返回紧凑诊断。

    @param root: 当前部署项目根目录。
    @return: 有实际动作、延后或错误时的短消息；无动作时为空串。
    """
    script = root / ".trellis/scripts/task_lifecycle.py"
    if not script.is_file():
        return ""
    environment = _child_hook_env(root)
    try:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(script), "session-start", "--before", "3d", "--json"],
            cwd=root,
            env=environment,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        return _maintenance_diagnostic(root, f"task maintenance 无法启动：{error}", stderr=str(error))
    stderr = result.stderr.decode("utf-8", errors="replace")
    stdout = result.stdout.decode("utf-8-sig")
    if result.returncode != 0:
        return _maintenance_diagnostic(
            root, f"task maintenance 失败（退出码 {result.returncode}）：{stderr or stdout}", stdout, stderr,
        )
    if not stdout.strip():
        if stderr:
            return _maintenance_diagnostic(root, "task maintenance：子进程有诊断输出", stdout, stderr)
        return ""
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as error:
        return _maintenance_diagnostic(root, f"task maintenance 输出损坏：{error}", stdout, stderr)
    if not isinstance(payload, dict):
        return _maintenance_diagnostic(root, "task maintenance 输出必须为 JSON 对象", stdout, stderr)
    if payload.get("status") == "busy":
        if stderr:
            return _maintenance_diagnostic(root, "task maintenance：子进程有诊断输出", stdout, stderr)
        return ""
    reconciliation = payload.get("reconciliation") if isinstance(payload.get("reconciliation"), dict) else {}
    gc_result = payload.get("gc") if isinstance(payload.get("gc"), dict) else {}
    messages = []
    migrated = reconciliation.get("migrated") if isinstance(reconciliation.get("migrated"), list) else []
    moved = gc_result.get("moved") if isinstance(gc_result.get("moved"), list) else []
    deferred = [
        *(
            reconciliation.get("deferred")
            if isinstance(reconciliation.get("deferred"), list)
            else []
        ),
        *(gc_result.get("deferred") if isinstance(gc_result.get("deferred"), list) else []),
    ]
    if migrated:
        messages.append(f"收敛旧任务 {len(migrated)} 个")
    if moved:
        messages.append(f"物理 GC {len(moved)} 个")
    if deferred:
        reasons = sorted({str(item.get("reason") or "unknown") for item in deferred if isinstance(item, dict)})
        messages.append(f"延后 {len(deferred)} 项（{', '.join(reasons[:4])}）")
    for item in (reconciliation, gc_result):
        if item.get("error"):
            messages.append(str(item["error"]))
    message = "task maintenance：" + "；".join(messages) if messages else ""
    if stderr or any(item.get("error") for item in (reconciliation, gc_result)) or len(message) > MAINTENANCE_MESSAGE_MAX_CHARS:
        return _maintenance_diagnostic(root, message or "task maintenance：子进程有诊断输出", stdout, stderr)
    if payload.get("status") == "error":
        return _maintenance_diagnostic(root, f"task maintenance 失败：{payload.get('message') or payload.get('reason')}", stdout, stderr)
    return message


def render_part(root: Path, hook: str, part: str, hook_input: dict) -> dict | None:
    """生成指定分段，只有 state 执行原生主入口的副作用。

    @param root: 目标项目根目录。
    @param hook: 已验证的原生平台 hook 相对路径。
    @param part: state、rules 或 stages。
    @param hook_input: 宿主传入的事件 JSON。
    @return: 标准 SessionStart 输出；原生 hook 禁用时返回 None。
    """
    if hook not in HOOKS or part not in PARTS:
        raise ValueError("不支持的 SessionStart hook 或分段")
    source = hook_input.get("source")
    if source == "resume" and part != "state":
        return None
    if part == "state":
        maintenance_message = ""
        if source in ("startup", "resume"):
            maintenance_message = _run_task_maintenance(root)
        if source == "resume":
            if _load_hook(root, hook).should_skip_injection():
                return None
            result = {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": CONFIRMATION_HINT,
                },
            }
            if maintenance_message:
                result["systemMessage"] = maintenance_message
            return result
        result = _run_native_hook(root, hook, hook_input)
        if result is None:
            return None
        if maintenance_message:
            result["systemMessage"] = "\n".join(
                filter(None, [result.get("systemMessage"), maintenance_message])
            )
        context = result["hookSpecificOutput"]["additionalContext"]
        if len(WORKFLOW_BLOCK.findall(context)) != 1:
            raise ValueError("原生启动输出必须包含且仅包含一个 trellis-workflow 块")
        context = WORKFLOW_BLOCK.sub("", context)
        # Claude 原生文件同时兼容其他平台；这里仅输出当前宿主的标准通道。
        result.pop("additional_context", None)
        system_lines = str(result.get("systemMessage") or "").splitlines()
        if system_lines and re.fullmatch(r"Trellis context injected \(\d+ chars\)", system_lines[0]):
            # 原计数对应拆分前的全文；仅删除该行，保留 maintenance 与其他原生诊断。
            remaining = "\n".join(system_lines[1:]).strip()
            if remaining:
                result["systemMessage"] = remaining
            else:
                result.pop("systemMessage", None)
        try:
            workflow_state = _run_workflow_state_refresh(root, hook, hook_input)
            # 归属标记留在源文件中；注入时仅省略这些整行注释，避免压缩规则措辞。
            workflow_state = re.sub(
                r"^<!-- (?:BEGIN|END) skill-garden patch [^<>\r\n]+ -->(?:\r?\n|$)",
                "",
                workflow_state,
                flags=re.MULTILINE,
            )
            separator = "" if not context or context.endswith("\n") else "\n"
            context = f"{context}{separator}{workflow_state}"
        except Exception as error:
            # 条件注入是可恢复优化；失败时保留原生状态，让下一次用户输入完整降级恢复。
            message = f"workflow-state 基线未刷新：{error}"
            result["systemMessage"] = "\n".join(filter(None, [result.get("systemMessage"), message]))
            print(message, file=sys.stderr)
        if source in ("startup", "clear", "compact"):
            context = f"{context}\n{CODE_DESIGN_HINT}\n{CONFIRMATION_HINT}"
        if hook == HOOKS[0] and source in ("startup", "clear", "compact"):
            # 交互方式属于 Codex 平台规则，不能因模型切换或关闭模型提示而消失。
            context = f"{context}\n{CODEX_USER_INTERACTION_HINT}"
            model = hook_input.get("model")
            hint_builder = None
            label = ""
            if model == ASTRA_MODEL:
                hint_builder, label = _astra_workflow_hint, "Astra"
            elif model == SOL_MODEL:
                hint_builder, label = _sol_workflow_hint, "Sol"
            elif model == SOL_6_1_MODEL:
                hint_builder, label = _sol_6_1_workflow_hint, "Sol 6.1"
            elif isinstance(model, str) and GPT_MODEL.fullmatch(model):
                label = "GPT"
            if label:
                try:
                    hint = hint_builder(root) if hint_builder is not None else _gpt_workflow_hint(root, model)
                    if hint:
                        context = f"{context}\n{hint}"
                except Exception as error:
                    # 提示是可选增强；失败不能吞掉已成功生成的原生启动上下文。
                    message = f"{label} 工作流提示未注入：{error}"
                    result["systemMessage"] = "\n".join(filter(None, [result.get("systemMessage"), message]))
                    print(message, file=sys.stderr)
    else:
        module = _load_hook(root, hook)
        if module.should_skip_injection():
            return None
        builder = module._build_workflow_toc if hook == HOOKS[0] else module._build_workflow_overview
        platform = "codex" if hook == HOOKS[0] else "claude"
        context = split_workflow(builder(root / ".trellis/workflow.md", platform))[part]
        result = {"hookSpecificOutput": {"hookEventName": "SessionStart"}}

    context = f'<trellis-session-part name="{part}">\n{context}\n</trellis-session-part>'
    result["hookSpecificOutput"]["additionalContext"] = context
    if len(context) > MAX_PART_CHARS:
        # 保留正文供宿主落盘补读，不能为了满足预算再次静默截断规则。
        message = (
            f"Trellis {part} 注入为 {len(context)} 字符，超过 {MAX_PART_CHARS} 字符预算；"
            "请检查分段大小，并补读宿主保存的全文及 .trellis/workflow.md。"
        )
        result["systemMessage"] = "\n".join(filter(None, [result.get("systemMessage"), message]))
    return result


def main() -> int:
    """读取事件并输出一个分段，异常以可见诊断交付。

    @return: 成功或已输出诊断时为 0。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hook", required=True, choices=HOOKS)
    parser.add_argument("--part", required=True, choices=PARTS)
    args = parser.parse_args()
    if os.environ.get("TRELLIS_HOOKS") == "0" or os.environ.get("TRELLIS_DISABLE_HOOKS") == "1":
        return 0
    if args.hook == HOOKS[0] and os.environ.get("CODEX_NON_INTERACTIVE") == "1":
        return 0
    try:
        hook_input = json.load(sys.stdin)
        if not isinstance(hook_input, dict):
            raise ValueError("hook 输入必须为 JSON 对象")
        # 默认使用脚本自身位置避免在子目录误切根；若宿主 cwd 已进入另一 Git worktree，则切到目标 worktree。
        script_root = Path(__file__).resolve().parents[2]
        root = _resolve_session_root(script_root, hook_input)
        if root != script_root and (not (root / ".trellis").is_dir() or not (root / args.hook).is_file()):
            # 目标 worktree 尚未安装本地 Trellis 或原生 hook 时静默退出，不串读主仓上下文。
            return 0
        hook_input = {**hook_input, "cwd": str(root)}
        result = render_part(root, args.hook, args.part, hook_input)
    except Exception as error:
        message = f"Trellis SessionStart {args.part} 注入失败：{error}"
        print(message, file=sys.stderr)
        result = {
            "systemMessage": message,
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": (
                    f"<trellis-injection-error part=\"{args.part}\">\n"
                    "Startup context is incomplete. Read .trellis/workflow.md and run "
                    "python3 ./.trellis/scripts/get_context.py before continuing.\n"
                    "</trellis-injection-error>"
                ),
            },
        }
    if result is not None:
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
