"""OAuth 刷新调度、主任务调度（Scheduler）与预热调度（WarmupScheduler）模块。"""
from __future__ import annotations

from account_runtime import RuntimeBusy
from project_iteration import PROJECT_RUN_KINDS
from projects import ProjectsService
from run_usage import native_session_usage
from system_update_gate import background_activity
from system_update_gate import scheduled_activity
from topic_library import decode_followups
from topic_library import encode_followups
from typing import Optional
import json
import random
import re
import shutil
import threading
import uuid
from main_runner import Runner
from main_runtime_bridge import main_module as _m


def _oauth_refresh_error_summary(error: object) -> str:
    """
    把后台 OAuth 刷新异常收敛成不含凭据的安全摘要。

    :param error: 原始异常或错误对象
    :return: 仅包含固定错误类别、HTTP 状态、OAuth 错误码和 retry-after 的摘要
    """
    raw = str(error)
    parts = ["OAuth token 刷新失败"]
    status_match = re.search(r"\bHTTP\s+(\d{3})\b", raw, re.IGNORECASE)
    if status_match:
        parts.append(f"HTTP {status_match.group(1)}")
    code_match = re.search(
        r"\b(invalid_scope|invalid_grant|invalid_request|temporarily_unavailable|"
        r"server_error|unsupported_grant_type)\b",
        raw,
        re.IGNORECASE,
    )
    if code_match:
        parts.append(code_match.group(1).lower())
    retry_match = re.search(r"\bretry_after_sec=(\d+)\b", raw, re.IGNORECASE)
    if retry_match:
        parts.append(f"retry_after_sec={retry_match.group(1)}")
    if len(parts) == 1:
        lowered = raw.lower()
        if "refresh token" in lowered and ("为空" in raw or "missing" in lowered):
            parts.append("refresh_token_missing")
        elif ".credentials.json" in raw or "claudeaioauth" in lowered:
            parts.append("credentials_invalid")
        elif "upstream proxy" in lowered:
            parts.append("proxy_missing")
        elif "响应不是 json" in raw.lower() or "缺少 access_token" in raw.lower():
            parts.append("invalid_response")
        else:
            parts.append("internal_error")
    return "; ".join(parts)


def _record_oauth_refresh_attempt(
    account_id: int,
    status: str,
    error: Optional[str] = None,
) -> None:
    """
    持久化未绑定账号最后一次真实 OAuth 刷新尝试的安全状态。

    :param account_id: accounts.id
    :param status: `success` 或 `failed`
    :param error: 已脱敏错误摘要；成功时传 None
    :return: None
    """
    if status not in {"success", "failed"}:
        raise ValueError("OAuth 刷新状态无效")
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                conn.execute(
                    "UPDATE accounts SET oauth_refresh_last_attempt_at=?, "
                    "oauth_refresh_last_status=?, oauth_refresh_last_error=? "
                    "WHERE id=? AND cc2api_account_id IS NULL AND deleted_at IS NULL",
                    (_m().time.time(), status, error if status == "failed" else None, account_id),
                )
        finally:
            conn.close()


class OAuthRefreshScheduler:
    """后台定时刷新账号 OAuth access token。"""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """
        启动后台刷新线程。

        :return: None
        """
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def cleanup_stale(self) -> None:
        """
        启动时清掉上次残留的 bench-oauth-refresh-* 容器。

        :return: None
        """
        if _m().account_runtime:
            return
        try:
            for c in self.runner.client.containers.list(
                all=True, filters={"name": "bench-oauth-refresh-"}
            ):
                try:
                    c.remove(force=True)
                except Exception:
                    pass
        except Exception:
            pass

    def stop(self) -> None:
        """
        请求后台刷新线程停止。

        :return: None
        """
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        # 启动后立即 tick 一次，避免服务重启时 profile 已过期还要等 60 秒。
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                # 任意一次 tick 的意外异常都不能永久杀死后台刷新线程。
                pass
            self._stop.wait(_m().OAUTH_REFRESH_INTERVAL_SEC)

    @background_activity
    def _tick(self) -> None:
        conn = _m().get_db()
        try:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE enabled=1 AND deleted_at IS NULL ORDER BY id"
            ).fetchall()
            accounts = [dict(r) for r in rows]
        except Exception:
            return
        finally:
            conn.close()
        for account in accounts:
            if self._stop.is_set():
                return
            with _m()._oauth_owner_lock(str(account["name"])):
                conn = _m().get_db()
                try:
                    try:
                        current_row = _m()._get_available_account(conn, int(account["id"]))
                        if not current_row:
                            continue
                        current = dict(current_row)
                    except Exception:
                        # 单账号重读失败时跳过本账号，后续账号仍需继续扫描。
                        continue
                finally:
                    conn.close()
                if _m().credential_ownership:
                    ownership = _m().credential_ownership.state(current['id'])
                    if ownership and ownership['phase'] != 'ready':
                        try:
                            if ownership['input']['direction'] == 'reauth':
                                _m().credential_ownership.close_reauth(current['id'])
                            else:
                                _m().credential_ownership.resume(current)
                        except Exception:
                            # 结果不明仍保留持久维护；本轮不能降级为本地 RT 刷新。
                            pass
                        continue
                if current.get("cc2api_account_id") is not None:
                    try:
                        _m()._sync_bound_account_credentials_locked(
                            current,
                            _m().OAUTH_REFRESH_BUFFER_SEC,
                        )
                    except Exception:
                        # cc2api 是绑定账号唯一凭据所有者；同步失败时不能降级成本地 RT 刷新。
                        pass
                    continue
                try:
                    needs_refresh = self._needs_refresh(current["name"], account=current)
                except Exception:
                    continue
                if not needs_refresh:
                    continue
                try:
                    refreshed = self.runner.refresh_account_oauth_token(current)
                except Exception as exc:
                    # 本地 RT 刷新也持有 owner lock，避免首次绑定读取到轮换前的旧 RT。
                    try:
                        _m()._record_oauth_refresh_attempt(
                            int(current["id"]),
                            "failed",
                            _m()._oauth_refresh_error_summary(exc),
                        )
                    except Exception:
                        # 状态落库失败不能覆盖原刷新异常或中断后续账号。
                        pass
                    continue
                if refreshed:
                    try:
                        _m()._record_oauth_refresh_attempt(int(current["id"]), "success")
                    except Exception:
                        pass

    def _needs_refresh(self, account_name: str, *, account: dict | None = None) -> bool:
        """
        判断账号 access token 是否缺失、已过期或 10 分钟内过期。

        :param account_name: accounts.name 字段
        :param account: 已重读的账号行，远程账号从Node只读观察判断。
        :return: 需要刷新时返回 True
        """
        status = _m()._account_oauth_status(account, observe=True) if account is not None else _m()._read_account_oauth_status(account_name)
        if status["oauth_token_state"] in {"missing", "expired", "expiring", "invalid"}:
            return True
        expires_in = status.get("oauth_expires_in_sec")
        return isinstance(expires_in, int) and expires_in <= _m().OAUTH_REFRESH_BUFFER_SEC


def _find_latest_claude_session_id(run_id: str) -> Optional[str]:
    """
    从 run workspace 中找到最近的 Claude session jsonl。

    :param run_id: runs.id
    :return: session id，找不到则 None
    """
    if _m().cluster_runner and _m().cluster_runner.for_run(run_id) is not None:
        if _m().project_iterations and _m().project_iterations.run_context(run_id):
            return _m().project_iterations.latest_native_session(run_id,_m().BENCH_DATA/'missing-run-session'/run_id)
        return _m().cluster_runner.latest_session(run_id)
    base = _m().account_runtime.run_session_path(run_id) if _m().account_runtime else (
        _m().WORKSPACES_DIR / run_id / ".claude-home" / "projects"
    )
    if _m().project_iterations and _m().project_iterations.run_context(run_id):
        return _m().project_iterations.latest_native_session(run_id, base)
    if not base.exists():
        return None
    files = [p for p in (base.glob("*.jsonl") if _m().account_runtime else base.glob("*/*.jsonl")) if p.is_file()]
    try:
        baseline_path = _m().account_runtime.run_artifact_path(run_id, "session-baseline.json") if _m().account_runtime else (
            _m().WORKSPACES_DIR / run_id / ".bench-session-baseline.json"
        )
        baseline = json.loads(baseline_path.read_text())
        files = [p for p in files if (_m().account_runtime or p.parent.name == "-workspace")
            and p.stat().st_size > int(baseline.get(p.name, 0))]
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if not files:
        return None
    latest = max(files, key=lambda p: p.stat().st_mtime)
    return latest.stem


