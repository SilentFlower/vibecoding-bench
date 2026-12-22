"""QuotaGuard 账号配额巡检与准入决策核心模块。"""
from __future__ import annotations

from cli_quota import statusline_quota_observation
from cluster_quota import register_api_quota_cursor
from pathlib import Path
from project_iteration import PROJECT_RUN_KINDS
from quota_protocol import merge_quota_observation
from quota_protocol import passive_recovery_decision
from quota_protocol import quota_decision
from quota_protocol import quota_observation
from quota_protocol import quota_timestamp
from quota_protocol import warmup_quota_decision
from quota_protocol import warmup_sample_used
from system_update_gate import background_activity
from typing import Literal
from typing import Optional
import hashlib
import json
import os
import sqlite3
import threading
from main_runner import Runner
from main_runtime_bridge import main_module as _m


class QuotaGuard:
    """
    消费真实响应并维护额度门禁，v3 自动执行只读取本地被动观察。

    :param runner: 既有容器运行器
    """

    _LEGACY_REJECTION_HINT = "。可在任务账号查询额度核实"

    def __init__(self, runner: Runner) -> None:
        """
        初始化消费锁与后台停止信号。

        :param runner: 既有运行器，仅用于恢复收口
        :return: None
        """
        self.runner = runner
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.remote_api = None

    def snapshot(self, account: dict) -> dict:
        """
        读取被动状态及当前等待判定。

        :param account: 账号行
        :return: 不含凭据的额度摘要
        """
        identity = _m()._quota_identity(account)
        conn = _m().get_db()
        try:
            row = conn.execute("SELECT * FROM account_quota_states WHERE account_id=?",
                               (account["id"],)).fetchone()
            state = json.loads(row["state_json"]) if row and row["identity"] == identity else {}
            recovery_source = row["recovery_source"] if row and row["identity"] == identity else None
        finally:
            conn.close()
        decision = quota_decision(state, _m().time.time())
        if state.get("account_error"):
            decision.update(blocked=True, retry_ready=False, resume_at=None, exhausted=[],
                            message=f"{state['account_error']}：账号异常，需重新授权或人工核实")
        elif decision["blocked"] and any(
                window.get("rejected") and not window.get("upstream_status")
                and type(window.get("utilization")) in (int, float) and window["utilization"] < 100
                for window in (state["windows"][key] for key in decision["exhausted"])):
            decision["message"] += self._LEGACY_REJECTION_HINT
        return {**state, **decision, "source": state.get("source") or "passive", "identity": identity,
                "recovery_source": recovery_source, "known": bool(state.get("windows"))}

    def policy_snapshot(
        self,
        account: dict,
        workload: Literal["normal", "warmup"],
        source: Optional[str] = None,
        *,
        quota_state: Optional[dict] = None,
    ) -> dict:
        """读取普通任务或养号使用的账号级阈值判定。

        :param account: 当前账号及身份
        :param workload: `normal` 普通任务或 `warmup` 养号
        :param source: 实际启动来源；页面/触发检查不指定来源
        :param quota_state: 发布时复用的共用额度快照；省略时读取当前事实
        :return: 阈值判定；养号结果还包含内部持久许可
        """
        if workload not in ("normal", "warmup"):
            raise ValueError(f"不支持的额度策略工作负载：{workload}")
        state = self.snapshot(account) if quota_state is None else quota_state
        conn = _m().get_db()
        try:
            row = conn.execute("SELECT warmup_quota_5h_limit_percent,warmup_quota_7d_limit_percent "
                               "FROM accounts WHERE id=?", (account["id"],)).fetchone()
            record = conn.execute("SELECT * FROM warmup_quota_admissions WHERE account_id=? AND identity=?",
                                  (account["id"], state["identity"])).fetchone()
        finally:
            conn.close()
        limits = {
            "five_hour": row["warmup_quota_5h_limit_percent"] if row else None,
            "seven_day": row["warmup_quota_7d_limit_percent"] if row else None,
        }
        return self._policy_decision(
            state,
            limits,
            workload,
            source,
            dict(record) if record else None,
        )

    def policy_snapshots(
        self,
        account: dict,
        *,
        quota_state: Optional[dict] = None,
    ) -> dict[str, dict]:
        """从同一额度、配置和许可快照生成普通任务与养号判定。

        :param account: 当前账号及身份
        :param quota_state: 可选的共用额度快照；省略时读取一次当前事实
        :return: 包含 `normal` 和 `warmup` 的判定字典
        """
        state = self.snapshot(account) if quota_state is None else quota_state
        conn = _m().get_db()
        try:
            row = conn.execute(
                "SELECT warmup_quota_5h_limit_percent,warmup_quota_7d_limit_percent "
                "FROM accounts WHERE id=?",
                (account["id"],),
            ).fetchone()
            record = conn.execute(
                "SELECT * FROM warmup_quota_admissions WHERE account_id=? AND identity=?",
                (account["id"], state["identity"]),
            ).fetchone()
        finally:
            conn.close()
        limits = {
            "five_hour": row["warmup_quota_5h_limit_percent"] if row else None,
            "seven_day": row["warmup_quota_7d_limit_percent"] if row else None,
        }
        admission = dict(record) if record else None
        return {
            workload: self._policy_decision(
                state,
                limits,
                workload,
                admission=admission,
            )
            for workload in ("normal", "warmup")
        }

    def _policy_decision(
        self,
        state: dict,
        limits: dict,
        workload: Literal["normal", "warmup"],
        source: Optional[str] = None,
        admission: Optional[dict] = None,
    ) -> dict:
        """基于已固定事实计算单个工作负载的阈值判定。

        :param state: 同一账号身份的额度快照
        :param limits: 同一时点读取的 5h/7d 阈值
        :param workload: `normal` 普通任务或 `warmup` 养号
        :param source: 实际启动来源；页面摘要不指定
        :param admission: 同一时点读取的养号单次许可
        :return: 指定工作负载的阈值判定
        """
        decision = (passive_recovery_decision(state, limits, _m().time.time()) if _m().account_runtime
            else warmup_quota_decision(state, limits, _m().time.time()))
        if _m().account_runtime:
            # 已命中阈值的旧窗口到期后，只让一个已有执行更新；首次未知不制造人工查询门禁。
            used = decision["sample_required"] and warmup_sample_used(decision, admission)
            label = "普通任务" if workload == "normal" else "养号"
            decision.update(admission=admission, sample_used=bool(used),
                blocked=bool(decision["hit"]) or bool(used and (source is None or admission["source"] != source)),
                refresh_retry_at=None)
            if decision["hit"]:
                names = " / ".join("5h" if key == "five_hour" else "7d" for key in decision["hit"])
                decision["message"] = f"{names} 已用达到阈值，{label}等待窗口重置或被动额度更新"
            elif used:
                decision.update(resume_at=None, message="本窗口的正常恢复机会已使用，等待被动额度更新；可手动核实")
            elif decision["unknown"]:
                decision.update(resume_at=None, message="额度未知，将从正常任务响应更新")
            else:
                decision["message"] = ""
            return decision
        if workload == "normal":
            decision.update(admission=None, sample_used=False)
            if not decision["enabled"]:
                return decision
            if decision["hit"]:
                names = " / ".join(
                    "5h" if key == "five_hour" else "7d"
                    for key in decision["hit"]
                )
                decision["message"] = f"{names} 已用达到任务阈值，普通任务等待额度更新"
            elif decision["sample_required"]:
                # 普通任务不能借用养号的一次正式请求机会，否则门禁本身仍会产生消费。
                decision.update(
                    blocked=True,
                    resume_at=None,
                    message="任务额度未知或窗口已到期，请先手动查询额度",
                )
            return decision
        used = decision["sample_required"] and warmup_sample_used(decision, admission)
        decision.update(admission=admission, sample_used=bool(used))
        if used and (source is None or admission["source"] != source):
            decision.update(blocked=True, resume_at=None,
                            message="养号单次额度更新机会已使用，等待新的真实额度或调整阈值")
        return decision

    def warmup_snapshot(
        self,
        account: dict,
        source: Optional[str] = None,
        *,
        quota_state: Optional[dict] = None,
    ) -> dict:
        """兼容读取养号阈值和单次正式请求机会。

        :param account: 当前账号及身份
        :param source: 实际启动来源；页面/触发检查不指定来源
        :param quota_state: 发布时复用的共用额度快照；省略时读取当前事实
        :return: 养号判定及内部持久许可
        """
        return self.policy_snapshot(
            account,
            "warmup",
            source,
            quota_state=quota_state,
        )

    def _admit_warmup(self, account: dict, source: str, workload: Optional[str] = "warmup") -> bool:
        """复用持久许可认领正式执行更新；v3 普通任务与养号共享恢复机会。"""
        decision = self.policy_snapshot(account, workload or "normal", source)
        if workload is None and _m().account_runtime:
            # 续聊／抓包忽略百分比阈值，但不能绕过共同耗尽的持久单次恢复。
            decision = self._policy_decision(self.snapshot(account),
                {"five_hour": None, "seven_day": None}, "normal", source, decision["admission"])
        if decision["blocked"]:
            return False
        if not decision["sample_required"] or decision["sample_used"]:
            return True
        identity = _m()._quota_identity(account)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute("INSERT INTO warmup_quota_admissions(account_id,identity,policy_key,window_key,source,created_at) "
                                 "VALUES(?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET identity=excluded.identity,"
                                 "policy_key=excluded.policy_key,window_key=excluded.window_key,source=excluded.source,created_at=excluded.created_at",
                                 (account["id"], identity, decision["policy_key"], decision["window_key"], source, _m().time.time()))
            finally:
                conn.close()
        return True

    def _publish(self, account: dict) -> dict:
        """发布最新门禁和本地 AT 哈希；此文件不进入 API 响应。"""
        # 配置入口也会发布；读取到替换文件必须串行，防止旧快照覆盖新响应。
        with self._lock:
            snapshot = self.snapshot(account)
            path = _m().BENCH_DATA / "quota" / str(account["id"]) / "state.json"
            hashes = set()
            try:
                previous = json.loads(path.read_text())
                if previous.get("identity") == snapshot["identity"]:
                    hashes.update(previous.get("token_hashes", []))
            except (OSError, ValueError):
                pass
            try:
                credentials = json.loads((_m().PROFILES_DIR / account["name"] / ".credentials.json").read_text())
                token = (credentials.get("claudeAiOauth") or {}).get("accessToken")
                if isinstance(token, str) and token:
                    hashes.add(hashlib.sha256(token.encode()).hexdigest())
            except (OSError, ValueError, AttributeError):
                pass
            policies = self.policy_snapshots(account, quota_state=snapshot)
            _m()._write_quota_json(path, {
                **snapshot,
                "token_hashes": sorted(hashes),
                "quota_policy": policies["normal"],
                "warmup_quota": policies["warmup"],
            })
            return snapshot

    def admit(
        self,
        account: dict,
        source: str,
        warmup: bool = False,
        workload: Optional[Literal["normal", "warmup"]] = None,
    ) -> bool:
        """
        认领启动机会；到期只放行一个已有正常执行，等待其真实响应。

        :param account: 锁内重读的账号行
        :param source: 执行来源及代次
        :param warmup: 兼容旧调用的养号标记
        :param workload: `normal` 检查普通任务阈值，`warmup` 检查养号阈值，None 只检查共同额度
        :return: 是否可以创建正式 worker
        """
        effective_workload = workload or ("warmup" if warmup else None)
        self.consume(account)
        with self._lock:
            snapshot = self.snapshot(account)
            if snapshot["blocked"]:
                self._publish(account)
                return False
            if snapshot["retry_ready"] and snapshot.get("recovery_source") not in (None, source):
                return False
            if effective_workload == "normal" and self.policy_snapshot(
                account,
                "normal",
                source,
                quota_state=snapshot,
            )["blocked"]:
                self._publish(account)
                return False
            if (_m().account_runtime or effective_workload == "warmup") and not self._admit_warmup(account, source, effective_workload):
                self._publish(account)
                return False
            if snapshot["retry_ready"]:
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            row = conn.execute("SELECT recovery_source FROM account_quota_states "
                                               "WHERE account_id=? AND identity=?",
                                               (account["id"], snapshot["identity"])).fetchone()
                            if row and row["recovery_source"] not in (None, source):
                                return False
                            conn.execute("UPDATE account_quota_states SET recovery_source=? "
                                         "WHERE account_id=? AND identity=?",
                                         (source, account["id"], snapshot["identity"]))
                    finally:
                        conn.close()
            self._publish(account)
            return True

    def release(self, account: dict, source: str, *, unstarted: bool = False) -> None:
        """
        释放恢复认领；确认未启动时退还精确来源许可，旧代次不能释放新执行。

        :param account: 执行使用的账号
        :param source: 本次执行来源
        :param unstarted: 调用者已确认未发起执行时，退还本身份与来源的持久恢复机会
        :return: None
        """
        with self._lock:
            identity = _m()._quota_identity(account) if unstarted else None
            with _m()._db_lock:
                conn = _m().get_db()
                try:
                    with conn:
                        if unstarted:
                            # 关窗可能发生在凭据准备中；尚未发出的工作不能耗掉唯一恢复机会。
                            conn.execute("DELETE FROM warmup_quota_admissions WHERE account_id=? AND identity=? AND source=?",
                                         (account["id"], identity, source))
                        conn.execute("UPDATE account_quota_states SET recovery_source=NULL "
                                     "WHERE account_id=? AND recovery_source=?" + (" AND identity=?" if unstarted else ""),
                                     (account["id"], source, identity) if unstarted else (account["id"], source))
                finally:
                    conn.close()
            self._publish(account)

    def prepare(self, account: dict, source: str, flows: Path, control: Path, warmup: bool = False) -> dict:
        """
        登记观察来源并创建只读门禁挂载；不创建任何探测流量。

        :param account: 当前账号
        :param source: run/continue 及其代次
        :param flows: 本次观察所在目录
        :param control: 本次执行独立控制目录
        :param warmup: 当前执行是否为养号；只影响 Recorder 的单次请求收尾协议
        :return: sidecar 的内部环境变量
        """
        with self._lock:
            flows.mkdir(parents=True, exist_ok=True)
            control.mkdir(parents=True, exist_ok=True)
            snapshot = self._publish(account)
            sample_required = bool(
                warmup
                and self.warmup_snapshot(
                    account,
                    source,
                    quota_state=snapshot,
                )["sample_required"]
            )
            paths = [(source, flows / "passive-quota.jsonl")]
            if _m().account_runtime:
                paths.append(("cli:" + source, flows / "cli/cli-quota.jsonl"))
            with _m()._db_lock:
                conn = _m().get_db()
                try:
                    with conn:
                        for observation_source, path in paths:
                            offset = path.stat().st_size if path.exists() else 0
                            conn.execute("INSERT OR IGNORE INTO quota_observation_cursors"
                                         "(source,account_id,identity,path,byte_offset) VALUES(?,?,?,?,?)",
                                         (observation_source, account["id"], snapshot["identity"], str(path), offset))
                finally:
                    conn.close()
            return {"QUOTA_SOURCE": source, "QUOTA_IDENTITY": snapshot["identity"],
                    "QUOTA_WARMUP": "1" if warmup else "0",
                    "QUOTA_SAMPLE_REQUIRED": "1" if sample_required else "0",
                    "QUOTA_STATE_FILE": "/quota-account/state.json",
                    "QUOTA_SIGNAL_FILE": "/quota-control/pause.json",
                    "QUOTA_OBSERVATIONS_FILE": "/flows/passive-quota.jsonl",
                    "QUOTA_CREDENTIALS_FILE": "/quota-credentials/.credentials.json"}

    def _observe(self, account: dict, identity: str, observation: dict,
                 cursor: Optional[tuple[dict, str, int]] = None) -> bool:
        """在同一事务消费原文件位置，保留较新窗口及人工认证核验。

        :param account: 原账号。
        :param identity: 原额度身份。
        :param observation: 实际样本。
        :param cursor: 读取时登记、实际文件身份和新字节位置。
        :return: 样本及游标是否成功提交；迟到旧读取返回 False。
        """
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    if cursor:
                        original, file_identity, offset = cursor
                        if original.get('_location') is not None:
                            location = conn.execute('SELECT b.node_id,b.revision,b.phase,e.environment_id,e.generation '
                                'FROM account_node_assignments b JOIN account_environments e ON e.account_id=b.account_id '
                                'WHERE b.account_id=?', (account['id'],)).fetchone()
                            if location is None or tuple(location) != original['_location'] or location['phase'] != 'ready':
                                return False
                        advanced = conn.execute('UPDATE quota_observation_cursors SET file_identity=?,byte_offset=? '
                            'WHERE source=? AND account_id=? AND identity=? AND path=? AND file_identity IS ? AND byte_offset=?',
                            (file_identity, offset, original['source'], account['id'], identity, original['path'],
                                original['file_identity'], original['byte_offset']))
                        if advanced.rowcount != 1:
                            return False
                    row = conn.execute("SELECT * FROM account_quota_states WHERE account_id=?",
                                       (account["id"],)).fetchone()
                    existing = json.loads(row["state_json"]) if row and row["identity"] == identity else {}
                    state = merge_quota_observation(existing, observation)
                    if float(observation["observed_at"]) >= float(existing.get("observed_at") or 0):
                        state["source"] = observation.get("origin") or "passive"
                    if (observation.get("account_error") in ("account_on_hold", "invalid_grant")
                            and float(observation['observed_at']) >= float(existing.get('observed_at') or 0)
                            and float(observation['observed_at']) > float(existing.get('auth_verified_at') or 0)):
                        state["account_error"] = observation["account_error"]
                    observed = float(observation["observed_at"])
                    if observation.get("allowed"):
                        for key, window in state.get("windows", {}).items():
                            if (key not in observation.get("windows", {})
                                    and float(window.get("observed_at") or 0) < observed
                                    and (window.get("reset_at") is None or window["reset_at"] <= observed)):
                                window["exhausted"] = False
                                window["rejected"] = False
                                window["observed_at"] = observed
                                window.pop("upstream_status", None)
                    recovery = row["recovery_source"] if row and row["identity"] == identity else None
                    decision = quota_decision(state, observed)
                    if (observation.get("allowed") and observed >= float(existing.get('observed_at') or 0)
                            and not decision["blocked"] and not decision["retry_ready"]):
                        recovery = None
                    conn.execute("INSERT INTO account_quota_states(account_id,identity,state_json,"
                                 "recovery_source,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(account_id) "
                                 "DO UPDATE SET identity=excluded.identity,state_json=excluded.state_json,"
                                 "recovery_source=excluded.recovery_source,updated_at=excluded.updated_at",
                                 (account["id"], identity, json.dumps(state), recovery, _m().time.time()))
                    if not state.get("account_error") and any(
                            window.get("upstream_status") == "allowed_warning" and not window.get("rejected")
                            and existing.get("windows", {}).get(key, {}).get("rejected")
                            for key, window in state.get("windows", {}).items()):
                        self._recheck_quota_plans(conn, account, identity, existing)
                    return True
            finally:
                conn.close()

    def _recheck_quota_plans(self, conn: sqlite3.Connection, account: dict, identity: str, previous: dict) -> None:
        """提前原本因额度等待的计划，完整准入仍由原调度器核对。"""
        now = _m().time.time()
        message = quota_decision(previous, now)["message"]
        if not message:
            limits = {"five_hour": account.get("warmup_quota_5h_limit_percent"),
                      "seven_day": account.get("warmup_quota_7d_limit_percent")}
            admission = conn.execute("SELECT * FROM warmup_quota_admissions WHERE account_id=? AND identity=?",
                                     (account["id"], identity)).fetchone()
            message = self._policy_decision(previous, limits, "warmup",
                                            admission=dict(admission) if admission else None)["message"]
        messages = (message, message + self._LEGACY_REJECTION_HINT, "等待被动额度更新或窗口重置")
        # 认领时仍检查计划状态和账号身份，原地排期保留现有的冷却及恢复许可。
        for table in ("projects_agents", "warmup_projects_agents"):
            conn.execute(f"UPDATE {table} SET schedule_next_at=? WHERE account_id=? AND schedule_identity=? "
                         "AND status='waiting' AND schedule_enabled=1 AND schedule_state='waiting' "
                         "AND schedule_next_at>? AND schedule_message IN (?,?,?)",
                         (now, account["id"], identity, now, *messages))

    def _quota_file_observation(self, row: dict, line: bytes) -> dict:
        """按已登记的来源取真实样本，游标仍可越过无关记录。"""
        empty = {"windows": {}, "observed_at": 0, "allowed": False}
        try:
            event = json.loads(line)
            if event.get("source") != row["source"] or event.get("identity") != row["identity"]:
                return empty
            observed = float(event["ts"])
            if not 0 < observed <= _m().time.time() + 5:
                return empty
            if row["source"].startswith("cli:"):
                return statusline_quota_observation(event.get("rate_limits"), observed) if event.get("origin") == "cli" else empty
            observation = quota_observation(event.get("headers") or {}, int(event["status"]), observed)
            if event.get("origin") == "api":
                observation["origin"] = "api"
            if event.get("account_error") == "account_on_hold":
                observation["account_error"] = "account_on_hold"
            return observation
        except (ValueError, TypeError, KeyError, AttributeError):
            return empty

    def _repair_consumed_warnings(self, account: dict, row: dict, handle, file_identity: str,
                                  pending: dict) -> None:
        """在启动时核对仍生效的旧拒绝，修正原始响应明确允许的窗口。"""
        offset = row["byte_offset"]
        while pending and handle.tell() < offset:
            line = handle.readline()
            if not line or not line.endswith(b"\n") or handle.tell() > offset:
                break
            observation = self._quota_file_observation(row, line)
            corrections = {}
            for key, window in observation.get("windows", {}).items():
                previous = pending.get(key)
                if not previous or any(previous.get(field) != window.get(field)
                                       for field in ("observed_at", "reset_at", "utilization")):
                    continue
                if window.get("upstream_status") == "allowed_warning":
                    corrections[key] = window
                elif window.get("upstream_status") == "rejected":
                    pending.pop(key)
            if corrections:
                # 比较当前字节位置，纠错不会倒退游标或重写同次响应的其他窗口。
                correction = {"windows": corrections, "observed_at": observation["observed_at"],
                              "origin": observation.get("origin")}
                if not self._observe(account, row["identity"], correction,
                                     (row, file_identity, offset)):
                    break
                for key in corrections:
                    pending.pop(key)

    def consume(self, account: dict, *, recover_warnings: bool = False) -> None:
        """
        消费该账号登记的真实响应，半行留待下轮，旧身份样本忽略。

        :param account: 当前账号行
        :param recover_warnings: 启动时复查已消费的原始警告样本
        :return: None
        """
        if self.remote_api:
            self.remote_api.pull(account)
        with self._lock:
            identity = _m()._quota_identity(account)
            if (_m().account_runtime and account.get("cc2api_account_id") is not None
                    and (not _m().cluster_service or _m().cluster_service.owns_local({'account_id': account['id']}))):
                connection = _m().get_db()
                try:
                    environment = connection.execute("SELECT * FROM account_environments WHERE account_id=?", (account["id"],)).fetchone()
                    if environment:
                        with _m()._db_lock:
                            with connection:
                                if _m().cluster_service:
                                    location = connection.execute('SELECT n.kind,b.phase FROM account_node_assignments b '
                                        'JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=?', (account['id'],)).fetchone()
                                    if location is None or tuple(location) != ('local', 'ready'):
                                        raise ValueError('本机API额度登记期间节点归属已变化')
                                register_api_quota_cursor(connection, _m().account_runtime.data, account['id'], identity,
                                    environment['environment_id'], remote=False)
                finally:
                    connection.close()
            conn = _m().get_db()
            try:
                rows = conn.execute("SELECT * FROM quota_observation_cursors WHERE account_id=? AND identity=?",
                                    (account["id"], identity)).fetchall()
                location = conn.execute('SELECT b.node_id,b.revision,b.phase,e.environment_id,e.generation '
                    'FROM account_node_assignments b JOIN account_environments e ON e.account_id=b.account_id '
                    'WHERE b.account_id=?', (account['id'],)).fetchone() if _m().cluster_service or self.remote_api else None
            finally:
                conn.close()
            pending = {}
            if recover_warnings:
                now = _m().time.time()
                pending = {key: window for key, window in self.snapshot(account).get("windows", {}).items()
                           if key in ("five_hour", "seven_day") and window.get("rejected")
                           and not window.get("upstream_status") and (window.get("reset_at") or 0) > now
                           and window.get("utilization") is not None}
                # 合并后的 API 镜像保留跨节点观察，先读取它可跳过单次执行日志。
                rows.sort(key=lambda row: not row["source"].startswith("api:"))
            for row in rows:
                row = dict(row)
                if row['source'].startswith('api:') and location is not None:
                    row['_location'] = tuple(location)
                path = Path(row["path"])
                if not path.exists():
                    continue
                with path.open("rb") as handle:
                    # 镜像可能原子换代，文件身份和起点必须来自同一个已打开句柄。
                    stat = os.fstat(handle.fileno())
                    file_identity = f"{stat.st_dev}:{stat.st_ino}"
                    offset = int(row["byte_offset"])
                    if (row["file_identity"] not in (None, file_identity) or offset > stat.st_size):
                        offset = 0
                    if pending and offset and row["file_identity"] == file_identity and not row["source"].startswith("cli:"):
                        self._repair_consumed_warnings(account, row, handle, file_identity, pending)
                    handle.seek(offset)
                    while True:
                        line = handle.readline()
                        if not line or not line.endswith(b"\n"):
                            break
                        offset = handle.tell()
                        observation = self._quota_file_observation(row, line)
                        if not self._observe(account, identity, observation, (row, file_identity, offset)):
                            break
                        row.update(file_identity=file_identity, byte_offset=offset)
                        snapshot = self.snapshot(account) if observation.get('account_error') else {}
                        if (observation.get("account_error") and observation['observed_at'] >= float(snapshot.get('observed_at') or 0)
                                and observation['observed_at'] > float(snapshot.get('auth_verified_at') or 0)):
                            self.record_auth_failure(account, observation["account_error"])
            self._publish(account)

    def record_worker_limit(self, account: dict, window: str) -> None:
        """
        合成的明确额度错误作为拒绝补证；无可信 reset 时保持等待。

        :param account: 当前账号
        :param window: 已识别通用窗口或 unknown
        :return: None
        """
        with self._lock:
            now = _m().time.time()
            if window == "unknown" and self.snapshot(account)["exhausted"]:
                return
            key = window if window in ("five_hour", "seven_day") else "unknown"
            self._observe(account, _m()._quota_identity(account), {
                "windows": {key: {"observed_at": now, "rejected": True, "exhausted": True}},
                "observed_at": now, "allowed": False,
            })
            self._publish(account)

    def record_control_state(self, account: dict, source: str, payload: dict) -> None:
        """
        合并只读控制文件的补证，观察文件故障时仍保留等待事实。

        :param account: 当前账号
        :param source: 预期执行来源
        :param payload: sidecar 原子写入的控制对象
        :return: None
        """
        if not isinstance(payload, dict) or payload.get("source") != source or payload.get("status") != "quota_wait":
            return
        warmup_wait = False
        if payload.get("warmup_wait") is True and source.startswith("run:"):
            conn = _m().get_db()
            try:
                run = conn.execute("SELECT run_kind,account_id,quota_attempt FROM runs WHERE id=?",
                                   (source.split(":")[1],)).fetchone()
            finally:
                conn.close()
            try:
                # workspace 的状态文件可写；只有 Recorder 私有控制补证才可跳过整体耗尽分类。
                control = _m()._read_quota_control(source.split(':')[1], source) or {}
                warmup_wait = bool(run and run["run_kind"] == "warmup" and run["account_id"] == account["id"]
                                   and source == _m()._quota_source(source.split(":")[1], run["quota_attempt"])
                                   and control.get("source") == source and control.get("warmup_wait") is True
                                   and control.get("status") == "quota_wait")
                if warmup_wait:
                    payload = control
            except (OSError, ValueError, AttributeError):
                pass
        with self._lock:
            claimed_windows = {}
            try:
                state = payload.get("quota_state") or {}
                if state.get("account_error") in ("account_on_hold", "invalid_grant"):
                    self.record_auth_failure(account, state["account_error"])
                    return
                observed = float(state.get("observed_at") or 0)
                if isinstance(state.get("windows"), dict) and 0 < observed <= _m().time.time() + 5:
                    self._observe(account, _m()._quota_identity(account), {**state, "allowed": False})
                    claimed_windows = {key: window for key, window in state["windows"].items()
                                       if key in ("five_hour", "seven_day", "unknown") and isinstance(window, dict)
                                       and (window.get("exhausted") or window.get("rejected"))}
            except (ValueError, TypeError, AttributeError):
                pass
            snapshot = self.snapshot(account)
            # 已核对的同次预警不应从旧控制文件回退成未知耗尽。
            corrected_control = bool(claimed_windows) and all(
                snapshot["windows"].get(key, {}).get("upstream_status") == "allowed_warning"
                and snapshot["windows"][key].get("observed_at") == (window.get("observed_at") or observed)
                for key, window in claimed_windows.items())
            if (not snapshot["exhausted"] and not snapshot.get("account_error")
                    and not warmup_wait and not corrected_control):
                self.record_worker_limit(account, "unknown")
            self._publish(account)

    def record_auth_failure(self, account: dict, code: str) -> None:
        """
        固化不可自动恢复的账号错误并收口其它等待任务。

        :param account: 当前账号
        :param code: account_on_hold 或 invalid_grant
        :return: None
        """
        if code not in ("account_on_hold", "invalid_grant"):
            return
        with self._lock:
            identity = _m()._quota_identity(account)
            with _m()._db_lock:
                conn = _m().get_db()
                try:
                    with conn:
                        row = conn.execute("SELECT state_json,identity FROM account_quota_states WHERE account_id=?", (account["id"],)).fetchone()
                        state = json.loads(row["state_json"]) if row and row["identity"] == identity else {}
                        state["account_error"] = code
                        conn.execute("INSERT INTO account_quota_states(account_id,identity,state_json,updated_at) VALUES(?,?,?,?) "
                                     "ON CONFLICT(account_id) DO UPDATE SET identity=excluded.identity,state_json=excluded.state_json,recovery_source=NULL,updated_at=excluded.updated_at",
                                     (account["id"], identity, json.dumps(state), _m().time.time()))
                        conn.execute("UPDATE task_batches SET status='paused',next_launch_at=NULL WHERE account_id=? AND status IN ('active','quota_wait')", (account["id"],))
                        conn.execute("UPDATE task_batch_items SET status='auth_failed' WHERE run_id IN (SELECT id FROM runs WHERE account_id=? AND status='quota_wait')", (account["id"],))
                        conn.execute("UPDATE runs SET status='auth_failed',error=?,ended_at=? WHERE account_id=? AND status='quota_wait'", (code, _m().time.time(), account["id"]))
                        conn.execute("UPDATE accounts SET warmup_enabled=0,warmup_next_run_at=NULL,warmup_last_status='paused',warmup_last_error=? "
                                     "WHERE id=? AND warmup_enabled=1", (code, account["id"]))
                finally:
                    conn.close()
            self._publish(account)

    def record_manual_usage(self, account: dict, usage: dict, source: str = "manual") -> dict:
        """
        合并用户手动 usage 查询的可信窗口。

        :param account: 查询对应账号
        :param usage: 已标准化的手动额度结果
        :param source: 观察来源；默认 manual，兼容历史导入来源
        :return: 本次有效窗口观察；失败结果返回空对象
        """
        if not usage.get("ok"):
            return {}
        headers = {}
        for key, name in (("five_hour", "5h"), ("seven_day", "7d"), ("seven_day_fable", "7d_oi")):
            window = usage.get(key)
            if isinstance(window, dict) and window.get("utilization") is not None:
                headers[f"anthropic-ratelimit-unified-{name}-utilization"] = str(float(window["utilization"]) / 100)
                headers[f"anthropic-ratelimit-unified-{name}-reset"] = window.get("resets_at")
        with self._lock:
            now = _m().time.time()
            previous = self.snapshot(account) if source == "manual" else {}
            observation = quota_observation(headers, 200, now)
            for window in observation["windows"].values():
                window["usage_idle"] = False
            for key in ("five_hour", "seven_day", "seven_day_fable"):
                window = usage.get(key)
                if not isinstance(window, dict) or type(window.get("utilization")) not in (int, float) or window["utilization"] != 0:
                    continue
                reset = quota_timestamp(window.get("resets_at"))
                if window.get("resets_at") is None or (reset is not None and reset <= now):
                    # 不伪造未来重置时间，只记录本次人工查询确认的空闲窗口。
                    observation["windows"][key] = {"observed_at": now, "utilization": 0.0,
                        "reset_at": reset, "resets_at": window.get("resets_at"),
                        "rejected": False, "exhausted": False, "usage_idle": True}
            observation["origin"] = source
            self._observe(account, _m()._quota_identity(account), observation)
            # 显式人工核实只影响未来新操作，已经收口的认证失败 run 不会自动重跑。
            if source == "manual" and all(key in observation["windows"] and not observation["windows"][key]["exhausted"] for key in ("five_hour", "seven_day")):
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            row = conn.execute("SELECT state_json FROM account_quota_states WHERE account_id=?", (account["id"],)).fetchone()
                            state = json.loads(row["state_json"])
                            state.pop("account_error", None)
                            # 保存人工核验时序，镜像轮转或迁移重读不能重新固化已解除的旧错误。
                            state['auth_verified_at'] = now
                            conn.execute("UPDATE account_quota_states SET state_json=? WHERE account_id=?", (json.dumps(state), account["id"]))
                    finally:
                        conn.close()
            state = self._publish(account)
            if source == "manual" and observation["windows"] and not state.get("account_error"):
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            self._recheck_quota_plans(conn, account, state["identity"], previous)
                    finally:
                        conn.close()
            return observation

    def start(self) -> None:
        """启动被动观察后台，不执行任何主动额度请求。

        :return: None
        """
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """停止被动观察后台。

        :return: None
        """
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def recover(self) -> None:
        """消费重启前观察并清理旧执行，恢复等待事实。

        :return: None
        """
        conn = _m().get_db()
        try:
            accounts = [dict(row) for row in conn.execute("SELECT * FROM accounts WHERE deleted_at IS NULL")]
            runs = [dict(row) for row in conn.execute("SELECT * FROM runs WHERE deleted_at IS NULL "
                                                      "AND status IN ('quota_wait','queued','running','stopping')")]
            observed_runs = {row["source"].split(":")[1] for row in conn.execute("SELECT source FROM quota_observation_cursors WHERE source LIKE 'run:%'")}
        finally:
            conn.close()
        by_id = {account["id"]: account for account in accounts}
        for account in accounts:
            self.consume(account, recover_warnings=True)
            state = self.snapshot(account)
            if state.get("account_error"):
                self.record_auth_failure(account, state["account_error"])
        for run in runs:
            if _m().PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
                # 旧 Projects 已进入只读历史；重启恢复不能重新认领或改写旧执行。
                continue
            if _m().cluster_runner:
                try:
                    remote = _m().cluster_runner.for_run(run['id'])
                except ValueError:
                    # 原账本损坏由节点恢复入口保留该账号占用，其他账号继续初始化。
                    continue
                if remote is not None and remote['record']['work']['task']['quota_attempt'] == run['quota_attempt']:
                    # 远程恢复由原操作后台核对真实停止；单节点离线不阻塞中央启动。
                    continue
            account = by_id.get(run["account_id"])
            if (run["status"] == "queued" and run.get("window_wait_until") is not None
                    and run.get("started_at") is None and not run.get("worker_container") and not run.get("stop_requested_at")):
                # 时间窗口排队还没产生执行，由专用恢复入口重投，不能当作崩溃任务清理。
                continue
            control_status = self._recover_control(account, run) if account else None
            state = self.snapshot(account) if account else {}
            threshold_guarded = False
            if account and run["run_kind"] == "warmup":
                threshold_guarded = bool(self.warmup_snapshot(account)["enabled"])
            elif account and run["run_kind"] in {"normal", *PROJECT_RUN_KINDS}:
                threshold_guarded = bool(self.policy_snapshot(account, "normal")["blocked"])
            if (run["status"] != "quota_wait" and not state.get("exhausted")
                    and not run["quota_attempt"] and run["id"] not in observed_runs and not control_status and not threshold_guarded):
                continue
            # 严格清理必须成功才启用自动恢复，覆盖容器已创建但 ID 尚未落库的崩溃点。
            self.runner.cleanup_quota_run(run["id"])
            if account and self._cancel_changed_identity(run, account):
                continue
            if account:
                self.consume(account)
                control_status = self._recover_control(account, run) or control_status
                state = self.snapshot(account)
            if control_status == "failed":
                # 原子控制文件损坏是执行失败，不能把未知门禁当成可恢复任务。
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            conn.execute("UPDATE runs SET status=CASE WHEN stop_requested_at IS NOT NULL OR status='stopping' "
                                         "THEN 'stopped' ELSE 'failed' END,error='服务重启前额度门禁执行异常',ended_at=? "
                                         "WHERE id=? AND quota_attempt=? AND status IN ('queued','running','stopping','quota_wait')",
                                         (_m().time.time(), run["id"], run["quota_attempt"]))
                    finally:
                        conn.close()
                if _m().scheduler:
                    _m().scheduler._update_batch_item_for_run(run["id"], _m().scheduler._get_run_state(run["id"])["status"])
                continue
            if _m().scheduler and run["status"] in ("queued", "running", "stopping"):
                if run["status"] == "stopping":
                    _m().scheduler._update_attempt(run["id"], int(run["quota_attempt"]), status="stopped", ended_at=_m().time.time())
                    _m().scheduler._update_batch_item_for_run(run["id"], "stopped")
                elif account and (state.get("exhausted") or state.get("account_error") or run["quota_attempt"] or threshold_guarded):
                    _m().scheduler._mark_quota_wait(run["id"], account, int(run["quota_attempt"]))
                else:
                    _m().scheduler._update_attempt(run["id"], int(run["quota_attempt"]), status="failed", error="服务重启前执行已中断", ended_at=_m().time.time())
                    _m().scheduler._update_batch_item_for_run(run["id"], "failed")
                if _m().warmup_scheduler:
                    _m().warmup_scheduler.handle_run_terminal(run["id"], account.get("cc2api_account_id") if account else None)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute("UPDATE account_quota_states SET recovery_source=NULL")
            finally:
                conn.close()

    def _recover_control(self, account: dict, run: dict) -> Optional[str]:
        """恢复日志故障时留下的独立补证；身份和代次仍以原执行为准。"""
        if run.get("quota_identity") and run["quota_identity"] != _m()._quota_identity(account):
            return None
        source = _m()._quota_source(run["id"], int(run["quota_attempt"]))
        try:
            payload = _m()._read_quota_control(run['id'], source)
            if payload is None:
                return None
            if not isinstance(payload, dict) or payload.get("source") != source:
                return "failed"
            if payload.get("status") == "quota_wait":
                self.record_control_state(account, source, payload)
                return "quota_wait"
        except (OSError, ValueError):
            pass
        return "failed"

    @background_activity
    def tick(self) -> None:
        """消费真实响应并恢复已有等待工作，不发送探测。

        :return: None
        """
        conn = _m().get_db()
        try:
            accounts = [dict(row) for row in conn.execute("SELECT * FROM accounts WHERE deleted_at IS NULL")]
        finally:
            conn.close()
        for account in accounts:
            if self._stop.is_set():
                break
            try:
                self.consume(account)
                if _m().continue_manager:
                    _m().continue_manager.quota_tick(account)
                if not account["enabled"]:
                    continue
                self._resume_account(account)
            except Exception:
                # 文件或单账号容器异常不影响其它账号；下一轮仍保留门禁事实。
                continue

    def _loop(self) -> None:
        while not self._stop.is_set():
            if _m().login_manager:
                _m().login_manager.sweep_expired()
            self.tick()
            self._stop.wait(2)

    def _resume_account(self, account: dict) -> None:
        state = self.snapshot(account)
        if state["blocked"] or not _m().scheduler or not _m()._account_run_window(account)["allowed"]:
            return
        conn = _m().get_db()
        try:
            rows = [dict(row) for row in conn.execute(
                "SELECT r.*,t.prompt,t.timeout_sec FROM runs r JOIN tasks t ON r.task_id=t.id "
                "WHERE r.account_id=? AND r.status='quota_wait' AND r.deleted_at IS NULL AND t.deleted_at IS NULL "
                "AND r.stop_requested_at IS NULL ORDER BY r.created_at,r.id", (account["id"],))]
        finally:
            conn.close()
        for run in rows:
            if _m().PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
                continue
            if run["run_kind"] in PROJECT_RUN_KINDS and (not _m().project_iterations or not _m().project_iterations.execution_allowed(run["id"])):
                continue
            if self._cancel_changed_identity(run, account):
                continue
            if _m().scheduler.is_executing(run["id"], int(run["quota_attempt"])):
                continue
            if _m().cluster_runner:
                try:
                    remote = _m().cluster_runner.for_run(run['id'])
                except ValueError:
                    continue
                if remote is not None and remote['phase'] != 'closed':
                    # 原节点未确认停止时保留旧attempt，恢复不能越过未知执行另建来源。
                    continue
            if run['run_kind'] in PROJECT_RUN_KINDS and _m().project_iterations.scenarios.finish_captured_quota(run['id']):
                continue
            if run["run_kind"] == "capture" and run["quota_resume_at"] is not None and run["quota_resume_at"] > _m().time.time():
                continue
            if run["run_kind"] == "capture":
                if not self.capture_resume_ready(run["id"]):
                    continue
            if run["run_kind"] == "warmup" and not account.get("warmup_enabled"):
                continue
            attempt = int(run["quota_attempt"]) + 1
            source = _m()._quota_source(run["id"], attempt)
            with _m()._oauth_owner_lock(str(account["name"])):
                conn = _m().get_db()
                try:
                    current = _m()._get_available_account(conn, int(account["id"]))
                    parent = conn.execute("SELECT status,deleted_at FROM task_batches WHERE id=?", (run["batch_id"],)).fetchone() if run["batch_id"] else None
                finally:
                    conn.close()
                if not current or (parent and (parent["deleted_at"] or parent["status"] not in ("active", "quota_wait"))):
                    continue
                account = dict(current)
                if not _m()._account_run_window(account)["allowed"]:
                    continue
                workload = (
                    _m()._execution_workload(run["run_kind"])
                )
                if workload == "warmup" and (
                        not account.get("warmup_enabled") or self.policy_snapshot(account, workload, source)["blocked"]):
                    continue
                if workload == "normal" and self.policy_snapshot(account, workload, source)["blocked"]:
                    continue
                self.runner.cleanup_quota_run(run["id"])
                if not self.admit(account, source, workload=workload):
                    continue
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            # 新代次还未发起执行，不能让上一代的开始时间阻止窗口排队的重启恢复。
                            cur = conn.execute("UPDATE runs SET status='queued',quota_attempt=?,quota_resume_at=NULL,error=NULL,started_at=NULL,"
                                               "worker_container=NULL,sidecar_container=NULL,ended_at=NULL WHERE id=? AND status='quota_wait' "
                                               "AND quota_attempt=? AND stop_requested_at IS NULL AND deleted_at IS NULL",
                                               (attempt, run["id"], run["quota_attempt"]))
                            if cur.rowcount:
                                conn.execute("UPDATE task_batch_items SET status='queued',updated_at=julianday('now') WHERE run_id=? AND status='quota_wait'", (run["id"],))
                    finally:
                        conn.close()
                if not cur.rowcount:
                    self.release(account, source)
                    continue
            task = {"id": run["task_id"], "prompt": run["prompt"], "timeout_sec": run["timeout_sec"],
                    "claude_code_version": run["claude_code_version"], "claude_effort_level": run["claude_effort_level"],
                    "quota_attempt": attempt, "model_override": run["execution_model"],
                    "followup_plan_json": run.get("followup_plan_json"),
                    "followup_timing_json": run.get("followup_timing_json"),
                    "capture_full_http": run["run_kind"] == "capture", "capture_mode": run["capture_mode"],
                    "capture_permission_mode": run["capture_permission_mode"]}
            _m().scheduler.submit(run["id"], account, task)
        state = self.snapshot(account)
        if state["blocked"] or state["recovery_source"]:
            return
        normal_policy = self.policy_snapshot(account, "normal", quota_state=state)
        warmup_state = self.warmup_snapshot(account)
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    batches = [] if normal_policy["blocked"] else conn.execute(
                        "SELECT id FROM task_batches b WHERE account_id=? AND status='quota_wait' AND deleted_at IS NULL "
                        "AND NOT EXISTS(SELECT 1 FROM runs r WHERE r.batch_id=b.id AND r.status IN ('quota_wait','queued','running','stopping'))",
                        (account["id"],),
                    ).fetchall()
                    if state["retry_ready"]:
                        batches = batches[:1]
                    for batch in batches:
                        conn.execute("UPDATE task_batches SET status='active'" +
                                     ("" if _m().account_runtime else ",next_launch_at=NULL") +
                                     " WHERE id=? AND status='quota_wait'", (batch["id"],))
                    conn.execute("UPDATE accounts SET warmup_next_run_at=?,warmup_last_status='scheduled',warmup_last_error=NULL "
                                 "WHERE id=? AND warmup_enabled=1 AND warmup_last_status='quota_wait' "
                                 "AND ?=0 "
                                 "AND NOT EXISTS(SELECT 1 FROM runs WHERE account_id=? AND run_kind='warmup' AND status IN ('quota_wait','queued','running','stopping'))",
                                 (_m().time.time(), account["id"], int(warmup_state["blocked"]), account["id"]))
            finally:
                conn.close()
        for batch in batches:
            _m().scheduler.submit_batch(batch["id"])

    def capture_resume_ready(self, run_id: str) -> bool:
        """
        抓包 run 与抓包续聊共同遵守自动恢复的串行和启动间隔。

        :param run_id: 待恢复的原 run ID
        :return: 无其它抓包执行且距最近启动至少 120 秒时返回 True
        """
        conn = _m().get_db()
        try:
            active = conn.execute("SELECT 1 FROM runs WHERE run_kind='capture' AND id!=? "
                                  "AND status IN ('queued','running','stopping') LIMIT 1", (run_id,)).fetchone()
            recent = conn.execute("SELECT MAX(started_at) FROM runs WHERE run_kind='capture'").fetchone()[0] or 0
        finally:
            conn.close()
        if _m().continue_manager:
            with _m().continue_manager._lock:
                if any(session.run.get("run_kind") == "capture" and session.status == "running"
                       for session in _m().continue_manager.sessions.values()):
                    return False
                recent = max(recent, _m().continue_manager._capture_started_at)
        return not active and recent + 120 <= _m().time.time()

    def _cancel_changed_identity(self, run: dict, account: dict) -> bool:
        previous = run.get("quota_identity")
        if not previous or previous == _m()._quota_identity(account):
            return False
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    cur = conn.execute("UPDATE runs SET status='auth_failed',error='账号身份已变化，请人工重新运行',ended_at=? "
                                       "WHERE id=? AND quota_attempt=? AND status IN ('queued','running','quota_wait') AND stop_requested_at IS NULL",
                                       (_m().time.time(), run["id"], run["quota_attempt"]))
                    if cur.rowcount:
                        conn.execute("UPDATE task_batch_items SET status='auth_failed' WHERE run_id=? AND status!='paused'", (run["id"],))
                        conn.execute("UPDATE task_batches SET status='paused',next_launch_at=NULL WHERE id=? AND status IN ('active','quota_wait')", (run["batch_id"],))
            finally:
                conn.close()
        return True
