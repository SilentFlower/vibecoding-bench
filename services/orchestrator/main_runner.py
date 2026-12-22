"""Runner 单次任务容器编排与执行器模块。"""
from __future__ import annotations

from account_runtime import RuntimeBusy
from account_runtime import atomic_json
from capture_artifacts import capture_context_json
from cli_telemetry_policy import cli_telemetry_environment
from cluster_continue_contract import ContinueTask
from cluster_continue_contract import ContinueWork
from docker.errors import NotFound
from oauth_refresh_probe import OAUTH_REFRESH_SCRIPT
from oauth_refresh_probe import execute_oauth_refresh_probe
from pathlib import Path
from project_iteration import PROJECT_RUN_KINDS
from pydantic import ValidationError
from quota_probe import QUOTA_PROBE_SCRIPT
from topic_library import decode_followup_timing
from topic_library import decode_followups
from topic_library import encode_followups
from typing import Literal
from typing import Optional
import docker
import hashlib
import json
import re
import shutil
import threading
import uuid
from main_runtime_bridge import main_module as _m


# ============== Docker 运行器 ==============
def _execution_workload(run_kind: Optional[str]) -> Optional[Literal["normal", "warmup"]]:
    """将项目迭代接入普通任务策略，不改变旧模式的含义。

    :param run_kind: 已持久化的运行类型。
    :return: 普通／养号策略，抓包等原独立类型返回 None。
    """
    return "warmup" if run_kind == "warmup" else "normal" if run_kind in {"normal", *PROJECT_RUN_KINDS} else None


def _public_quota(account: dict) -> dict:
    """读取页面可用的被动额度，参数为账号，返回不含身份或凭据哈希的摘要。"""
    snapshot = _m().quota_guard.snapshot(account) if _m().quota_guard else {}
    return {key: snapshot.get(key) for key in ("source", "known", "windows", "observed_at", "blocked", "exhausted", "resume_at", "retry_ready", "message", "account_error")}


def _public_quota_policy(account: dict, workload: Literal["normal", "warmup"] = "normal") -> dict:
    """返回页面需要的阈值和被动等待摘要，省略内部身份与许可。

    :param account: 当前账号
    :param workload: 普通任务或养号
    :return: 脱敏策略摘要
    """
    policy = _m().quota_guard.policy_snapshot(account, workload) if _m().quota_guard else {}
    return {key: policy.get(key) for key in (
        "enabled", "limits", "hit", "unknown", "blocked", "resume_at", "message", "refresh_retry_at")}


def _quota_source(run_id: str, attempt: int) -> str:
    """生成 run 的独立执行来源，参数为 run ID/代次，返回来源字符串。"""
    return f"run:{run_id}:{attempt}"


def _quota_control(run_id: str, source: str) -> Path:
    """生成不会被旧执行覆盖的控制目录，返回本地路径。"""
    # 独立于可写 workspace，避免生成项目清理目录或 worker chown 破坏只读控制契约。
    return _m().BENCH_DATA / "quota-controls" / run_id / hashlib.sha256(source.encode()).hexdigest()[:20]


def _read_quota_control(run_id: str, source: str) -> dict | None:
    """只读原本机或节点root额度补证，保持原source与attempt归属。

    :param run_id: 原Run。
    :param source: 原执行来源。
    :return: 原补证；该次未产生控制文件时为None。
    """
    if _m().cluster_continues:
        original = _m().cluster_continues.for_source(run_id, source)
        if original is not None:
            return _m().cluster_continues.quota_control(original)
    if _m().cluster_runner:
        row = _m().cluster_runner.for_run(run_id)
        if row is not None:
            if row['source'] != source:
                return None
            raw = _m().cluster_runner.artifact(run_id, 'quota-control.json')
            return json.loads(raw) if raw is not None else None
    path = _m()._quota_control(run_id, source) / 'pause.json'
    return json.loads(path.read_text()) if path.exists() else None