def _aggregate_claude_session_usage(run_id: str) -> dict[str, int | bool]:
    """
    从 Claude session JSONL 聚合 usage，作为 sidecar stats 缺失时的回退来源。

    :param run_id: runs.id
    :return: token / 请求数 / 可用性聚合结果
    """
    if _m().cluster_runner and _m().cluster_runner.for_run(run_id) is not None:
        if _m().project_iterations and _m().project_iterations.run_context(run_id):
            return _m().project_iterations.native_usage(run_id,_m().BENCH_DATA/'missing-native'/run_id,_m()._usage_input_tokens)
        return _m().cluster_runner.stats(run_id)
    base = _m().account_runtime.run_session_path(run_id) if _m().account_runtime else (
        _m().WORKSPACES_DIR / run_id / ".claude-home" / "projects"
    )
    if _m().project_iterations and _m().project_iterations.run_context(run_id):
        return _m().project_iterations.native_usage(run_id, base, _m()._usage_input_tokens)
    return native_session_usage(base)


# ============== 调度器：每账号 Semaphore(2) ==============
class Scheduler:
    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self._sems: dict[int, threading.Semaphore] = {}
        self._sems_lock = threading.Lock()
        self._batch_threads: dict[int, threading.Thread] = {}
        self._batch_restart: set[int] = set()
        self._batch_lock = threading.Lock()
        self._executing: set[tuple[str, int]] = set()
        self._execution_lock = threading.Lock()
        self._window_stop = threading.Event()

    def stop_window_waits(self) -> None:
        """关闭本进程时间等待，持久排队记录留待重启恢复。@return None。"""
        self._window_stop.set()

    def _wait_run_window(self, run_id: str, account: dict, attempt: int) -> Optional[dict]:
        """在不占执行资源时等待窗口，每次重读取消、身份和父任务事实。"""
        while not self._window_stop.is_set():
            run = self._get_run_state(run_id)
            if (not run or run["status"] != "queued" or run.get("deleted_at") is not None
                    or run.get("stop_requested_at") is not None or int(run["quota_attempt"]) != attempt):
                return None
            connection = _m().get_db()
            try:
                current = _m()._get_available_account(connection, account["id"])
                task = connection.execute("SELECT deleted_at FROM tasks WHERE id=?", (run["task_id"],)).fetchone()
                batch = connection.execute("SELECT status,deleted_at FROM task_batches WHERE id=?",
                    (run["batch_id"],)).fetchone() if run["batch_id"] else None
            finally:
                connection.close()
            if run["run_kind"] in PROJECT_RUN_KINDS:
                context = _m().project_iterations.run_context(run_id) if _m().project_iterations else None
                if not context or context["batch_status"] in ("stopping", "stopped", "blocked") or context["attempt_generation"] != context["batch_generation"]:
                    self._update_attempt(run_id, attempt, status="stopped", ended_at=_m().time.time())
                    return None
                if not _m().project_iterations.execution_allowed(run_id):
                    self._window_stop.wait(0.5)
                    continue
            if current is None:
                self._update_attempt(run_id, attempt, status="failed", error="账号不存在或已停用", ended_at=_m().time.time())
                self._update_batch_item_for_run(run_id, "failed")
                return None
            account = dict(current)
            if (not task or task["deleted_at"] is not None or (batch and (batch["deleted_at"] is not None
                    or batch["status"] not in ("active", "quota_wait")))
                    or (run["run_kind"] == "warmup" and not account.get("warmup_enabled"))):
                self._update_attempt(run_id, attempt, status="stopped", ended_at=_m().time.time())
                self._update_batch_item_for_run(run_id, "stopped")
                return None
            if _m().quota_guard and _m().quota_guard._cancel_changed_identity(run, account):
                return None
            policy = _m()._account_run_window(account)
            if policy["allowed"]:
                return account
            fields = {"window_wait_until": policy.get("next_open_at") or 0}
            if not run.get("quota_identity"):
                fields["quota_identity"] = _m()._quota_identity(account)
            if not self._update_attempt(run_id, attempt, **fields):
                return None
            self._window_stop.wait(min(15, max(0.05, (policy.get("next_open_at") or _m().time.time() + 15) - _m().time.time())))
        return None

    def _wait_batch_window(self, batch_id: int, account: dict) -> Optional[dict]:
        """等待批次可投放窗口，保留原随机间隔和人工暂停状态。"""
        while not self._window_stop.is_set():
            if self._get_batch_status(batch_id) != "active":
                return None
            connection = _m().get_db()
            try:
                current = _m()._get_available_account(connection, account["id"])
            finally:
                connection.close()
            if current is None:
                self._pause_batch_for_unavailable_account(batch_id)
                return None
            account = dict(current)
            policy = _m()._account_run_window(account)
            with _m()._db_lock:
                connection = _m().get_db()
                try:
                    with connection:
                        connection.execute("UPDATE task_batches SET window_wait_until=? WHERE id=? AND status='active'",
                            (None if policy["allowed"] else policy.get("next_open_at") or 0, batch_id))
                finally:
                    connection.close()
            if policy["allowed"]:
                return account
            self._window_stop.wait(min(15, max(0.05, (policy.get("next_open_at") or _m().time.time() + 15) - _m().time.time())))
        return None

    def recover_window_waits(self) -> None:
        """恢复明确未启动的窗口排队，原停止意图只收口而不复活。

        :return: None；复用原 run、attempt 和冻结执行计划。
        """
        connection = _m().get_db()
        try:
            rows = [dict(row) for row in connection.execute("SELECT r.*,t.prompt,t.timeout_sec FROM runs r "
                "JOIN tasks t ON t.id=r.task_id WHERE r.window_wait_until IS NOT NULL AND r.deleted_at IS NULL "
                "AND t.deleted_at IS NULL AND r.status IN ('queued','stopping')")]
        finally:
            connection.close()
        for run in rows:
            if _m().PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
                continue
            if run.get("stop_requested_at") is not None or run["status"] == "stopping":
                self._update_attempt(run["id"], int(run["quota_attempt"]), status="stopped", ended_at=_m().time.time())
                self._update_batch_item_for_run(run["id"], "stopped")
                continue
            if run.get("started_at") is not None or run.get("worker_container"):
                continue
            connection = _m().get_db()
            try:
                row = connection.execute("SELECT * FROM accounts WHERE id=?", (run["account_id"],)).fetchone()
            finally:
                connection.close()
            if row is None or not _m()._account_is_available(dict(row)):
                self._update_attempt(run["id"], int(run["quota_attempt"]), status="failed", error="账号不存在或已停用", ended_at=_m().time.time())
                self._update_batch_item_for_run(run["id"], "failed")
                continue
            account = dict(row)
            task = {"id": run["task_id"], "prompt": run["prompt"], "timeout_sec": run["timeout_sec"],
                "claude_code_version": run["claude_code_version"], "claude_effort_level": run["claude_effort_level"],
                "quota_attempt": run["quota_attempt"], "model_override": (run["execution_model"]
                    if run["execution_model"] is not None else run["capture_model_override"]),
                "followup_plan_json": run["followup_plan_json"], "followup_timing_json": run["followup_timing_json"],
                "capture_full_http": run["run_kind"] == "capture", "capture_mode": run["capture_mode"],
                "capture_permission_mode": run["capture_permission_mode"]}
            self.submit(run["id"], account, task)

    def is_executing(self, run_id: str, attempt: int) -> bool:
        """
        查询代次是否仍在收口。

        :param run_id: 原 run ID
        :param attempt: 执行代次
        :return: 仍在执行或收口时返回 True
        """
        with self._execution_lock:
            return (run_id, attempt) in self._executing

    def _sem(self, account_id: int) -> threading.Semaphore:
        with self._sems_lock:
            if account_id not in self._sems:
                self._sems[account_id] = threading.Semaphore(_m().PER_ACCOUNT_CONCURRENCY)
            return self._sems[account_id]

    def submit(self, run_id: str, account: dict, task: dict) -> None:
        threading.Thread(
            target=self._execute,
            args=(run_id, dict(account), dict(task)),
            daemon=True,
        ).start()

    def submit_batch(self, batch_id: int) -> None:
        """
        后台启动一个批次调度线程。

        :param batch_id: task_batches.id
        :return: None
        """
        with self._batch_lock:
            t = self._batch_threads.get(batch_id)
            if t and t.is_alive():
                self._batch_restart.add(batch_id)
                return
            t = threading.Thread(target=self._execute_batch, args=(batch_id,), daemon=True)
            self._batch_threads[batch_id] = t
            t.start()

    def recover_active_batches(self) -> None:
        """恢复 v3 服务重启前仍启用的活动批次，不恢复暂停或已结束批次。

        :return: None；原 item 状态和计划投放时间保持
        """
        connection = _m().get_db()
        try:
            batches = connection.execute(
                "SELECT b.id FROM task_batches b JOIN accounts a ON a.id=b.account_id "
                "WHERE b.status='active' AND b.deleted_at IS NULL AND a.enabled=1 AND a.deleted_at IS NULL",
            ).fetchall()
        finally:
            connection.close()
        for batch in batches:
            self.submit_batch(int(batch["id"]))

    def _execute_batch(self, batch_id: int) -> None:
        try:
            conn = _m().get_db()
            try:
                batch_row = conn.execute(
                    "SELECT * FROM task_batches WHERE id=? AND deleted_at IS NULL",
                    (batch_id,),
                ).fetchone()
                if not batch_row:
                    return
                account_row = conn.execute(
                    "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL",
                    (batch_row["account_id"],),
                ).fetchone()
                if not account_row:
                    self._pause_batch_for_unavailable_account(batch_id)
                    return
                items = conn.execute(
                    "SELECT bi.*, t.no AS topic_no, t.title, t.description "
                    "FROM task_batch_items bi JOIN topics t ON bi.topic_id=t.id "
                    "WHERE bi.batch_id=? AND bi.status IN ('pending','paused') ORDER BY bi.id",
                    (batch_id,),
                ).fetchall()
                batch = dict(batch_row)
                account = dict(account_row)
            finally:
                conn.close()

            # 重启恢复不能跳过此前保存的投放间隔；仍由原状态检查处理暂停和停止。
            if _m().V3_ENABLED and batch.get("next_launch_at") and batch["next_launch_at"] > _m().time.time():
                if not self._sleep_batch_delay(batch_id, batch["next_launch_at"] - _m().time.time()):
                    return
            connection = _m().get_db()
            try:
                active_runs = [row["id"] for row in connection.execute("SELECT id FROM runs WHERE batch_id=? "
                    "AND deleted_at IS NULL AND status IN ('queued','running','stopping','quota_wait')", (batch_id,))]
            finally:
                connection.close()
            for idx, item_row in enumerate(items):
                current = self._get_batch_status(batch_id)
                if current != "active":
                    break
                account = self._wait_batch_window(batch_id, account)
                if account is None:
                    break
                if _m().quota_guard:
                    _m().quota_guard.consume(account)
                    if (
                        _m().quota_guard.snapshot(account)["blocked"]
                        or _m().quota_guard.policy_snapshot(account, "normal")["blocked"]
                    ):
                        self._wait_batch_quota(batch_id, account)
                        break
                # 先投满并发窗口；之后每次等一个 run 收口再按随机间隔投放下一项。
                if len(active_runs) >= int(batch.get("concurrency") or 2):
                    self._wait_any_run_finished(active_runs)
                    if self._get_batch_status(batch_id) != "active":
                        break
                if idx >= int(batch.get("concurrency") or 2):
                    delay = self._random_batch_delay(batch)
                    if delay > 0:
                        self._set_batch_next_launch(batch_id, _m().time.time() + delay)
                        if not self._sleep_batch_delay(batch_id, delay):
                            break
                account = self._wait_batch_window(batch_id, account)
                if account is None:
                    break
                item = dict(item_row)
                run_id = uuid.uuid4().hex[:12]
                created = self._create_batch_task_and_run(batch, account, item, run_id)
                if created is None:
                    if self._get_batch_status(batch_id) != "active":
                        break
                    continue
                task_id, claude_code_version, claude_effort_level = created
                task = {
                    "id": task_id,
                    "prompt": item["prompt"],
                    "timeout_sec": batch["timeout_sec"],
                    "batch_id": batch_id,
                    "topic_id": item["topic_id"],
                    "claude_code_version": claude_code_version,
                    "claude_effort_level": claude_effort_level,
                }
                self.submit(run_id, account, task)
                active_runs.append(run_id)

            self._wait_all_runs_finished(active_runs)
            self._finish_batch_when_done(batch_id)
        finally:
            with self._batch_lock:
                if self._batch_threads.get(batch_id) is threading.current_thread():
                    self._batch_threads.pop(batch_id, None)
                    should_restart = batch_id in self._batch_restart
                    self._batch_restart.discard(batch_id)
                    if should_restart and self._get_batch_status(batch_id) == "active":
                        t = threading.Thread(target=self._execute_batch, args=(batch_id,), daemon=True)
                        self._batch_threads[batch_id] = t
                        t.start()

    @scheduled_activity
    def _create_batch_task_and_run(
        self, batch: dict, account: dict, item: dict, run_id: str
    ) -> Optional[tuple[int, str, str]]:
        """
        为批次 item 创建兼容旧 runs 的 task + run。

        :param batch: task_batches 行
        :param account: accounts 行
        :param item: task_batch_items 行
        :param run_id: 新 run id
        :return: `(task_id, claude_code_version, claude_effort_level)`；批次不可执行时返回 None
        """
        claude_effort_level = _m().effective_runtime_effort()
        candidates = item.get("followup_candidates_json")
        plan = encode_followups(_m().sample_followups(decode_followups(candidates)))
        timing = _m().sample_followup_timing(decode_followups(plan), batch["timeout_sec"], _m().TIMEOUT_WRAPUP_SEC)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    current_batch = conn.execute(
                        "SELECT status FROM task_batches WHERE id=? AND deleted_at IS NULL",
                        (batch["id"],),
                    ).fetchone()
                    current_item = conn.execute(
                        "SELECT status FROM task_batch_items WHERE id=?",
                        (item["id"],),
                    ).fetchone()
                    current_account = _m()._get_available_account(conn, int(account["id"]))
                    if (
                        not current_batch
                        or current_batch["status"] != "active"
                        or not current_item
                        or current_item["status"] not in ("pending", "paused")
                    ):
                        return None
                    if not current_account:
                        conn.execute(
                            "UPDATE task_batches SET status='paused', next_launch_at=NULL, "
                            "updated_at=julianday('now') WHERE id=? AND status='active'",
                            (batch["id"],),
                        )
                        return None
                    claude_code_version, version_source = _m()._resolve_account_cli_version(dict(current_account))
                    cur = conn.execute(
                        "INSERT INTO tasks(topic_no, title, prompt, account_id, batch_id, "
                        "topic_id, timeout_sec, repeat_n, followup_candidates_json) VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            item["topic_no"],
                            item["title"],
                            item["prompt"],
                            account["id"],
                            batch["id"],
                            item["topic_id"],
                            batch["timeout_sec"],
                            1,
                            candidates or "[]",
                        ),
                    )
                    task_id = int(cur.lastrowid)
                    conn.execute(
                        "INSERT INTO runs(id, task_id, account_id, batch_id, topic_id, status, "
                        "claude_code_version, claude_code_version_source, claude_effort_level, followup_plan_json, followup_timing_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run_id,
                            task_id,
                            account["id"],
                            batch["id"],
                            item["topic_id"],
                            "queued",
                            claude_code_version,
                            version_source,
                            claude_effort_level,
                            plan,
                            timing,
                        ),
                    )
                    conn.execute(
                        "UPDATE task_batch_items SET task_id=?, run_id=?, status='queued', "
                        "updated_at=julianday('now') WHERE id=?",
                        (task_id, run_id, item["id"]),
                    )
                    return task_id, claude_code_version, claude_effort_level
            finally:
                conn.close()



    def _pause_batch_for_unavailable_account(self, batch_id: int) -> None:
        """
        账号被删除或停用后暂停批次，避免后台继续投放新 run。

        :param batch_id: task_batches.id
        :return: None
        """
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE task_batches SET status='paused', next_launch_at=NULL, "
                        "updated_at=julianday('now') WHERE id=? AND status='active'",
                        (batch_id,),
                    )
            finally:
                conn.close()

    def _get_batch_status(self, batch_id: int) -> str:
        conn = _m().get_db()
        try:
            row = conn.execute(
                "SELECT status FROM task_batches WHERE id=?",
                (batch_id,),
            ).fetchone()
            return row["status"] if row else "deleted"
        finally:
            conn.close()

    def _random_batch_delay(self, batch: dict) -> int:
        low = max(0, int(batch.get("interval_min_sec") or 0))
        high = max(0, int(batch.get("interval_max_sec") or 0))
        if high < low:
            high = low
        if high <= 0:
            return 0
        return random.randint(low, high)

    def _set_batch_next_launch(self, batch_id: int, next_launch_at: float) -> None:
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE task_batches SET next_launch_at=?, updated_at=julianday('now') WHERE id=?",
                        (next_launch_at, batch_id),
                    )
            finally:
                conn.close()

    def _sleep_batch_delay(self, batch_id: int, delay: int) -> bool:
        """
        按秒等待批次间隔，让暂停操作不必等完整随机间隔结束才生效。

        :param batch_id: task_batches.id
        :param delay: 需要等待的秒数
        :return: 等待结束后批次仍为 active 时返回 True
        """
        deadline = _m().time.time() + max(0, delay)
        while _m().time.time() < deadline:
            if self._get_batch_status(batch_id) != "active":
                return False
            _m().time.sleep(min(1, max(0, deadline - _m().time.time())))
        return self._get_batch_status(batch_id) == "active"

    def _finish_batch_when_done(self, batch_id: int) -> None:
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT COUNT(*) AS n FROM task_batch_items "
                        "WHERE batch_id=? AND status IN ('pending','paused','queued','running','quota_wait')",
                        (batch_id,),
                    ).fetchone()
                    status = "done" if row and row["n"] == 0 else "active"
                    conn.execute(
                        "UPDATE task_batches SET status=?, next_launch_at=NULL, "
                        "updated_at=julianday('now') WHERE id=? AND status='active'",
                        (status, batch_id),
                    )
            finally:
                conn.close()

    def _wait_any_run_finished(self, run_ids: list[str]) -> None:
        """
        等待活跃 run 列表里至少一个结束，并原地移除已结束项。

        :param run_ids: 活跃 run id 列表
        :return: None
        """
        while run_ids:
            statuses = self._get_run_statuses(run_ids)
            if any(status == "quota_wait" for status in statuses.values()):
                # 其它已在途执行由各自线程收口；批次等待不能占住一个永久等终态的调度线程。
                run_ids.clear()
                return
            done = [rid for rid in run_ids if statuses.get(rid) in _m()._TERMINAL_RUN_STATUSES or statuses.get(rid) == "quota_wait"]
            if done:
                for rid in done:
                    run_ids.remove(rid)
                return
            _m().time.sleep(2)

    def _wait_all_runs_finished(self, run_ids: list[str]) -> None:
        """
        等待批次投放出的所有 run 结束。

        :param run_ids: run id 列表
        :return: None
        """
        while run_ids:
            self._wait_any_run_finished(run_ids)

    def _get_run_statuses(self, run_ids: list[str]) -> dict[str, str]:
        if not run_ids:
            return {}
        placeholders = ",".join("?" for _ in run_ids)
        conn = _m().get_db()
        try:
            rows = conn.execute(
                f"SELECT id, status FROM runs WHERE id IN ({placeholders})",
                run_ids,
            ).fetchall()
            return {r["id"]: r["status"] for r in rows}
        finally:
            conn.close()

    @scheduled_activity
    def _execute(self, run_id: str, account: dict, task: dict) -> None:
        attempt = int(task.get("quota_attempt") or 0)
        with self._execution_lock:
            if (run_id, attempt) in self._executing:
                return
            self._executing.add((run_id, attempt))
        sem = self._sem(account["id"])
        sem_acquired = False
        deferred_for_window = False
        sid: Optional[str] = None
        wid: Optional[str] = None
        managed_refresh_stop = threading.Event()
        managed_refresh_thread: Optional[threading.Thread] = None
        attempt = int(task.get("quota_attempt") or 0)
        source = _m()._quota_source(run_id, attempt)
        try:
            flows_path = _m().FLOWS_DIR / account["name"] / str(task["id"]) / run_id
            capture_full_http = bool(task.get("capture_full_http"))
            initial_state = self._get_run_state(run_id)
            if initial_state and initial_state.get('run_kind') == 'project_review' and _m().account_runtime:
                flows_path = _m().account_runtime.reviews.root_for_run(run_id) / 'flows'
            task = dict(task, followup_plan_json=(initial_state or {}).get("followup_plan_json"),
                followup_timing_json=(initial_state or {}).get("followup_timing_json"))
            if not initial_state or initial_state.get("deleted_at") is not None:
                return
            if int(initial_state.get("quota_attempt") or 0) != attempt:
                return
            if initial_state["status"] in ("stopping", "stopped"):
                self._update_batch_item_for_run(run_id, "stopped")
                return
            ready_account = self._wait_run_window(run_id, account, attempt)
            if ready_account is None:
                return
            account = ready_account
            if _m().quota_guard and _m()._execution_workload(initial_state.get("run_kind")) is not None:
                _m().quota_guard.consume(account)
                if _m().quota_guard.policy_snapshot(account, _m()._execution_workload(initial_state["run_kind"]), source)["blocked"]:
                    if not initial_state.get("quota_identity"):
                        self._update_attempt(
                            run_id,
                            attempt,
                            quota_identity=_m()._quota_identity(account),
                        )
                    self._mark_quota_wait(run_id, account, attempt)
                    return
            sem.acquire()
            sem_acquired = True
            with _m()._oauth_owner_lock(str(account["name"])):
                conn = _m().get_db()
                try:
                    current_account_row = _m()._get_available_account(conn, int(account["id"]))
                    if not current_account_row:
                        self._update_attempt(
                            run_id, attempt,
                            status="failed",
                            error="账号不存在或已停用",
                            ended_at=_m().time.time(),
                        )
                        self._update_batch_item_for_run(run_id, "failed")
                        return
                    account = dict(current_account_row)
                finally:
                    conn.close()
                current = self._get_run_state(run_id)
                if (not current or current["status"] != "queued" or current.get("stop_requested_at")
                        or int(current.get("quota_attempt") or 0) != attempt):
                    return
                task['claude_code_version'] = _m()._ensure_run_claude_code_version(current)
                if _m().quota_guard and _m().quota_guard._cancel_changed_identity(current, account):
                    return
                if _m().quota_guard and not current.get("quota_identity"):
                    self._update_attempt(run_id, attempt, quota_identity=_m()._quota_identity(account))
                if _m().login_manager and _m().login_manager.has_active_name(str(account["name"])):
                    if self._update_attempt(run_id, attempt, status="failed", error="账号正在重新授权，请完成后再次运行", ended_at=_m().time.time()):
                        self._update_batch_item_for_run(run_id, "failed")
                    return
                conn = _m().get_db()
                try:
                    parent_task = conn.execute("SELECT deleted_at FROM tasks WHERE id=?", (task["id"],)).fetchone()
                    parent_batch = conn.execute("SELECT status,deleted_at FROM task_batches WHERE id=?", (current["batch_id"],)).fetchone() if current["batch_id"] else None
                finally:
                    conn.close()
                if (not parent_task or parent_task["deleted_at"] is not None
                        or (parent_batch and (parent_batch["deleted_at"] is not None or parent_batch["status"] not in ("active", "quota_wait")))
                        or (current["run_kind"] == "warmup" and not account.get("warmup_enabled"))):
                    if self._update_attempt(run_id, attempt, status="stopped", ended_at=_m().time.time()):
                        self._update_batch_item_for_run(run_id, "stopped")
                    return
                policy = _m()._account_run_window(account)
                if not policy["allowed"] or (current["run_kind"] in PROJECT_RUN_KINDS and
                        (not _m().project_iterations or not _m().project_iterations.execution_allowed(run_id))):
                    self._update_attempt(run_id, attempt, window_wait_until=(policy.get("next_open_at") or 0) if not policy["allowed"] else None)
                    deferred_for_window = True
                    return
                # 首次进入启动流程即固化模型；自动恢复读取原 run 的快照。
                model = current.get("execution_model")
                if model is None:
                    model = (task.get("model_override") or "") if capture_full_http else _m().effective_runtime_model()
                    self._update_attempt(run_id, attempt, execution_model=model)
                task["model_override"] = model
                task["warmup"] = current.get("run_kind") == "warmup"
                workload = (
                    _m()._execution_workload(current["run_kind"])
                )
                if _m().quota_guard and not _m().quota_guard.admit(
                    account,
                    source,
                    workload=workload,
                ):
                    state = _m().quota_guard.snapshot(account)
                    if state.get("account_error"):
                        self._update_attempt(run_id, attempt, status="auth_failed", error=state["message"], ended_at=_m().time.time())
                        self._update_batch_item_for_run(run_id, "auth_failed")
                    else:
                        self._mark_quota_wait(run_id, account, attempt)
                    return
                if attempt > 0:
                    task["resume_session_id"] = _m()._find_latest_claude_session_id(run_id)
                if account.get("cc2api_account_id") is not None:
                    timeout_sec = max(60, int(task.get("timeout_sec") or 1800))
                    try:
                        _m()._sync_bound_account_credentials_locked(account, timeout_sec + 600)
                    except Exception as exc:
                        error = _m()._redact_cc2api_error(exc)
                        if _m().quota_guard and "invalid_grant" in error:
                            _m().quota_guard.record_auth_failure(account, "invalid_grant")
                        self._update_attempt(
                            run_id, attempt,
                            status="failed",
                            error=error,
                            ended_at=_m().time.time(),
                        )
                        self._update_batch_item_for_run(run_id, "failed")
                        if _m().warmup_scheduler:
                            _m().warmup_scheduler.handle_run_sync_failure(run_id, account, exc)
                        return
                # 同步凭据可能跨过边界，此时尚未发起执行，仍应回到原队列等待。
                policy = _m()._account_run_window(account)
                if not policy["allowed"] or (current["run_kind"] in PROJECT_RUN_KINDS and
                        (not _m().project_iterations or not _m().project_iterations.execution_allowed(run_id))):
                    self._update_attempt(run_id, attempt, window_wait_until=(policy.get("next_open_at") or 0) if not policy["allowed"] else None)
                    deferred_for_window = True
                    return
                if not self._update_attempt(
                    run_id,
                    attempt,
                    status="running",
                    window_wait_until=None,
                    started_at=_m().time.time(),
                    workspace_dir=str(_m().WORKSPACES_DIR / run_id),
                    flows_dir=str(flows_path),
                    capture_summary_path=str(flows_path / "capture_index.json") if capture_full_http else None,
                ):
                    return
                if _m().warmup_scheduler:
                    _m().warmup_scheduler.handle_run_started(run_id)
                try:
                    sid, wid = self.runner.start_run(run_id, account, task)
                except Exception as exc:
                    if _m().V3_ENABLED and isinstance(exc, RuntimeBusy) and not task.get("warmup"):
                        state = _m().quota_guard.snapshot(account) if _m().quota_guard else {}
                        policy = _m().quota_guard.policy_snapshot(account, "normal", source) if _m().quota_guard else {}
                        if state.get("blocked") or policy.get("blocked"):
                            _m().quota_guard.release(account, source, unstarted=True)
                            self._mark_quota_wait(run_id, account, attempt)
                        else:
                            self._update_attempt(run_id, attempt, status="queued", started_at=None, ended_at=None,
                                worker_container=None, sidecar_container=None, error=str(exc))
                            deferred_for_window = True
                        return
                    deferred = bool(task.get("warmup") and isinstance(exc, RuntimeBusy))
                    self._update_attempt(
                        run_id, attempt,
                        status="stopped" if deferred else "failed",
                        error="养号顺延：" + str(exc) if deferred else str(exc),
                        ended_at=_m().time.time(),
                    )
                    self._update_batch_item_for_run(run_id, "failed")
                    return
                self._update_attempt(run_id, attempt, sidecar_container=sid, worker_container=wid)
            try:
                if account.get("cc2api_account_id") is not None or current.get('run_kind') == 'project_review':
                    managed_refresh_thread = threading.Thread(
                        target=self.runner.watch_managed_oauth_refresh,
                        args=(run_id, account, managed_refresh_stop, wid),
                        daemon=True,
                    )
                    managed_refresh_thread.start()
                run_state = self._get_run_state(run_id)
                if run_state and run_state["status"] in ("stopping", "stopped"):
                    self.runner.persist_worker_profile(wid)
                    self.runner.cleanup(sid, wid)
                    self._update_attempt(run_id, attempt, status="stopped", ended_at=_m().time.time())
                    self._update_batch_item_for_run(run_id, "stopped")
                    return
                exit_code = self.runner.wait_worker(wid)
                if _m().quota_guard:
                    # 先消费最后的本地观察，再发布终态，让批次看到本次执行产生的额度。
                    _m().quota_guard.consume(account)
                run_state = self._get_run_state(run_id)
                if (run_state and run_state["status"] in _m()._TERMINAL_RUN_STATUSES
                        and run_state.get("stop_requested_at") is not None):
                    # 兼容已持久化的停止终态，只补实际退出码，保留原原因和结束时刻。
                    with _m()._db_lock:
                        connection = _m().get_db()
                        try:
                            with connection:
                                connection.execute("UPDATE runs SET exit_code=? WHERE id=? AND quota_attempt=? "
                                    "AND status=? AND stop_requested_at IS NOT NULL",
                                    (exit_code, run_id, attempt, run_state["status"]))
                        finally:
                            connection.close()
                    return
                if run_state and run_state["status"] in ("stopping", "stopped"):
                    status = "stopped"
                elif exit_code == 0:
                    status = "success"
                elif exit_code == 124:
                    status = "timeout"
                elif exit_code == 42:
                    status = "auth_failed"
                else:
                    status = "failed"
                worker_status = self.runner.read_worker_status(run_id)
                error = worker_status.get("error") if isinstance(worker_status.get("error"), str) else None
                status_hint = worker_status.get("status")
                if status != "stopped" and (exit_code == 43 or status_hint == "quota_wait"):
                    if _m().quota_guard:
                        _m().quota_guard.record_control_state(account, source, worker_status)
                    if _m().quota_guard and error and error.startswith("被动识别额度耗尽:"):
                        _m().quota_guard.record_worker_limit(account, error.split(":", 1)[1])
                    self._mark_quota_wait(run_id, account, attempt)
                    return
                if status_hint == "auth_failed" and status != "stopped":
                    status = "auth_failed"
                    error = error or "OAuth 认证失败"
                    if _m().quota_guard and ("account_on_hold" in error or "invalid_grant" in error):
                        _m().quota_guard.record_auth_failure(account, "account_on_hold" if "account_on_hold" in error else "invalid_grant")
                elif status_hint in ("failed", "timeout") and status != "stopped":
                    status = status_hint
                update_fields = {
                    "status": status,
                    "exit_code": exit_code,
                    "ended_at": _m().time.time(),
                }
                if error and status not in ("success", "stopped"):
                    update_fields["error"] = error
                if self._update_attempt(run_id, attempt, **update_fields):
                    self._update_batch_item_for_run(run_id, status)
            except Exception as e:
                run_state = self._get_run_state(run_id)
                status = "stopped" if run_state and run_state["status"] in ("stopping", "stopped") else "failed"
                self._update_attempt(run_id, attempt, status=status, error=str(e), ended_at=_m().time.time())
                self._update_batch_item_for_run(run_id, status)
            finally:
                managed_refresh_stop.set()
                if managed_refresh_thread and managed_refresh_thread.is_alive():
                    managed_refresh_thread.join(timeout=2)
                self.runner.persist_worker_profile(wid)
                self.runner.cleanup(sid, wid)
                if wid and _m().quota_guard:
                    _m().quota_guard.consume(account)
                # 节点停止回执已经冻结本次产物；本机路径继续沿原额度归档合同。
                if (self._get_run_state(run_id) or {}).get("status") == "quota_wait" and not (
                        _m().cluster_runner and _m().cluster_runner.for_run(run_id) is not None):
                    archive = (_m().account_runtime.run_artifact_path(run_id, "status.json").parent / "quota"
                        if _m().account_runtime else _m().WORKSPACES_DIR / run_id / ".quota") / f"attempt-{attempt}"
                    archive.mkdir(parents=True, exist_ok=True)
                    names = (("status.json", "status.json"), ("transcript.log", "transcript.log")) if _m().account_runtime else (
                        (".bench-status.json", ".bench-status.json"), (".bench-transcript.log", ".bench-transcript.log"))
                    for source_name, target_name in names:
                        path = _m().account_runtime.run_artifact_path(run_id, source_name) if _m().account_runtime else _m().WORKSPACES_DIR / run_id / source_name
                        if path.exists():
                            shutil.copy2(path, archive / target_name)
        finally:
            try:
                if _m().quota_guard:
                    _m().quota_guard.release(account, source, unstarted=deferred_for_window)
                if _m().warmup_scheduler:
                    _m().warmup_scheduler.handle_run_terminal(run_id, account.get("cc2api_account_id"))
            finally:
                if sem_acquired:
                    sem.release()
                with self._execution_lock:
                    self._executing.discard((run_id, attempt))
                current_project_run = self._get_run_state(run_id)
                if (_m().project_iterations and current_project_run and current_project_run["run_kind"] in PROJECT_RUN_KINDS
                        and current_project_run["status"] in _m()._TERMINAL_RUN_STATUSES | {"quota_wait"}):
                    cleanup_error = None
                    try:
                        self.runner.cleanup_quota_run(run_id)
                        if _m().account_runtime and _m().project_iterations.run_context(run_id).get("workspace_relative"):
                            remote = _m().cluster_runner.for_run(run_id) if _m().cluster_runner else None
                            directory = (_m().BENCH_DATA/'missing-run-session'/run_id if remote is not None
                                else _m().account_runtime.run_session_path(run_id))
                            _m().project_iterations.record_native_end(run_id,directory)
                    except Exception as error:
                        cleanup_error = "原执行未能严格收口：" + type(error).__name__
                    _m().project_iterations.execution_released(run_id, attempt, cleanup_error)
                if deferred_for_window and not self._window_stop.is_set():
                    # 先释放账号资源和本代去重标记，再由同一执行进入时间等待。
                    if not self._window_stop.wait(0.5):
                        self.submit(run_id, account, task)

    def _wait_batch_quota(self, batch_id: int, account: dict) -> None:
        state = _m().quota_guard.snapshot(account)
        if not state.get("blocked"):
            policy = _m().quota_guard.policy_snapshot(account, "normal", quota_state=state)
            if policy["blocked"]:
                state = {**state, **{
                    "resume_at": policy["resume_at"],
                    "message": policy["message"],
                }}
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if _m().account_runtime:
                        conn.execute("UPDATE task_batches SET status='quota_wait' "
                                     "WHERE id=? AND status='active'", (batch_id,))
                    else:
                        conn.execute("UPDATE task_batches SET status='quota_wait',next_launch_at=? "
                                     "WHERE id=? AND status='active'", (state["resume_at"], batch_id))
            finally:
                conn.close()

    def _update_attempt(self, run_id: str, attempt: int, **fields) -> bool:
        if not fields:
            return False
        cols = ", ".join(f"{key}=?" for key in fields)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    cur = conn.execute(f"UPDATE runs SET {cols} WHERE id=? AND quota_attempt=? "
                                       "AND status IN ('queued','running','stopping') AND deleted_at IS NULL "
                                       "AND (stop_requested_at IS NULL OR ?='stopped')",
                                       [*fields.values(), run_id, attempt, fields.get("status")])
                    return cur.rowcount == 1
            finally:
                conn.close()

    def _mark_quota_wait(self, run_id: str, account: dict, attempt: int) -> None:
        state = _m().quota_guard.snapshot(account) if _m().quota_guard else {}
        if state.get("account_error"):
            if self._update_attempt(run_id, attempt, status="auth_failed", error=state["message"], ended_at=_m().time.time()):
                self._update_batch_item_for_run(run_id, "auth_failed")
            return
        resume_at = state.get("resume_at")
        current = self._get_run_state(run_id) or {}
        if _m().quota_guard and not state.get("blocked"):
            workload = _m()._execution_workload(current.get("run_kind"))
            if workload in ("normal", "warmup"):
                policy = _m().quota_guard.policy_snapshot(account, workload)
                if policy["enabled"] and (
                    workload == "warmup" or policy["blocked"]
                ):
                    fallback = "等待原养号会话恢复" if workload == "warmup" else "等待任务额度更新"
                    state = {
                        **state,
                        "message": policy["message"] or fallback,
                        "resume_at": policy["resume_at"],
                    }
                resume_at = state["resume_at"]
        if current.get("run_kind") == "capture" and resume_at is not None:
            resume_at = max(resume_at, _m().time.time() + 900)
        if not self._update_attempt(run_id, attempt, status="quota_wait", ended_at=None,
                                    quota_identity=current.get("quota_identity") or _m()._quota_identity(account),
                                    quota_resume_at=resume_at, error=state.get("message") or "额度耗尽，等待可信恢复时间"):
            return
        self._update_batch_item_for_run(run_id, "quota_wait")
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute("UPDATE task_batches SET status='quota_wait',next_launch_at=?,updated_at=julianday('now') "
                                 "WHERE id=(SELECT batch_id FROM runs WHERE id=?) AND status='active'", (resume_at, run_id))
                    conn.execute("UPDATE accounts SET warmup_last_status='quota_wait',warmup_next_run_at=?,warmup_last_error=? "
                                 "WHERE id=? AND warmup_enabled=1 AND warmup_last_run_id=?",
                                 (resume_at, state.get("message"), account["id"], run_id))
            finally:
                conn.close()

    def _update(self, run_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        params = list(fields.values()) + [run_id]
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute(f"UPDATE runs SET {cols} WHERE id=?", params)
            finally:
                conn.close()

    def _get_run_state(self, run_id: str) -> Optional[dict]:
        conn = _m().get_db()
        try:
            row = conn.execute(
                "SELECT * FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _update_batch_item_for_run(self, run_id: str, status: str) -> None:
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if status == "stopped":
                        conn.execute(
                            "UPDATE task_batch_items SET status=?, updated_at=julianday('now') "
                            "WHERE run_id=? AND status!='paused'",
                            (status, run_id),
                        )
                        return
                    conn.execute(
                        "UPDATE task_batch_items SET status=?, updated_at=julianday('now') "
                        "WHERE run_id=?",
                        (status, run_id),
                    )
            finally:
                conn.close()


class WarmupScheduler:
    """兼容账号养号入口，v3 委托独立工程引擎，旧环境保留 worker 调度。"""

    def __init__(self, scheduler: Scheduler) -> None:
        """
        初始化养号调度器。

        :param scheduler: 现有真实 run 调度器
        :return: None
        """
        self.scheduler = scheduler
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """
        仅在旧环境恢复养号并启动扫描，v3 使用工程引擎自己的计划。

        :return: None
        """
        if _m().V3_ENABLED or isinstance(_m().warmup_pi_service, ProjectsService):
            return
        if self._thread and self._thread.is_alive():
            return
        self._recover_stale_runs()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """
        请求养号后台线程停止。

        :return: None
        """
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def trigger_account(self, account_id: int, require_due: bool = False) -> dict:
        """
        v3 委托独立工程空间，旧环境才创建题库 task/run。

        :param account_id: bench accounts.id
        :param require_due: 是否要求 `warmup_next_run_at` 已到期
        :return: 是否启动、真实工程 work_id，或旧环境 run_id。
        """
        if isinstance(_m().warmup_pi_service, ProjectsService):
            view = _m().warmup_pi_service.start(account_id, scheduled=require_due)
            agent = next((item for item in view['agents'] if item['account_id'] == account_id), None)
            return {'started': bool(agent and agent['controller_active']), 'engine': 'projects',
                'work_id': (agent.get('work') or {}).get('id') if agent else None,
                'status': agent.get('status') if agent else None, 'message': agent.get('message') if agent else None}
        if _m().V3_ENABLED:
            raise ValueError('工程养号服务尚未就绪，不会回退到题库执行')
        connection = _m().get_db()
        try:
            row = _m()._get_available_account(connection, account_id)
        finally:
            connection.close()
        if row:
            policy = _m()._account_run_window(dict(row))
            if not policy["allowed"]:
                return {"started": False, "run_id": None, "run_window": policy}
        if _m().account_runtime:
            connection = _m().get_db()
            try:
                row = _m()._get_available_account(connection, account_id)
                candidate = dict(row) if row else None
                formal = connection.execute("SELECT 1 FROM runs WHERE account_id=? AND run_kind!='warmup' "
                    "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1", (account_id,)).fetchone()
            finally:
                connection.close()
            with _m().account_runtime.lock:
                busy = bool(formal) or any(job["row"]["account_id"] == account_id for job in _m().account_runtime.jobs.values())
            if candidate and candidate.get("cc2api_account_id") is not None and not busy:
                try:
                    snapshot = _m().cc2api_client._request("GET", f"/admin/runtime/accounts/{candidate['cc2api_account_id']}/lease")
                    busy = bool(snapshot["lease"])
                except Exception:
                    busy = True
            if busy:
                connection = _m().get_db()
                try:
                    with connection:
                        connection.execute("UPDATE accounts SET warmup_next_run_at=?,warmup_last_status='scheduled' "
                            "WHERE id=? AND warmup_enabled=1", (_m().time.time() + 60, account_id))
                finally:
                    connection.close()
                return {"started": False, "run_id": None}
        if _m().quota_guard:
            conn = _m().get_db()
            try:
                row = _m()._get_available_account(conn, account_id)
                candidate = dict(row) if row else None
                active = conn.execute("SELECT 1 FROM runs WHERE account_id=? AND run_kind='warmup' "
                                      "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1", (account_id,)).fetchone()
            finally:
                conn.close()
            if active:
                return {"started": False, "run_id": None}
            if candidate and candidate.get("warmup_enabled") and (_m().account_runtime or candidate.get("cc2api_account_id") is not None):
                _m().quota_guard.consume(candidate)
                state = _m().quota_guard.snapshot(candidate)
                warmup_state = _m().quota_guard.warmup_snapshot(candidate)
                if not state["blocked"] and warmup_state["blocked"]:
                    state = {**state, "blocked": True, "resume_at": warmup_state["resume_at"],
                             "message": warmup_state["message"]}
                if state["blocked"] or state.get("recovery_source"):
                    with _m()._db_lock:
                        conn = _m().get_db()
                        try:
                            with conn:
                                conn.execute("UPDATE accounts SET warmup_last_status='quota_wait',warmup_next_run_at=?,warmup_last_error=? "
                                             "WHERE id=? AND warmup_enabled=1", (state["resume_at"], state["message"], account_id))
                        finally:
                            conn.close()
                    return {"started": False, "run_id": None}
        account = self._claim_account(account_id, require_due)
        if not account:
            return {"started": False, "run_id": None}
        try:
            if account.get("cc2api_account_id") is not None:
                _m()._sync_bound_account_credentials(account, 2400)
        except Exception as exc:
            self._record_sync_failure(account, exc)
            return {"started": False, "run_id": None}

        topic = self._select_topic(account_id)
        if not topic:
            self._pause_account(
                account,
                "题库没有可用题目，养号已暂停",
            )
            return {"started": False, "run_id": None}

        conn = _m().get_db()
        try:
            recent_fingerprints = _m()._load_recent_topic_prompt_fingerprints(conn)
        finally:
            conn.close()
        prompt = _m().build_topic_prompt(topic, "natural", recent_fingerprints)
        created = self._create_task_and_run(account, topic, prompt)
        if not created:
            return {"started": False, "run_id": None}
        run_id, task_id, claude_code_version, claude_effort_level = created
        task = {
            "id": task_id,
            "prompt": prompt,
            "timeout_sec": 1800,
            "topic_id": topic["id"],
            "claude_code_version": claude_code_version,
            "claude_effort_level": claude_effort_level,
        }
        self.scheduler.submit(run_id, account, task)
        return {"started": True, "run_id": run_id, "task_id": task_id}

    def handle_run_started(self, run_id: str) -> None:
        """
        把已进入真实执行链路的养号 run 同步到账号最近状态。

        :param run_id: runs.id
        :return: None
        """
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    run_row = conn.execute(
                        "SELECT account_id, run_kind, status FROM runs WHERE id=?",
                        (run_id,),
                    ).fetchone()
                    if (
                        not run_row
                        or run_row["run_kind"] != "warmup"
                        or run_row["status"] != "running"
                    ):
                        return
                    if _m()._warmup_engine_taken_over(run_row['account_id'], connection=conn):
                        return
                    conn.execute(
                        "UPDATE accounts SET warmup_last_status='running' "
                        "WHERE id=? AND warmup_enabled=1 AND warmup_last_run_id=?",
                        (run_row["account_id"], run_id),
                    )
            finally:
                conn.close()

    def handle_run_sync_failure(
        self,
        run_id: str,
        account: dict,
        exc: Exception,
    ) -> None:
        """
        把养号 run 启动前的凭据同步失败写回账号调度状态。

        :param run_id: 同步失败的 runs.id
        :param account: worker 启动前锁内重读的 accounts 行
        :param exc: cc2api 同步异常
        :return: None
        """
        conn = _m().get_db()
        try:
            run_row = conn.execute(
                "SELECT account_id, run_kind FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
        finally:
            conn.close()
        if (
            not run_row
            or run_row["run_kind"] != "warmup"
            or int(run_row["account_id"]) != int(account["id"])
        ):
            return
        self._record_sync_failure(account, exc)

    def handle_run_terminal(
        self,
        run_id: str,
        expected_cc2api_account_id: Optional[int] = None,
    ) -> None:
        """
        在养号 run 终态后更新失败计数并安排下一次随机触发。

        :param run_id: runs.id
        :param expected_cc2api_account_id: 本次 run 启动时绑定的 cc2api 账号 ID
        :return: None
        """
        conn = _m().get_db()
        try:
            run_row = conn.execute(
                "SELECT id, account_id, run_kind, status, error FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
            if (
                not run_row
                or run_row["run_kind"] != "warmup"
                or run_row["status"] not in _m()._TERMINAL_RUN_STATUSES
            ):
                return
            run = dict(run_row)
        finally:
            conn.close()

        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if _m()._warmup_engine_taken_over(run['account_id'], connection=conn):
                        return
                    account_row = conn.execute(
                        "SELECT * FROM accounts WHERE id=?",
                        (run["account_id"],),
                    ).fetchone()
                    if not account_row:
                        return
                    account = dict(account_row)
                    if (
                        (not _m().account_runtime and account.get("cc2api_account_id") is None)
                        or account.get("warmup_last_run_id") != run_id
                    ):
                        return
                    if (
                        expected_cc2api_account_id is not None
                        and account["cc2api_account_id"] != expected_cc2api_account_id
                    ):
                        # run 进入终态后可能立即发生改绑；旧 run 不能把认证结果写到新绑定上。
                        return
                    current_last_status = str(account.get("warmup_last_status") or "")
                    currently_enabled = int(account.get("warmup_enabled") or 0) == 1
                    if current_last_status == run["status"] and (
                        account.get("warmup_next_run_at") is not None
                        or not currently_enabled
                    ):
                        return
                    if not currently_enabled and current_last_status in ("off", "paused"):
                        return
                    if (
                        current_last_status == "sync_failed"
                        and account.get("warmup_next_run_at") is not None
                    ):
                        # 排队后同步失败已经按临时故障安排短重试，不能再被普通 failed 终态覆盖。
                        return

                    if (run.get("error") or "").startswith("养号顺延："):
                        conn.execute("UPDATE accounts SET warmup_last_status='scheduled',warmup_next_run_at=?,warmup_last_error=NULL WHERE id=? AND warmup_enabled=1",
                            (_m().time.time() + 60, account["id"]))
                        return

                    auth_failures = int(account.get("warmup_auth_failures") or 0)
                    enabled = currently_enabled
                    error = _m()._redact_cc2api_error(run.get("error")) if run.get("error") else None
                    permanent_auth_error = bool(
                        run["status"] == "auth_failed"
                        and error
                        and _m()._cc2api_error_detail_is_permanent(error)
                    )
                    if permanent_auth_error:
                        auth_failures += 1
                        enabled = False
                        error = f"cc2api 凭据错误，养号已自动暂停：{error}"
                    elif run["status"] == "auth_failed":
                        auth_failures += 1
                        if auth_failures >= 3:
                            enabled = False
                            error = "连续 3 次养号认证失败，已自动暂停"
                    else:
                        auth_failures = 0
                    next_run_at = self._next_run_at(account) if enabled else None
                    last_status = run["status"] if enabled else "paused"
                    conn.execute(
                        "UPDATE accounts SET warmup_enabled=?, warmup_next_run_at=?, "
                        "warmup_last_status=?, warmup_last_error=?, warmup_auth_failures=? "
                        "WHERE id=? AND cc2api_account_id IS ?",
                        (
                            int(enabled),
                            next_run_at,
                            last_status,
                            error,
                            auth_failures,
                            account["id"],
                            account["cc2api_account_id"],
                        ),
                    )
            finally:
                conn.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(max(1.0, _m().WARMUP_SCHEDULER_TICK_SEC))

    def _tick(self) -> None:
        if _m().V3_ENABLED or isinstance(_m().warmup_pi_service, ProjectsService):
            return
        now = _m().time.time()
        conn = _m().get_db()
        try:
            rows = conn.execute(
                "SELECT id FROM accounts WHERE enabled=1 AND deleted_at IS NULL "
                "AND warmup_enabled=1 "
                "AND warmup_next_run_at IS NOT NULL AND warmup_next_run_at<=? ORDER BY id",
                (now,),
            ).fetchall()
            account_ids = [int(row["id"]) for row in rows]
        finally:
            conn.close()
        for account_id in account_ids:
            if self._stop.is_set():
                return
            try:
                self.trigger_account(account_id, require_due=True)
            except Exception:
                # 单账号异常不能中断其他账号扫描；具体错误在账号状态中收口。
                continue

    def _claim_account(self, account_id: int, require_due: bool) -> Optional[dict]:
        now = _m().time.time()
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if _m()._warmup_engine_taken_over(account_id, connection=conn):
                        return None
                    row = conn.execute(
                        "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL "
                        "AND warmup_enabled=1",
                        (account_id,),
                    ).fetchone()
                    if not row:
                        return None
                    account = dict(row)
                    next_run_at = account.get("warmup_next_run_at")
                    if require_due and (
                        next_run_at is None or float(next_run_at) > now
                    ):
                        return None
                    active = conn.execute(
                        "SELECT id, status FROM runs WHERE account_id=? AND run_kind='warmup' "
                        "AND status IN ('queued','running','stopping','quota_wait') "
                        "ORDER BY created_at DESC LIMIT 1",
                        (account_id,),
                    ).fetchone()
                    if active:
                        conn.execute(
                            "UPDATE accounts SET warmup_next_run_at=NULL, warmup_last_run_id=?, "
                            "warmup_last_status=? WHERE id=?",
                            (active["id"], active["status"], account_id),
                        )
                        return None
                    conn.execute(
                        "UPDATE accounts SET warmup_next_run_at=NULL, warmup_last_attempt_at=?, "
                        "warmup_last_status='preparing', warmup_last_error=NULL WHERE id=?",
                        (now, account_id),
                    )
                    account["warmup_next_run_at"] = None
                    account["warmup_last_attempt_at"] = now
                    return account
            finally:
                conn.close()

    def _select_topic(self, account_id: int) -> Optional[dict]:
        conn = _m().get_db()
        try:
            topics = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM topics WHERE enabled=1 AND deleted_at IS NULL ORDER BY id"
                ).fetchall()
            ]
            recent_rows = conn.execute(
                "SELECT topic_id FROM runs WHERE account_id=? AND run_kind='warmup' "
                "AND topic_id IS NOT NULL ORDER BY created_at DESC LIMIT 20",
                (account_id,),
            ).fetchall()
        finally:
            conn.close()
        if not topics:
            return None
        recent_ids = [int(row["topic_id"]) for row in recent_rows]
        recent_set = set(recent_ids)
        candidates = [topic for topic in topics if int(topic["id"]) not in recent_set]
        if not candidates and recent_ids:
            # 题库不足时缩小窗口，但只要存在第二题就仍避免连续重复。
            candidates = [topic for topic in topics if int(topic["id"]) != recent_ids[0]]
        return random.choice(candidates or topics)

    def _create_task_and_run(
        self,
        account: dict,
        topic: dict,
        prompt: str,
    ) -> Optional[tuple[str, int, str, str]]:
        """
        为养号创建 task 和 run，并保存已生成的 prompt。

        :param account: 已认领的账号行
        :param topic: 本次养号选择的 topic 行
        :param prompt: 已生成且将实际下发给 worker 的 prompt
        :return: `(run_id, task_id, claude_code_version, claude_effort_level)`；不可创建时返回 None
        """
        run_id = uuid.uuid4().hex[:12]
        claude_effort_level = _m().effective_runtime_effort()
        candidates = _m()._topic_followup_candidates(topic, None, "natural")
        plan = encode_followups(_m().sample_followups(decode_followups(candidates)))
        timing = _m().sample_followup_timing(decode_followups(plan), 1800, _m().TIMEOUT_WRAPUP_SEC)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if _m()._warmup_engine_taken_over(account['id'], connection=conn):
                        return None
                    current = conn.execute(
                        "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL "
                        "AND warmup_enabled=1 AND cc2api_account_id IS ?",
                        (account["id"], account["cc2api_account_id"]),
                    ).fetchone()
                    if not current:
                        return None
                    active = conn.execute(
                        "SELECT id FROM runs WHERE account_id=? AND run_kind='warmup' "
                        "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1",
                        (account["id"],),
                    ).fetchone()
                    if active:
                        return None
                    claude_code_version, version_source = _m()._resolve_account_cli_version(dict(current))
                    cur = conn.execute(
                        "INSERT INTO tasks(topic_no, title, prompt, account_id, topic_id, "
                        "timeout_sec, repeat_n, followup_candidates_json) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            topic["no"],
                            f"[warmup] {topic['title']}",
                            prompt,
                            account["id"],
                            topic["id"],
                            1800,
                            1,
                            candidates,
                        ),
                    )
                    task_id = int(cur.lastrowid)
                    conn.execute(
                        "INSERT INTO runs(id, task_id, account_id, topic_id, status, run_kind, "
                        "claude_code_version, claude_code_version_source, claude_effort_level, followup_plan_json, followup_timing_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run_id,
                            task_id,
                            account["id"],
                            topic["id"],
                            "queued",
                            "warmup",
                            claude_code_version,
                            version_source,
                            claude_effort_level,
                            plan,
                            timing,
                        ),
                    )
                    conn.execute(
                        "UPDATE accounts SET warmup_last_run_id=?, warmup_last_status='queued', "
                        "warmup_last_error=NULL WHERE id=?",
                        (run_id, account["id"]),
                    )
                    return run_id, task_id, claude_code_version, claude_effort_level
            finally:
                conn.close()



    def _record_sync_failure(self, account: dict, exc: Exception) -> None:
        error = _m()._redact_cc2api_error(exc)
        permanent = _m()._cc2api_error_is_permanent(exc)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if _m()._warmup_engine_taken_over(account['id'], connection=conn):
                        return
                    conn.execute(
                        "UPDATE accounts SET warmup_enabled=?, warmup_next_run_at=?, "
                        "warmup_last_status=?, warmup_last_error=? "
                        "WHERE id=? AND cc2api_account_id IS ?",
                        (
                            0 if permanent else 1,
                            None if permanent else _m().time.time() + _m().WARMUP_SYNC_RETRY_SEC,
                            "paused" if permanent else "sync_failed",
                            error,
                            account["id"],
                            account["cc2api_account_id"],
                        ),
                    )
            finally:
                conn.close()

    def _pause_account(self, account: dict, error: str) -> None:
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if _m()._warmup_engine_taken_over(account['id'], connection=conn):
                        return
                    conn.execute(
                        "UPDATE accounts SET warmup_enabled=0, warmup_next_run_at=NULL, "
                        "warmup_last_status='paused', warmup_last_error=? "
                        "WHERE id=? AND cc2api_account_id IS ?",
                        (
                            _m()._redact_cc2api_error(error),
                            account["id"],
                            account["cc2api_account_id"],
                        ),
                    )
            finally:
                conn.close()

    def _next_run_at(self, account: dict) -> float:
        low = max(1, int(account.get("warmup_interval_min_hours") or 3))
        high = max(low, int(account.get("warmup_interval_max_hours") or low))
        return _m().time.time() + random.uniform(low * 3600, high * 3600)

    def _recover_stale_runs(self) -> None:
        stale_runs: list[tuple[str, Optional[int]]] = []
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    rows = conn.execute(
                        "SELECT r.id, a.cc2api_account_id FROM runs r "
                        "LEFT JOIN accounts a ON a.id=r.account_id "
                        "WHERE r.run_kind='warmup' "
                        "AND r.status IN ('queued','running','stopping')"
                    ).fetchall()
                    stale_runs = [
                        (str(row["id"]), row["cc2api_account_id"])
                        for row in rows
                    ]
                    run_ids = [run_id for run_id, _binding_id in stale_runs]
                    if run_ids:
                        placeholders = ",".join("?" for _ in run_ids)
                        conn.execute(
                            f"UPDATE runs SET status='failed', ended_at=?, "
                            f"error='orchestrator 重启，旧养号 run 已收口' "
                            f"WHERE id IN ({placeholders})",
                            (_m().time.time(), *run_ids),
                        )
            finally:
                conn.close()
        for run_id, binding_id in stale_runs:
            self.handle_run_terminal(run_id, binding_id)