class Runner:
    """封装 sidecar + worker 的生命周期"""

    def __init__(self) -> None:
        self.client = docker.from_env()

    def _quota_mounts(self, account: dict, run_id: str, source: str, flows: Path, warmup: bool = False) -> tuple[dict, dict, dict]:
        if not _m().quota_guard:
            return {}, {}, {}
        review = bool(_m().account_runtime and _m().account_runtime.reviews.is_review(run_id))
        if review:
            private = _m().account_runtime.reviews.root_for_run(run_id)
            flows = private / 'flows'
            control = private / 'controls' / hashlib.sha256(source.encode()).hexdigest()[:20]
        elif _m().account_runtime:
            flows = _m().account_runtime.execution_flows(account, source, flows)
        if not review:
            control = _m()._quota_control(run_id, source)
        env = _m().quota_guard.prepare(account, source, flows, control, warmup=warmup)
        host_control = _m().HOST_BENCH_DATA / control.relative_to(_m().BENCH_DATA)
        return env, {
            str(_m().HOST_BENCH_DATA / "quota" / str(account["id"])): {"bind": "/quota-account", "mode": "ro"},
            str(host_control): {"bind": "/quota-control", "mode": "rw"},
            str(_m().HOST_BENCH_DATA / "workspaces" / run_id / ".claude-home"): {"bind": "/quota-credentials", "mode": "ro"},
        }, {str(host_control): {"bind": "/quota-control", "mode": "ro"}}

    def cleanup_quota_run(self, run_id: str) -> None:
        """
        严格清理原 run 容器，失败时阻止恢复，避免旧执行继续请求。

        :param run_id: 原 run ID
        :return: None
        """
        if _m().cluster_runner and _m().cluster_runner.for_run(run_id) is not None:
            _m().cluster_runner.cleanup_run(run_id)
            return
        if _m().account_runtime:
            with _m().account_runtime.lock:
                jobs = [job for job in _m().account_runtime.jobs.values() if job.get("run_id") == run_id]
            for job in jobs:
                _m().account_runtime.cleanup(job["token"])
            return
        for name in (f"bench-worker-{run_id}", f"bench-sidecar-{run_id}"):
            try:
                container = self.client.containers.get(name)
            except NotFound:
                continue
            container.remove(force=True)

    def start_run(self, run_id: str, account: dict, task: dict) -> tuple[str, str]:
        """
        启动一次 run 的 sidecar 和 worker。

        :param run_id: runs.id
        :param account: accounts 表行
        :param task: 调度 payload，包含 run 创建时的版本、思考预算和权限模式快照
        :return: `(sidecar_id, worker_id)`
        """
        sidecar_name = f"bench-sidecar-{run_id}"
        worker_name = f"bench-worker-{run_id}"
        acc_name = account["name"]
        # 账号派生指纹:同账号每次 run 拿到一致的 hostname/MAC/LANG/machine-id,
        # TZ 允许显式覆盖；未配置时仍按账号名派生,跨账号保持差异化。
        fp = _m().derive_fingerprint(acc_name)
        tz = _m()._effective_account_timezone(account)

        capture_full_http = bool(task.get("capture_full_http"))
        managed_oauth = account.get("cc2api_account_id") is not None
        claude_code_version = _m()._resolve_run_claude_code_version(
            task.get("claude_code_version")
        )
        claude_effort_level = _m()._resolve_run_claude_effort_level(
            task.get("claude_effort_level")
        )
        permission_mode = _m()._resolve_capture_permission_mode(
            task.get("capture_permission_mode")
        )
        timing = decode_followup_timing(task.get("followup_timing_json"),
            len(decode_followups(task.get("followup_plan_json"))))
        worker_env = cli_telemetry_environment({
            "TASK_PROMPT": task["prompt"],
            "TASK_FOLLOWUP_TIMING_JSON": json.dumps(timing, separators=(",", ":")) if timing else "",
            "TASK_FOLLOWUPS_JSON": encode_followups(decode_followups(task.get("followup_plan_json"))),
            "RUN_ID": run_id,
            "TIMEOUT_SEC": str(task.get("timeout_sec", 1800)),
            "ACC_NAME": acc_name,
            "CLAUDE_CODE_VERSION": claude_code_version,
            "CLAUDE_CODE_EFFORT_LEVEL": claude_effort_level,
            "CLAUDE_PERMISSION_MODE": permission_mode,
            "PROFILE_CLAUDE_CODE_EFFORT_LEVEL": _m().CLAUDE_CODE_EFFORT_LEVEL,
            "CLEAN_WORKSPACE_DEPS": _m().CLEAN_WORKSPACE_DEPS,
            "TIMEOUT_WRAPUP_SEC": str(timing["wrapup_sec"] if timing else _m().TIMEOUT_WRAPUP_SEC),
            "OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC": str(_m().OAUTH_CREDENTIAL_SYNC_INTERVAL_SEC),
            "OAUTH_401_PROFILE_WAIT_SEC": str(_m().OAUTH_401_PROFILE_WAIT_SEC),
            "CLAUDE_API_STALL_WATCHDOG_SEC": str(_m().CLAUDE_API_STALL_WATCHDOG_SEC),
            "CLAUDE_API_STALL_MAX_RECOVERIES": str(_m().CLAUDE_API_STALL_MAX_RECOVERIES),
            "CLAUDE_BUSY_INTERRUPT_GRACE_SEC": str(_m().CLAUDE_BUSY_INTERRUPT_GRACE_SEC),
            "CLAUDE_API_STALL_RECOVERY_PROMPT": _m().CLAUDE_API_STALL_RECOVERY_PROMPT,
            "OAUTH_REFRESH_BUFFER_SEC": str(_m().OAUTH_REFRESH_BUFFER_SEC),
            "TZ": tz,
            "LANG": fp["lang"],
            "LC_ALL": fp["lang"],
        })
        source = _m()._quota_source(run_id, int(task.get("quota_attempt") or 0))
        worker_env.update(QUOTA_SOURCE=source, QUOTA_WARMUP="1" if task.get("warmup") else "0")
        if task.get("resume_session_id"):
            worker_env["RESUME_SESSION_ID"] = task["resume_session_id"]
        if managed_oauth:
            worker_env["CC2API_MANAGED_OAUTH"] = "1"
        model_override = task.get("model_override")
        if isinstance(model_override, str) and model_override:
            # 只给当前 worker 进程传一次性模型覆盖，避免污染账号 profile settings。
            worker_env["CLAUDE_MODEL_OVERRIDE"] = model_override
        elif not capture_full_http and "model_override" not in task:
            # 普通 / 批量 run 复用抓包的 --model 一次性覆盖链路；
            # 抓包 run 留空时必须沿用自身默认模型，不能被页面或环境全局配置带偏。
            worker_env["CLAUDE_MODEL_OVERRIDE"] = _m().effective_runtime_model()

        if _m().cluster_runner and _m().cluster_runner.routes(account):
            try:
                return _m().cluster_runner.start(run_id, account, task, worker_env)
            except ValidationError:
                raise RuntimeBusy('所属节点执行配置需要核对，请查看节点和原任务状态') from None

        # 容器内创建运行目录（docker 会按宿主路径挂载到子容器）
        if not (_m().project_iterations and _m().project_iterations.run_context(run_id)):
            (_m().BENCH_DATA / "workspaces" / run_id).mkdir(parents=True, exist_ok=True)
        if not _m().account_runtime:
            (_m().BENCH_DATA / "workspaces" / run_id / ".claude-home").mkdir(parents=True, exist_ok=True)
        review = bool(_m().account_runtime and _m().account_runtime.reviews.is_review(run_id))
        if not review:
            (_m().BENCH_DATA / "flows" / acc_name / str(task["id"]) / run_id).mkdir(parents=True, exist_ok=True)
        _m().CA_DIR.mkdir(parents=True, exist_ok=True)
        if not review:
            _m()._persist_default_claude_settings(_m().BENCH_DATA / "profiles" / acc_name)
            _m()._persist_default_claude_top_config(_m().BENCH_DATA / "profiles" / acc_name)
            _m()._make_worker_owned(_m().BENCH_DATA / "workspaces" / run_id)

        host_workspace = _m().HOST_BENCH_DATA / "workspaces" / run_id
        host_claude_home = _m().HOST_BENCH_DATA / "workspaces" / run_id / ".claude-home"
        host_flows = _m().HOST_BENCH_DATA / "flows" / acc_name / str(task["id"]) / run_id
        host_profile = _m().HOST_BENCH_DATA / "profiles" / acc_name
        host_ca = _m().HOST_BENCH_DATA / "ca"
        sidecar_env = _m()._sidecar_proxy_env(account)
        sidecar_env.update({
            "DNS_READY_HOST": _m().DNS_READY_HOST,
            # 抓包 run 是诊断模式，必须独立于全局默认值保存完整 flow。
            "SAVE_FULL_FLOWS": "1" if capture_full_http else _m().SAVE_FULL_FLOWS,
        })
        if capture_full_http:
            sidecar_env.update({
                "CAPTURE_FULL_HTTP": "1",
                "CAPTURE_MODE": str(task.get("capture_mode") or "full_http"),
                "CAPTURE_SCOPE": "all",
                "CAPTURE_TARGETS": "anthropic.com,claude.com",
                "CAPTURE_MAX_BODY_BYTES": "0",
            })
        quota_env, quota_sidecar_volumes, quota_worker_volumes = self._quota_mounts(
            account, run_id, source, _m().FLOWS_DIR / acc_name / str(task["id"]) / run_id, warmup=bool(task.get("warmup")))
        sidecar_env.update(quota_env)
        if capture_full_http:
            sidecar_env['CAPTURE_CONTEXT'] = capture_context_json(source, claude_code_version,
                run_id=run_id, version_source=task.get('claude_code_version_source'))
        worker_env.update({key: value for key, value in quota_env.items() if key in ("QUOTA_SOURCE", "QUOTA_SIGNAL_FILE", "QUOTA_WARMUP")})
        if managed_oauth:
            worker_env["CC2API_MANAGED_OAUTH"] = "1"
            for marker_name in (
                ".cc2api-oauth-refresh-request.json",
                ".cc2api-oauth-refresh-result.json",
            ):
                try:
                    (_m().WORKSPACES_DIR / run_id / marker_name).unlink()
                except FileNotFoundError:
                    pass

        if _m().account_runtime:
            return _m().account_runtime.start_run(account, task, run_id, worker_env, sidecar_env)
        sidecar_id: Optional[str] = None
        worker_id: Optional[str] = None
        try:
            # --- sidecar：透明代理 + MITM ---
            # hostname + mac_address 由账号派生,worker 共享其 netns 后出口 MAC 即此值
            sidecar = self.client.containers.run(
                _m().SIDECAR_IMAGE,
                name=sidecar_name,
                hostname=fp["hostname"],
                mac_address=fp["mac"],
                detach=True,
                auto_remove=False,
                cap_add=["NET_ADMIN"],
                devices=["/dev/net/tun:/dev/net/tun"],
                volumes={
                    str(host_flows): {"bind": "/flows", "mode": "rw"},
                    str(host_ca): {"bind": "/ca", "mode": "rw"},
                    **quota_sidecar_volumes,
                },
                environment=sidecar_env,
            )
            sidecar_id = sidecar.id

            _m()._wait_sidecar_ready(self.client, sidecar_id)

            # --- worker：共享 sidecar 网络命名空间 ---
            # 注意:network_mode=container:xxx 时 Docker 拒绝同时传 hostname,
            # worker 会自动继承 sidecar 的 hostname —— 这正好是我们想要的语义,
            # 所以不显式传 hostname,让 sidecar 的 fp["hostname"] 自然生效。
            # ACC_NAME 注入用于 entrypoint 写 /etc/machine-id;TZ/LANG/LC_ALL 影响
            # Claude Code 在 system prompt 与 telemetry 里上报的字面值
            worker = self.client.containers.run(
                _m().WORKER_IMAGE,
                name=worker_name,
                # mem_limit + memswap_limit 同值:走 cgroup,Node 的
                # constrainedMemory 自动反映此值;同值禁止 swap,Node 撞上限直接
                # 被 oom-killer 杀(明确失败 > 走 swap 死撑)
                mem_limit=fp["mem"],
                memswap_limit=fp["mem"],
                detach=True,
                auto_remove=False,
                network_mode=f"container:{sidecar_name}",
                volumes={
                    str(host_profile): {"bind": "/mnt/profile", "mode": "rw"},
                    str(host_workspace): {"bind": "/workspace", "mode": "rw"},
                    str(host_claude_home): {"bind": f"{_m().WORKER_HOME}/.claude", "mode": "rw"},
                    str(host_ca): {"bind": "/etc/mitm", "mode": "ro"},
                    **quota_worker_volumes,
                },
                environment=worker_env,
            )
            worker_id = worker.id
            return sidecar_id, worker_id
        except Exception:
            # worker 创建失败时 sidecar 已经可能存在；外层拿不到 id，所以这里收口。
            self.cleanup(sidecar_id, worker_id)
            raise

    def persist_worker_profile(
        self,
        worker_id: Optional[str],
        profile_effort_level: str = _m().CLAUDE_CODE_EFFORT_LEVEL,
    ) -> None:
        """
        在停止容器前尽量把运行时本地配置回写 profile。

        :param worker_id: worker 容器 ID
        :param profile_effort_level: 回写账号 profile 时保留的思考预算兜底值
        :return: None
        """
        if _m().account_runtime or not worker_id:
            return
        try:
            api = self.client.api
            cmd = (
                "mkdir -p \"$HOME/.claude\"; "
                "cp \"$HOME/.claude.json\" \"$HOME/.claude/.claude.json\" 2>/dev/null || true; "
                "if [ -d /mnt/profile ] && [ -w /mnt/profile ]; then "
                "if [ -f \"$HOME/.claude/settings.json\" ]; then "
                "node - \"$HOME/.claude/settings.json\" \"$PROFILE_CLAUDE_CODE_EFFORT_LEVEL\" "
                "> /tmp/profile-settings.json <<'JS' || cp \"$HOME/.claude/settings.json\" /tmp/profile-settings.json\n"
                "const fs = require('fs');\n"
                "const path = process.argv[2];\n"
                "const effort = process.argv[3] || 'max';\n"
                "const data = JSON.parse(fs.readFileSync(path, 'utf8'));\n"
                "const settings = data && typeof data === 'object' ? data : {};\n"
                "const env = settings.env && typeof settings.env === 'object' ? settings.env : {};\n"
                "settings.env = {...env, CLAUDE_CODE_EFFORT_LEVEL: effort};\n"
                "process.stdout.write(`${JSON.stringify(settings, null, 2)}\\n`);\n"
                "JS\n"
                "cp /tmp/profile-settings.json /mnt/profile/settings.json 2>/dev/null || true; "
                "fi; "
                "cp \"$HOME/.claude/.claude.json\" /mnt/profile/.claude.json 2>/dev/null || true; "
                "chown node:node /mnt/profile/settings.json /mnt/profile/.claude.json 2>/dev/null || true; "
                "fi"
            )
            ex = api.exec_create(
                worker_id,
                ["sh", "-lc", cmd],
                stdout=True,
                stderr=True,
                environment={
                    "HOME": _m().WORKER_HOME,
                    "PROFILE_CLAUDE_CODE_EFFORT_LEVEL": profile_effort_level,
                },
                workdir=_m().WORKER_HOME,
            )
            api.exec_start(ex["Id"])
        except Exception:
            # 容器可能已经退出或被删除；停止路径不应被配置兜底阻断。
            pass

    def wait_worker(self, worker_id: str) -> int:
        """等待当前执行完成；自设额度阈值只约束下一轮启动。

        :param worker_id: 本代完整执行标识。
        :return: 实际进程退出码。
        """
        if _m().cluster_runner and _m().cluster_runner.handles(worker_id):
            return _m().cluster_runner.wait_worker(worker_id)
        if _m().account_runtime:
            return _m().account_runtime.wait_worker(worker_id)
        worker = self.client.containers.get(worker_id)
        result = worker.wait()
        return int(result.get("StatusCode", -1))

    def read_worker_status(self, run_id: str) -> dict:
        """
        读取 worker 写入的轻量状态文件，用于区分普通失败和认证失败。

        :param run_id: runs.id
        :return: 状态字典；文件缺失或格式异常时返回空 dict
        """
        if _m().cluster_runner and _m().cluster_runner.for_run(run_id) is not None:
            return _m().cluster_runner.status(run_id)
        path = _m().account_runtime.run_artifact_path(run_id, "status.json") if _m().account_runtime else (
            _m().WORKSPACES_DIR / run_id / ".bench-status.json"
        )
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def cleanup(self, sidecar_id: Optional[str], worker_id: Optional[str]) -> None:
        if _m().cluster_continues and _m().cluster_continues.handles(worker_id or sidecar_id):
            _m().cluster_continues.cleanup(worker_id or sidecar_id)
            return
        if _m().cluster_runner and _m().cluster_runner.handles(worker_id or sidecar_id):
            _m().cluster_runner.cleanup(worker_id or sidecar_id)
            return
        if _m().account_runtime:
            if worker_id or sidecar_id:
                _m().account_runtime.cleanup(worker_id or sidecar_id)
            return
        for cid in (worker_id, sidecar_id):
            if not cid:
                continue
            try:
                c = self.client.containers.get(cid)
                try:
                    c.stop(timeout=5)
                except Exception:
                    pass
                c.remove(force=True)
            except Exception:
                # 容器可能已经被 remove
                pass

    def watch_managed_oauth_refresh(
        self,
        run_id: str,
        account: dict,
        stop_event: threading.Event,
        worker_id: Optional[str] = None,
    ) -> None:
        """
        监听 managed worker 的单次 401 刷新请求并交给 cc2api 处理。

        :param run_id: 当前 runs.id
        :param account: 已绑定 cc2api 的 bench accounts 行
        :param stop_event: worker 收口后用于停止 watcher 的事件
        :param worker_id: v3 当前执行 token，阻止旧刷新回调覆盖新执行
        :return: None
        """
        if _m().cluster_runner and _m().cluster_runner.handles(worker_id):
            _m().cluster_runner.watch_managed_oauth_refresh(worker_id, account, stop_event,
                lambda: _m()._sync_bound_account_credentials_locked(account, 600, force_refresh=True),
                _m()._oauth_owner_lock(account['name']))
            return
        if _m().account_runtime:
            request_path = _m().account_runtime.run_artifact_path(run_id, "oauth-refresh-request.json")
            result_path = _m().account_runtime.run_artifact_path(run_id, "oauth-refresh-result.json")
        else:
            workspace = _m().WORKSPACES_DIR / run_id
            request_path = workspace / ".cc2api-oauth-refresh-request.json"
            result_path = workspace / ".cc2api-oauth-refresh-result.json"
        while not stop_event.wait(1):
            if not request_path.exists():
                continue
            try:
                if _m().account_runtime and account.get('cc2api_account_id') is None:
                    job = _m().account_runtime.job_for_container(worker_id or 'expired')
                    if job.get('execution_role') != 'project-review':
                        return
                    # 本地刷新需要排他owner；必须先严格释放评审shared holder，避免自锁。
                    _m().account_runtime.reviews.defer_owner_refresh(job)
                    _m().account_runtime.reviews.wait_owner_refresh_exit(job)
                    _m().account_runtime.cleanup(worker_id)
                    _m().account_runtime.reviews.retry_owner_refresh(account,_m()._refresh_project_review_owner)
                    return
                _m()._sync_bound_account_credentials(account, 600, force_refresh=True)
                if stop_event.is_set():
                    return
                if _m().account_runtime:
                    job = _m().account_runtime.job_for_container(worker_id or "expired")
                    with _m().account_runtime.environment_lock(job["row"]["environment_id"]):
                        _m().account_runtime.job_for_container(worker_id or "expired")
                        if job.get('execution_role') == 'project-review':
                            _m().account_runtime.reviews.sync_credentials(job)
                        _m()._write_json_atomically(result_path, {"ok": True})
                    return
                _m()._write_json_atomically(result_path, {"ok": True})
            except Exception as exc:
                if stop_event.is_set():
                    return
                if _m().account_runtime:
                    try:
                        job = _m().account_runtime.job_for_container(worker_id or "expired")
                    except ValueError:
                        return
                    with _m().account_runtime.environment_lock(job["row"]["environment_id"]):
                        try:
                            _m().account_runtime.job_for_container(worker_id or "expired")
                        except ValueError:
                            return
                        _m()._write_json_atomically(result_path, {"ok": False, "error": _m()._redact_cc2api_error(exc)})
                    return
                _m()._write_json_atomically(
                    result_path,
                    {"ok": False, "error": _m()._redact_cc2api_error(exc)},
                )
            return

    def sync_managed_credentials_to_worker(self, worker_id: str) -> None:
        """
        把 profile 最新 AT 同步到 continue worker，并从运行副本移除 RT。

        :param worker_id: continue worker 容器 ID
        :return: None
        """
        if _m().cluster_continues and _m().cluster_continues.handles(worker_id):
            _m().cluster_continues.sync_credentials(worker_id)
            return
        if _m().account_runtime:
            job = _m().account_runtime.job_for_container(worker_id)
            _m().account_runtime.sync_credentials(job["row"], job["account"])
            if job.get('execution_role') == 'project-review':
                _m().account_runtime.reviews.sync_credentials(job)
            return
        script = """
const fs = require('fs');
const src = '/mnt/profile/.credentials.json';
const dst = `${process.env.HOME}/.claude/.credentials.json`;
const data = JSON.parse(fs.readFileSync(src, 'utf8'));
const oauth = data && data.claudeAiOauth;
if (!oauth || typeof oauth.accessToken !== 'string' || !oauth.accessToken) {
  throw new Error('managed OAuth credentials invalid');
}
delete oauth.refreshToken;
const tmp = `${dst}.tmp.${process.pid}`;
fs.writeFileSync(tmp, `${JSON.stringify(data, null, 2)}\n`, 'utf8');
fs.renameSync(tmp, dst);
"""
        api = self.client.api
        ex = api.exec_create(
            worker_id,
            ["node", "-e", script],
            stdout=True,
            stderr=True,
            user=_m().WORKER_USER,
            environment={"HOME": _m().WORKER_HOME},
            workdir=_m().WORKER_HOME,
        )
        api.exec_start(ex["Id"])
        inspected = api.exec_inspect(ex["Id"])
        if inspected.get("ExitCode") not in (0, None):
            raise ValueError("同步 managed OAuth 凭据到继续对话 worker 失败")

    def start_continue(self, sid: str, run: dict, account: dict, session_id: str) -> tuple[str, str]:
        """
        启动一个继续对话容器。

        :param sid: continue session id
        :param run: runs 表行
        :param account: accounts 表行
        :param session_id: Claude session id
        :return: (sidecar_id, worker_id)
        """
        if _m().cluster_continues and _m().cluster_continues.routes(account):
            current = _m().continue_manager.get(sid) if _m().continue_manager else None
            work = ContinueWork(id=run['id'], account_id=account['id'], task=ContinueTask(id=run['task_id']), sid=sid,
                generation=current.generation if current else int(run.get('continue_generation') or 0), session_id=session_id,
                version=_m()._resolve_run_claude_code_version(run.get('claude_code_version')),
                version_source=run.get('claude_code_version_source'),
                permission_mode=_m()._resolve_capture_permission_mode(run.get('capture_permission_mode')),
                model=run.get('execution_model') or run.get('capture_model_override') or '',
                capture_full_http=bool(run.get('capture_full_http') or run.get('run_kind') == 'capture'))
            return _m().cluster_continues.start(work, account)
        if _m().account_runtime:
            flows = _m().FLOWS_DIR / account["name"] / str(run["task_id"]) / run["id"] / f"continue-{sid}"
            current = _m().continue_manager.get(sid) if _m().continue_manager else None
            source = f"continue:{sid}:{current.generation if current else 0}"
            quota_env, _, _ = self._quota_mounts(account, run["id"], source, flows)
            return _m().account_runtime.begin_continue(account, run, sid, quota_env, flows)
        sidecar_name = f"bench-continue-sidecar-{sid}"
        worker_name = f"bench-continue-worker-{sid}"
        acc_name = account["name"]
        fp = _m().derive_fingerprint(acc_name)
        tz = _m()._effective_account_timezone(account)
        _m().CA_DIR.mkdir(parents=True, exist_ok=True)
        workspace_dir = _m().WORKSPACES_DIR / run["id"]
        claude_home_dir = workspace_dir / ".claude-home"
        profile_dir = _m().PROFILES_DIR / acc_name
        managed_oauth = account.get("cc2api_account_id") is not None
        if managed_oauth:
            for marker_name in (
                ".cc2api-oauth-refresh-request.json",
                ".cc2api-oauth-refresh-result.json",
            ):
                try:
                    (workspace_dir / marker_name).unlink()
                except FileNotFoundError:
                    pass
        _m()._copy_profile_whitelist_to_claude_home(profile_dir, claude_home_dir)
        top_config = claude_home_dir / ".claude.json"
        if top_config.exists():
            shutil.copy2(top_config, workspace_dir / ".claude.json")
        _m()._make_worker_owned(workspace_dir)

        host_workspace = _m().HOST_BENCH_DATA / "workspaces" / run["id"]
        host_claude_home = _m().HOST_BENCH_DATA / "workspaces" / run["id"] / ".claude-home"
        host_profile = _m().HOST_BENCH_DATA / "profiles" / acc_name
        host_ca = _m().HOST_BENCH_DATA / "ca"
        continue_capture_dirs = _m()._resolve_capture_flows_dirs(run, ensure_exists=True)
        sidecar_volumes = {str(host_ca): {"bind": "/ca", "mode": "rw"}}
        sidecar_env = _m()._sidecar_proxy_env(account)
        sidecar_env.update({
            "DNS_READY_HOST": _m().DNS_READY_HOST,
            "SAVE_FULL_FLOWS": _m().SAVE_FULL_FLOWS,
        })
        flows = (continue_capture_dirs[0] if continue_capture_dirs else
                 _m().FLOWS_DIR / acc_name / str(run["task_id"]) / run["id"] / f"continue-{sid}")
        flows.mkdir(parents=True, exist_ok=True)
        sidecar_volumes[str(_m().HOST_BENCH_DATA / flows.relative_to(_m().BENCH_DATA))] = {"bind": "/flows", "mode": "rw"}
        source = f"continue:{sid}:{int(run.get('continue_generation') or 0)}"
        quota_env, quota_sidecar_volumes, quota_worker_volumes = self._quota_mounts(account, run["id"], source, flows)
        sidecar_env.update(quota_env)
        sidecar_volumes.update(quota_sidecar_volumes)
        if continue_capture_dirs:
            _flows_dir, host_flows = continue_capture_dirs
            # capture run 的继续会话仍是诊断链路，必须追加保存到原 run flows 目录。
            sidecar_volumes[str(host_flows)] = {"bind": "/flows", "mode": "rw"}
            sidecar_env.update({
                "SAVE_FULL_FLOWS": "1",
                "CAPTURE_FULL_HTTP": "1",
                "CAPTURE_MODE": "continue_full_http",
                "CAPTURE_SCOPE": "all",
                "CAPTURE_TARGETS": "anthropic.com,claude.com",
                "CAPTURE_MAX_BODY_BYTES": "0",
            })
        claude_code_version = _m()._resolve_run_claude_code_version(
            run.get("claude_code_version")
        )
        if continue_capture_dirs:
            sidecar_env['CAPTURE_CONTEXT'] = capture_context_json(source, claude_code_version,
                run_id=run['id'], version_source=run.get('claude_code_version_source'))
        claude_effort_level = _m()._resolve_run_claude_effort_level(
            run.get("claude_effort_level")
        )
        permission_mode = _m()._resolve_capture_permission_mode(
            run.get("capture_permission_mode")
        )

        sidecar_id: Optional[str] = None
        worker_id: Optional[str] = None
        try:
            sidecar = self.client.containers.run(
                _m().SIDECAR_IMAGE,
                name=sidecar_name,
                hostname=fp["hostname"],
                mac_address=fp["mac"],
                detach=True,
                auto_remove=False,
                cap_add=["NET_ADMIN"],
                devices=["/dev/net/tun:/dev/net/tun"],
                volumes=sidecar_volumes,
                environment=sidecar_env,
            )
            sidecar_id = sidecar.id
            _m()._wait_sidecar_ready(self.client, sidecar_id)
            worker = self.client.containers.run(
                _m().WORKER_IMAGE,
                name=worker_name,
                mem_limit=fp["mem"],
                memswap_limit=fp["mem"],
                detach=True,
                auto_remove=False,
                tty=True,
                stdin_open=True,
                network_mode=f"container:{sidecar_name}",
                volumes={
                    str(host_workspace): {"bind": "/workspace", "mode": "rw"},
                    str(host_claude_home): {"bind": f"{_m().WORKER_HOME}/.claude", "mode": "rw"},
                    str(host_ca): {"bind": "/etc/mitm", "mode": "ro"},
                    **quota_worker_volumes,
                    **(
                        {str(host_profile): {"bind": "/mnt/profile", "mode": "rw"}}
                        if managed_oauth
                        else {}
                    ),
                },
                environment={
                    "WORKER_MODE": "login",
                    "USE_SIDECAR_DNS": "1",
                    "HOME": _m().WORKER_HOME,
                    "ACC_NAME": acc_name,
                    "CLAUDE_CODE_VERSION": claude_code_version,
                    "CLAUDE_CODE_EFFORT_LEVEL": claude_effort_level,
                    "CLAUDE_PERMISSION_MODE": permission_mode,
                    "TZ": tz,
                    "LANG": fp["lang"],
                    "LC_ALL": fp["lang"],
                    "CONTINUE_SESSION_ID": session_id,
                    "CC2API_MANAGED_OAUTH": "1" if managed_oauth else "0",
                },
            )
            worker_id = worker.id
            return sidecar_id, worker_id
        except Exception:
            # 继续对话启动失败也要清掉已经起好的半成品容器，避免 run lock 残留。
            self.cleanup(sidecar_id, worker_id)
            raise

    def query_quota(self, account: dict) -> dict:
        """
        经账号代理查询 OAuth usage，v3 复用固定容器和原生 TLS。

        :param account: accounts 表行
        :return: 额度查询结果
        """
        if not account.get("upstream_socks5_host"):
            raise ValueError("account has no upstream proxy configured")
        if (_m().account_runtime and _m().cluster_service and account.get('cc2api_account_id') is None
                and _m().cluster_service.store.assignment(account['id'])['kind'] == 'ssh'):
            if not _m().cluster_runner or not _m().cluster_runner.credentials:
                raise ValueError('所属节点的额度查询尚未准备')
            return _m()._format_quota_result(_m().cluster_runner.credentials.query_usage(account,owner_locked=True))
        if (_m().account_runtime and _m().cluster_service and account.get('cc2api_account_id') is not None
                and _m().cluster_service.store.assignment(account['id'])['kind'] == 'ssh'):
            _m()._sync_bound_account_credentials_locked(account, 600)
            usage = _m().cc2api_client.refresh_usage(int(account['cc2api_account_id']))
            if usage.get('status') != 'ok':
                raise ValueError('所属节点额度查询未完成，请核对节点状态与账号凭据')
            return _m()._format_quota_result(usage)
        if _m().account_runtime:
            if account.get("cc2api_account_id") is None and _m()._read_account_oauth_status(account["name"])["oauth_token_state"] in ("expiring", "expired"):
                self.refresh_account_oauth_token(account)
            row, container = _m().account_runtime.ensure(account, prepare_sender=False)
            job = _m().account_runtime.claim(row, account, f"quota:{uuid.uuid4().hex}")
            try:
                if account.get("cc2api_account_id") is not None:
                    # 查询入口已持有不可重入的 owner 锁，不能再次进入外层同步包装。
                    _m()._sync_bound_account_credentials_locked(account, 600)
                _m().account_runtime.sync_credentials(row, account)
                return _m()._format_quota_result(self._exec_quota_probe(container.id))
            finally:
                # 只读查询没有 CLI 子进程或检查上下文，不重启原生 TLS 监听。
                _m().account_runtime.release(job)
        sid = uuid.uuid4().hex[:12]
        sidecar_name = f"bench-quota-sidecar-{sid}"
        worker_name = f"bench-quota-worker-{sid}"
        acc_name = account["name"]
        fp = _m().derive_fingerprint(acc_name)
        tz = _m()._effective_account_timezone(account)
        temp_run_id = f"quota-{sid}"
        temp_workspace = _m().WORKSPACES_DIR / temp_run_id
        temp_home = temp_workspace / ".claude-home"
        temp_workspace.mkdir(parents=True, exist_ok=True)
        _m().CA_DIR.mkdir(parents=True, exist_ok=True)
        claude_code_version, _ = _m()._resolve_account_cli_version(account)

        sidecar_id: Optional[str] = None
        worker_id: Optional[str] = None
        try:
            with _m()._profile_lock(acc_name):
                _m()._copy_profile_whitelist_to_claude_home(_m().PROFILES_DIR / acc_name, temp_home)
                top_config = temp_home / ".claude.json"
                if top_config.exists():
                    shutil.copy2(top_config, temp_workspace / ".claude.json")
                _m()._make_worker_owned(temp_workspace)
                sidecar = self.client.containers.run(
                    _m().SIDECAR_IMAGE,
                    name=sidecar_name,
                    hostname=fp["hostname"],
                    mac_address=fp["mac"],
                    detach=True,
                    auto_remove=False,
                    cap_add=["NET_ADMIN"],
                    devices=["/dev/net/tun:/dev/net/tun"],
                    volumes={str(_m().HOST_BENCH_DATA / "ca"): {"bind": "/ca", "mode": "rw"}},
                    environment={
                        **_m()._sidecar_proxy_env(account),
                        "DNS_READY_HOST": _m().DNS_READY_HOST,
                    },
                )
                sidecar_id = sidecar.id
                _m()._wait_sidecar_ready(self.client, sidecar_id)
                worker = self.client.containers.run(
                    _m().WORKER_IMAGE,
                    name=worker_name,
                    mem_limit=fp["mem"],
                    memswap_limit=fp["mem"],
                    detach=True,
                    auto_remove=False,
                    tty=True,
                    stdin_open=True,
                    network_mode=f"container:{sidecar_name}",
                    volumes={
                        str(_m().HOST_BENCH_DATA / "workspaces" / temp_run_id): {"bind": "/workspace", "mode": "rw"},
                        str(_m().HOST_BENCH_DATA / "workspaces" / temp_run_id / ".claude-home"): {"bind": f"{_m().WORKER_HOME}/.claude", "mode": "rw"},
                        str(_m().HOST_BENCH_DATA / "ca"): {"bind": "/etc/mitm", "mode": "ro"},
                    },
                    environment={
                        "WORKER_MODE": "login",
                        "USE_SIDECAR_DNS": "1",
                        "HOME": _m().WORKER_HOME,
                        "ACC_NAME": acc_name,
                        "CLAUDE_CODE_VERSION": claude_code_version,
                        "CLAUDE_CODE_EFFORT_LEVEL": _m().CLAUDE_CODE_EFFORT_LEVEL,
                        "TZ": tz,
                        "LANG": fp["lang"],
                        "LC_ALL": fp["lang"],
                    },
                )
                worker_id = worker.id
                raw = self._exec_oauth_refresh_probe(worker_id, version=claude_code_version)
                if raw.get("refreshed"):
                    refreshed_credentials = temp_home / ".credentials.json"
                    if refreshed_credentials.exists():
                        _m()._copy_file_atomically(refreshed_credentials, _m().PROFILES_DIR / acc_name / ".credentials.json")
                    else:
                        raw = {"error": "OAuth token 刷新后未生成 .credentials.json"}
                if not raw.get("error"):
                    raw = self._exec_quota_probe(worker_id, version=claude_code_version)
                workspace_top_config = temp_workspace / ".claude.json"
                if workspace_top_config.exists():
                    shutil.copy2(workspace_top_config, temp_home / ".claude.json")
                _m()._copy_claude_home_config_to_profile(temp_home, _m().PROFILES_DIR / acc_name)
            return _m()._format_quota_result(raw)
        finally:
            self.cleanup(sidecar_id, worker_id)
            shutil.rmtree(temp_workspace, ignore_errors=True)


    def _exec_quota_probe(self, worker_id: str, version: Optional[str] = None) -> dict:
        """
        在 quota worker 中通过 OAuth usage API 读取额度。

        :param worker_id: quota worker 容器 ID
        :param version: 本次启动时已冻结的 CLI 版本。
        :return: usage API 原始 JSON，失败时返回 raw/error
        """
        script = QUOTA_PROBE_SCRIPT
        api = self.client.api
        ex = api.exec_create(
            _m().account_runtime.job_for_container(worker_id)["row"]["container_id"] if _m().account_runtime else worker_id,
            _m().account_runtime.cli_command(["sh", "-c", script]) if _m().account_runtime else ["sh", "-lc", script],
            stdout=True,
            stderr=True,
            user="1000" if _m().account_runtime else _m().WORKER_USER,
            environment=_m()._claude_exec_env(not _m().account_runtime, {"V3_NATIVE_USAGE": "1" if _m().account_runtime else "0",
                "CLAUDE_CODE_VERSION": version or (_m()._resolve_account_cli_version(_m().account_runtime.job_for_container(worker_id)["account"])[0]
                    if _m().account_runtime else _m().effective_claude_code_version()),
                **(_m().account_runtime.execution_environment(_m().account_runtime.job_for_container(worker_id)["row"]) if _m().account_runtime else {})}),
            workdir=_m().WORKER_HOME,
        )
        raw = api.exec_start(ex["Id"])
        inspected = api.exec_inspect(ex["Id"])
        text = raw.decode("utf-8", errors="ignore").strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"error": "quota probe returned non-json output", "raw": text}
        if inspected.get("ExitCode") not in (0, None) and not parsed.get("error"):
            parsed["error"] = f"quota probe failed with exit {inspected.get('ExitCode')}"
        return parsed

    def refresh_account_oauth_token(self, account: dict, *, force_refresh: bool = False) -> bool:
        """
        用账号代理刷新 OAuth access token，并回写账号 profile。

        :param account: accounts 表行
        :param force_refresh: 原凭据所有者确认401后强制刷新，不按剩余有效期跳过。
        :return: 发生刷新并成功回写时返回 True
        """
        if not _m()._account_is_available(account):
            return False
        if not account.get("upstream_socks5_host"):
            raise ValueError("account has no upstream proxy configured")
        if _m().account_runtime and _m().cluster_runner and account.get('cc2api_account_id') is None and _m().cluster_runner.routes(account):
            if _m().cluster_runner.credentials is None:
                raise ValueError('所属节点的凭据维护所有者尚未就绪')
            return _m().cluster_runner.credentials.refresh(account,force_refresh=force_refresh,
                refresh_buffer_sec=_m().OAUTH_REFRESH_BUFFER_SEC,owner_locked=True)
        acc_name = account["name"]
        with _m()._profile_lock(acc_name):
            status = _m()._read_account_oauth_status(acc_name)
            if not force_refresh and status["oauth_token_state"] == "valid" and int(status.get("oauth_expires_in_sec") or 0) > _m().OAUTH_REFRESH_BUFFER_SEC:
                return False
            if _m().account_runtime:
                version, _ = _m()._resolve_account_cli_version(account)
                source = f"oauth-refresh:{uuid.uuid4().hex}"
                row, container = _m().account_runtime.ensure(account, prepare_sender=False)
                job = _m().account_runtime.claim(row, account, source, exclusive=True)
                managed_refresh, refresh_known = False, False
                try:
                    _m().account_runtime.sync_credentials(row, account)
                    if _m().credential_ownership:
                        managed_refresh = _m().credential_ownership.begin_local_refresh(account['id'], source)
                    context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": source}
                    atomic_json(_m().account_runtime._network_runtime(row) / "context.json", context)
                    _m().account_runtime._configure_network_context(container, context)
                    raw = self._exec_oauth_refresh_probe(job["token"], use_mitm=False, force_refresh=force_refresh, version=version)
                    refresh_known = bool(raw.get('skipped') or raw.get('refreshed')
                        or (type(raw.get('status')) is int and 400 <= raw['status'] < 500))
                    if raw.get("skipped"):
                        return False
                    if raw.get("error"):
                        raise RuntimeError(str(raw["error"]))
                    credentials = _m().account_runtime._root(row) / "home" / ".claude" / ".credentials.json"
                    if not credentials.exists():
                        raise RuntimeError("OAuth token 刷新后未生成 .credentials.json")
                    return True
                finally:
                    _m().account_runtime.cleanup(job["token"])
                    if managed_refresh and refresh_known:
                        _m().credential_ownership.finish_local_refresh(account['id'], source)
            sid = uuid.uuid4().hex[:12]
            sidecar_name = f"bench-oauth-refresh-sidecar-{sid}"
            worker_name = f"bench-oauth-refresh-worker-{sid}"
            fp = _m().derive_fingerprint(acc_name)
            tz = _m()._effective_account_timezone(account)
            temp_run_id = f"oauth-refresh-{sid}"
            temp_workspace = _m().WORKSPACES_DIR / temp_run_id
            temp_home = temp_workspace / ".claude-home"
            temp_workspace.mkdir(parents=True, exist_ok=True)
            claude_code_version, _ = _m()._resolve_account_cli_version(account)
            _m()._copy_profile_whitelist_to_claude_home(_m().PROFILES_DIR / acc_name, temp_home)
            top_config = temp_home / ".claude.json"
            if top_config.exists():
                shutil.copy2(top_config, temp_workspace / ".claude.json")
            _m()._make_worker_owned(temp_workspace)
            _m().CA_DIR.mkdir(parents=True, exist_ok=True)

            sidecar_id: Optional[str] = None
            worker_id: Optional[str] = None
            try:
                sidecar = self.client.containers.run(
                    _m().SIDECAR_IMAGE,
                    name=sidecar_name,
                    hostname=fp["hostname"],
                    mac_address=fp["mac"],
                    detach=True,
                    auto_remove=False,
                    cap_add=["NET_ADMIN"],
                    devices=["/dev/net/tun:/dev/net/tun"],
                    volumes={str(_m().HOST_BENCH_DATA / "ca"): {"bind": "/ca", "mode": "rw"}},
                    environment={
                        **_m()._sidecar_proxy_env(account),
                        "DNS_READY_HOST": _m().DNS_READY_HOST,
                    },
                )
                sidecar_id = sidecar.id
                _m()._wait_sidecar_ready(self.client, sidecar_id)
                worker = self.client.containers.run(
                    _m().WORKER_IMAGE,
                    name=worker_name,
                    mem_limit=fp["mem"],
                    memswap_limit=fp["mem"],
                    detach=True,
                    auto_remove=False,
                    tty=True,
                    stdin_open=True,
                    network_mode=f"container:{sidecar_name}",
                    volumes={
                        str(_m().HOST_BENCH_DATA / "workspaces" / temp_run_id): {"bind": "/workspace", "mode": "rw"},
                        str(_m().HOST_BENCH_DATA / "workspaces" / temp_run_id / ".claude-home"): {"bind": f"{_m().WORKER_HOME}/.claude", "mode": "rw"},
                        str(_m().HOST_BENCH_DATA / "ca"): {"bind": "/etc/mitm", "mode": "ro"},
                    },
                    environment={
                        "WORKER_MODE": "login",
                        "USE_SIDECAR_DNS": "1",
                        "HOME": _m().WORKER_HOME,
                        "ACC_NAME": acc_name,
                        "CLAUDE_CODE_VERSION": claude_code_version,
                        "CLAUDE_CODE_EFFORT_LEVEL": _m().CLAUDE_CODE_EFFORT_LEVEL,
                        "TZ": tz,
                        "LANG": fp["lang"],
                        "LC_ALL": fp["lang"],
                    },
                )
                worker_id = worker.id
                raw = self._exec_oauth_refresh_probe(worker_id, force_refresh=force_refresh, version=claude_code_version)
                if raw.get("skipped"):
                    return False
                if raw.get("error"):
                    raise RuntimeError(str(raw["error"]))
                refreshed_credentials = temp_home / ".credentials.json"
                if not refreshed_credentials.exists():
                    raise RuntimeError("OAuth token 刷新后未生成 .credentials.json")
                _m()._copy_file_atomically(refreshed_credentials, _m().PROFILES_DIR / acc_name / ".credentials.json")
                _m()._copy_claude_home_config_to_profile(temp_home, _m().PROFILES_DIR / acc_name)
                return True
            finally:
                self.cleanup(sidecar_id, worker_id)
                shutil.rmtree(temp_workspace, ignore_errors=True)


    def _exec_oauth_refresh_probe(self, worker_id: str, use_mitm: bool = True, *, force_refresh: bool = False,
                                  version: Optional[str] = None) -> dict:
        """
        在临时 worker 内使用 refreshToken 刷新 accessToken。

        :param worker_id: refresh worker 容器 ID
        :param use_mitm: 是否为当前 exec 显式注入 Recorder CA
        :param force_refresh: 已确认401时绕过有效期预检查。
        :param version: 本次维护启动时冻结的版本。
        :return: 刷新结果对象
        """
        script = OAUTH_REFRESH_SCRIPT
        api = self.client.api
        if _m().account_runtime:
            job = _m().account_runtime.job_for_container(worker_id)
            actual_worker = job["row"]["container_id"]
            command = _m().account_runtime.cli_command(["sh", "-c", script])
            environment = _m()._claude_exec_env(use_mitm, {
                "HOME": "/home/node",
                **_m().account_runtime.execution_environment(job["row"]),
                "CLAUDE_CODE_VERSION": version or job.get("version") or _m()._resolve_account_cli_version(job["account"])[0],
                "OAUTH_REFRESH_BUFFER_SEC": str(_m().OAUTH_REFRESH_BUFFER_SEC),
                "OAUTH_FORCE_REFRESH": "1" if force_refresh else "0",
            })
            workdir = "/home/node"
        else:
            actual_worker = worker_id
            command = ["sh", "-lc", script]
            environment = _m()._claude_exec_env(use_mitm, {
                "CLAUDE_CODE_VERSION": version or _m().effective_claude_code_version(),
                "OAUTH_REFRESH_BUFFER_SEC": str(_m().OAUTH_REFRESH_BUFFER_SEC),
                "OAUTH_FORCE_REFRESH": "1" if force_refresh else "0",
            })
            workdir = _m().WORKER_HOME
        return execute_oauth_refresh_probe(api,actual_worker,command,environment,
            user="1000" if _m().account_runtime else _m().WORKER_USER,workdir=workdir)


# ============== Login 会话管理 ==============
# OAuth 必须走 PTY（`claude auth login` 拒绝非 TTY 输入），所以在 worker 容器里
# `docker exec -it claude auth login`，把 PTY socket 桥到浏览器 xterm.js WebSocket。
# OAuth 流量必须走 sidecar（账号绑 IP），否则后续 API 调用会因换 IP 被风控。
_ACC_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
