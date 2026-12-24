"""项目迭代、PI 准入与 `/api/project-*` 路由模块。"""
from __future__ import annotations

from account_runtime import AccountRuntime
from account_runtime import RuntimeBusy
from account_runtime import derive_v3_fingerprint
from agy_migration import AgyMigrationCoordinator
from agy_placement import AgyPlacement
from cluster_bound_login_runner import ClusterBoundAccountLogins
from cluster_continue_runner import ClusterContinues
from cluster_credential_refresh import RemoteCredentialRefresh
from cluster_draft_login_runner import ClusterDraftLogins
from cluster_execution_grants import ExecutionScope
from cluster_execution_store import NodeExecutions
from cluster_legacy_project_io import ClusterLegacyProjectIO
from cluster_login_runner import ClusterAccountLogins
from cluster_migration_api import MigrationOperations
from cluster_migration_runner import MigrationCoordinator
from cluster_owner_runner import RemoteOwnerTransitions
from cluster_projects_terminal import ClusterProjectsTerminal
from cluster_quota import RemoteApiQuota
from cluster_quota import RemoteTerminalQuota
from cluster_run_programs import RemoteRunPrograms
from cluster_runner import ClusterRunner
from cluster_service import ClusterService
from cluster_store import ClusterStore
from cluster_terminal_sessions import TerminalSessions
from contextlib import asynccontextmanager
from credential_ownership import CredentialOwnership
from datetime import datetime
from datetime import timezone
from fastapi import FastAPI
from fastapi import HTTPException
from fastapi import Request
from functools import partial
from pathlib import Path
from pi_owners import AccountPiOwners
from project_iteration import PROJECT_RUN_KINDS
from project_iteration import ProjectIterationManager
from project_library import ProjectLibrary
from project_library_preparation import load_prepared_library
from project_requester_settings import ProjectRequesterSettings
from project_verifier import ProjectVerifier
from projects import ProjectsService
from projects_catalog import ProjectsCatalog
from projects_pi import ProjectsPi
from projects_runtime import ProjectsTerminal
from projects_verification import ProjectsVerification
from projects_warmup import migrate_warmup_configuration
from projects_warmup import warmup_migration_blocker
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import StrictInt
from pydantic import StrictStr
from quota_protocol import quota_timestamp
from sse_starlette.sse import EventSourceResponse
from system_update_gate import current_slot
from system_update_gate import initial_slot_stage
from system_updates import wait_for_gateway_start
from typing import Optional
import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
from main_sessions import ContinueManager
from main_sessions import LoginManager
from main_schedulers import OAuthRefreshScheduler
from main_quota import QuotaGuard
from main_runner import Runner
from main_schedulers import Scheduler
from main_schedulers import WarmupScheduler
from main_runtime_bridge import main_module as _m


# ============== FastAPI ==============
def _project_review_refresh(account: dict) -> bool:
    """沿实际归属处理原所有者评审刷新，保持原异步维护合同。

    :param account: 原当前账号。
    :return: 是否仍在等待原所有者维护。
    """
    if _m().account_runtime is None:
        return False
    if _m().cluster_runner and account.get('cc2api_account_id') is None and _m().cluster_runner.routes(account):
        if _m().cluster_runner.credentials is None:
            return True
        return _m().cluster_runner.credentials.retry_review(account)
    return _m().account_runtime.reviews.retry_owner_refresh(account,_m()._refresh_project_review_owner)


def _refresh_project_review_owner(account: dict, request: dict) -> None:
    """复用原owner锁重读身份后，处理私有评审401的强制刷新。

    :param account: 待办账号，仅用ID和名称定位原所有者。
    :param request: 原线程冻结的刷新请求，不能让旧回调处理新待办。
    :return: None；身份或环境变化时保留待办错误。
    """
    with _m()._oauth_owner_lock(str(account['name'])):
        connection = _m().get_db()
        try:
            row = _m()._get_available_account(connection,int(account['id']))
            environment = connection.execute('SELECT environment_id,generation FROM account_environments WHERE account_id=?',
                (account['id'],)).fetchone()
        finally:
            connection.close()
        if not row or not _m().account_runtime:
            raise ValueError('原评审账号已经不可用')
        current = dict(row)
        state = _m().account_runtime.reviews.owner_refresh_state(current)
        if (not state or state['status']=='error' or current['name']!=account['name']
                or state['request_id']!=request['request_id'] or state['identity']!=request['identity']
                or state['environment_id']!=request['environment_id'] or state['environment_generation']!=request['environment_generation']
                or not environment or state['environment_id']!=environment['environment_id']
                or state['environment_generation']!=environment['generation']):
            raise ValueError('评审刷新原身份或环境代次已经变化')
        if current.get('cc2api_account_id') is not None:
            _m()._sync_bound_account_credentials_locked(current,600,force_refresh=True)
        elif not _m().runner.refresh_account_oauth_token(current,force_refresh=True):
            raise ValueError('原所有者未完成请求的强制刷新')


def _project_admission(account: dict, run_id: str) -> bool:
    """在环境准备后只读复核共同门禁。

    :param account: 当前可用账号。
    :param run_id: 本次运行。
    :return: 是否仍可开始正式执行。
    """
    if (not _m().update_open() and not _m().UPDATE_GATE.continuing()) or not _m()._account_run_window(account)["allowed"]:
        return False
    if not _m().quota_guard:
        return True
    connection = _m().get_db()
    try:
        run = connection.execute("SELECT quota_attempt FROM runs WHERE id=?", (run_id,)).fetchone()
    finally:
        connection.close()
    if run is None:
        return False
    state = _m().quota_guard.snapshot(account)
    policy = _m().quota_guard.policy_snapshot(account, "normal", _m()._quota_source(run_id, run["quota_attempt"]), quota_state=state)
    return not state.get("blocked") and not state.get("account_error") and not policy.get("blocked")


def _project_review_admission(account: dict) -> dict:
    """评审只读准入在账号所属节点核对实际资源和原所有者待办。

    :param account: 原可用账号。
    :return: 原allowed/blocked/message。
    """
    if _m().account_runtime is None:
        return {'allowed':False,'blocked':False,'message':'账号运行时正在准备'}
    if _m().cluster_service and _m().cluster_service.store.assignment(account['id'])['kind']=='ssh':
        if _m().cluster_terminal_sessions is None or _m().cluster_terminal_sessions.ledger.active(account['id']):
            return {'allowed':False,'blocked':False,'message':'等待原节点CLI及恢复作业严格释放'}
        connection=_m().get_db()
        try:
            row=connection.execute('SELECT * FROM account_environments WHERE account_id=?',(account['id'],)).fetchone()
        finally:
            connection.close()
        if row is None:
            return {'allowed':False,'blocked':False,'message':'等待原节点账号环境准备'}
        version,_=_m()._resolve_account_cli_version(account)
        return _m().cluster_service.review_admission(dict(row),_m().account_runtime,version,_m()._quota_identity(account))
    return _m().account_runtime.reviews.admission(account)


def _remote_cli_admission(account: dict, scope: ExecutionScope) -> None:
    """原待评审优先级在新Scope落账前核对，避免排队被误写成关闭尝试。

    :param account: 原可用账号。
    :param scope: 即将登记的新CLI来源。
    :return: None；原评审等待时拒绝新普通CLI。
    """
    if _m().account_runtime is None or not _m().account_runtime.reviews.pending(account['id']):
        return
    source=re.fullmatch(r'run:([a-f0-9]{12}):([0-9]+)',scope.source)
    if source:
        connection=_m().get_db()
        try:
            run=connection.execute('SELECT account_id,quota_attempt,run_kind FROM runs WHERE id=?',(source[1],)).fetchone()
        finally:
            connection.close()
        if (run and run['account_id']==account['id'] and run['quota_attempt']==int(source[2]) and run['run_kind']=='project_review'):
            return
    raise RuntimeBusy('账号已有有效待评审，请先排空原CLI并执行私有评审')


def _project_execution_settings(account: Optional[dict] = None) -> dict:
    """冻结新项目尝试的 CLI、思考等级和模型。

    :param account: 已核对的执行账号；旧内部调用允许不提供。
    :return: 与既有调度器载荷一致的版本及来源快照。
    """
    version, source = _m()._resolve_account_cli_version(account or {})
    return {"claude_code_version": version, "claude_code_version_source": source,
        "claude_effort_level": _m().effective_runtime_effort(), "execution_model": _m().effective_runtime_model()}


def _project_schedule_admission(account: dict) -> dict:
    """只读汇总新计划的窗口、额度和环境门禁，不发起上游探测。

    :param account: 当前账号。
    :return: 放行状态及可公开等待原因，额度阈值继承账号设置。
    """
    window = _m()._account_run_window(account)
    state = _m().quota_guard.snapshot(account) if _m().quota_guard else {}
    policy = _m().quota_guard.policy_snapshot(account, "normal", quota_state=state) if _m().quota_guard else {}
    connection = _m().get_db()
    try:
        environment = connection.execute("SELECT state,environment_id FROM account_environments WHERE account_id=?", (account["id"],)).fetchone()
    finally:
        connection.close()
    message = (state.get("message") or "账号额度或认证门禁尚未解除" if state.get("blocked") or state.get("account_error") else
        policy.get("message") if policy.get("blocked") else _m()._window_message(window) if not window["allowed"] else
        "账号环境等待对账" if environment and environment["state"] in ("reconcile", "cli_reconcile", "rebuilding") else "")
    if not _m().update_open():
        message = '平台正在维护，等待更新完成后继续调度'
    if not message and _m().login_manager and _m().login_manager.has_active_name(str(account["name"])):
        message = "账号正在登录或重新授权"
    jobs = _m().account_runtime.environment_jobs(environment["environment_id"]) if _m().account_runtime and environment else []
    if not message and any(not job.get("shared_cli") for job in jobs):
        message = "等待账号独占 CLI 作业结束"
    if not message and len(jobs) >= _m().PER_ACCOUNT_CONCURRENCY:
        message = "等待账号 CLI 容量"
    return {"allowed": not bool(message), "message": message, "run_window": window,
        "quota_policy": {key: policy.get(key) for key in ("enabled", "hit", "limits", "resume_at", "message")},
        "quota_source": "account", "account_concurrency_limit": _m().PER_ACCOUNT_CONCURRENCY, "cli_active": len(jobs)}


def _project_execution_control(run_id: str, quota_attempt: int, operation: str) -> dict:
    """按 Run 与额度代次定向控制当前作业，禁止按任意容器首项猜测。

    :param run_id: 原运行。
    :param quota_attempt: 当前额度代次。
    :param operation: freeze 或 resume。
    :return: 内核核对后的进程证明。
    """
    source = _m()._quota_source(run_id, quota_attempt)
    if _m().cluster_runner:
        row=_m().cluster_runner.for_run(run_id)
        if row is not None:
            if row['source']!=source or row['record']['work']['id']!=run_id:
                raise ValueError('原节点项目控制代次已经变化')
            return _m().cluster_runner.sessions.control(row['operation_id'],operation)
    jobs = []
    if _m().account_runtime:
        with _m().account_runtime.lock:
            jobs = [job for job in _m().account_runtime.jobs.values() if job.get("run_id") == run_id and job.get("source") == source]
    if len(jobs) != 1:
        raise ValueError("当前计划的独立执行证明缺失或冲突")
    return _m().account_runtime.control_execution(jobs[0]["token"], operation)


runner: Optional[Runner] = None
scheduler: Optional[Scheduler] = None
login_manager: Optional[LoginManager] = None
continue_manager: Optional[ContinueManager] = None
oauth_refresh_scheduler: Optional[OAuthRefreshScheduler] = None
warmup_scheduler: Optional[WarmupScheduler] = None
quota_guard: Optional[QuotaGuard] = None
account_runtime: Optional[AccountRuntime] = None
cluster_service: Optional[ClusterService] = None
cluster_terminal_sessions: Optional[TerminalSessions] = None
cluster_runner: Optional[ClusterRunner] = None
cluster_logins: Optional[ClusterAccountLogins] = None
cluster_bound_logins: Optional[ClusterBoundAccountLogins] = None
cluster_draft_logins: Optional[ClusterDraftLogins] = None
cluster_continues: Optional[ClusterContinues] = None
migration_operations: Optional[MigrationOperations] = None
agy_migrations: Optional[MigrationOperations] = None
agy_placement: Optional[AgyPlacement] = None
credential_ownership: Optional[CredentialOwnership] = None
project_iterations: Optional[ProjectIterationManager] = None
project_iteration_error: Optional[str] = None
project_requester_settings: Optional[ProjectRequesterSettings] = None
projects_service: Optional[ProjectsService] = None
warmup_pi_service: Optional[ProjectsService] = None
pi_owners: Optional[AccountPiOwners] = None


def _warmup_engine_taken_over(account_id: int, *, connection=None) -> bool:
    """在旧回调已有事务内检查独立工程养号配置，避免旧题库回调改写新计划。

    :param account_id: 原账号。
    :param connection: 已有 SQLite 连接，传入时不另取数据库锁。
    :return: 是否已由新工程空间接管。
    """
    if not _m().warmup_pi_service:
        return False
    owned = connection is None
    connection = _m().get_db() if owned else connection
    try:
        return connection.execute('SELECT 1 FROM warmup_projects_agents WHERE account_id=?', (account_id,)).fetchone() is not None
    finally:
        if owned:
            connection.close()


def _projects_account(account_id: int) -> dict | None:
    """读取仍可使用的账号，不发出模型或认证请求。

    :param account_id: 账号 ID。
    :return: 最新账号行或 None。
    """
    connection = _m().get_db()
    try:
        row = _m()._get_available_account(connection, account_id)
        return dict(row) if row else None
    finally:
        connection.close()


def _pi_admission(account: dict, work: dict | None, *, admitted_round: bool = False, snapshot_only: bool = False) -> dict:
    """核对 Pi 工作共用门禁，已开始的养号轮可完成本轮但不能绕过真正耗尽。

    :param account: 当前账号。
    :param work: 当前新架构工作，可为空。
    :param admitted_round: 是否为已认领且开始的完整养号轮。
    :param snapshot_only: 页面只读取已持久的观察，不等待全局消费锁或重写额度文件。
    :return: 是否放行、机器可读原因、是否可被动重试及可信恢复时间。
    """
    if not account or not _m()._projects_account(account['id']):
        return {'allowed': False, 'reason': 'account_disabled', 'retryable': False,
            'retry_at': None, 'message': '账号已整体停用'}
    if not admitted_round and not _m().update_open():
        return {'allowed': False, 'reason': 'system_maintenance', 'retryable': True,
            'retry_at': None, 'message': '平台正在维护，等待更新完成后继续', 'quota': None, 'window': None}
    if _m().credential_ownership:
        try:
            _m().credential_ownership.guard(account)
        except ValueError as error:
            return {'allowed': False, 'reason': 'credential_ownership', 'retryable': False,
                'retry_at': None, 'message': str(error)}
    window = _m()._account_run_window(account)
    public_quota = None
    if _m().quota_guard:
        if not snapshot_only:
            _m().quota_guard.consume(account)
        state = _m().quota_guard.snapshot(account)
        source = json.loads(work['runtime_json']).get('source') if work and work.get('runtime_json') else None
        policy = _m().quota_guard.policy_snapshot(account, 'warmup', source, quota_state=state)
        public_quota = {'known': state.get('known', False), 'source': state.get('source'),
            'observed_at': state.get('observed_at'), 'windows': state.get('windows', {}),
            'limits': policy.get('limits', {}), 'hit': policy.get('hit', [])}
        if admitted_round:
            # 软阈值只决定是否开启下一轮；共同耗尽的持久恢复机会仍由原协议控制。
            policy = _m().quota_guard._policy_decision(state, {'five_hour': None, 'seven_day': None},
                'normal', source, policy.get('admission'))
    if not window['allowed']:
        return {'allowed': False, 'reason': 'window', 'retryable': True,
            'retry_at': window.get('next_open_at'), 'message': _m()._window_message(window),
            'window': window, 'quota': public_quota}
    if _m().quota_guard:
        if state.get('account_error'):
            return {'allowed': False, 'reason': 'account_error', 'retryable': False, 'retry_at': None,
                'message': state.get('message') or '账号异常，需要重新授权或人工核实', 'quota': public_quota}
        blockers = [value for value in (state, policy) if value.get('blocked')]
        if blockers:
            resets = [quota_timestamp(value.get('resume_at')) for value in blockers]
            return {'allowed': False, 'reason': 'quota', 'retryable': True,
                'retry_at': max(resets) if all(value is not None for value in resets) else None,
                'message': state.get('message') or policy.get('message') or '等待被动额度更新或窗口重置',
                'quota': public_quota}
    if _m().login_manager and _m().login_manager.has_active_name(account['name']):
        return {'allowed': False, 'reason': 'login', 'retryable': True, 'retry_at': None,
            'message': '账号正在登录或重新授权', 'quota': public_quota, 'window': window}
    connection = _m().get_db()
    try:
        environment = connection.execute('SELECT state FROM account_environments WHERE account_id=?', (account['id'],)).fetchone()
    finally:
        connection.close()
    if environment and environment['state'] in ('reconcile', 'cli_reconcile', 'rebuilding'):
        return {'allowed': False, 'reason': 'environment', 'retryable': False, 'retry_at': None,
            'message': '账号环境需要先完成对账', 'quota': public_quota, 'window': window}
    return {'allowed': True, 'reason': 'allowed', 'retryable': False, 'retry_at': None,
        'message': None, 'quota': public_quota, 'window': window}


def _projects_admission(account: dict, work: dict | None, *, snapshot_only: bool = False) -> dict:
    """核对工程门禁。:param account: 账号。:param work: 原工作。:param snapshot_only: 是否仅供页面读取。:return: 准入判定。"""
    return _m()._engineering_pi_admission(account, work, 'projects', snapshot_only=snapshot_only)


def _warmup_projects_admission(account: dict, work: dict | None, *, snapshot_only: bool = False) -> dict:
    """核对工程养号门禁。:param account: 账号。:param work: 原工作。:param snapshot_only: 是否仅供页面读取。:return: 准入判定。"""
    blocker = warmup_migration_blocker(_m().get_db, account['id'])
    if blocker:
        return {'allowed': False, 'reason': 'legacy_warmup', 'retryable': False, 'retry_at': None, 'message': blocker}
    return _m()._engineering_pi_admission(account, work, 'warmup', snapshot_only=snapshot_only)


def _engineering_pi_admission(account: dict, work: dict | None, namespace: str, *, snapshot_only: bool = False) -> dict:
    """从模型思考阶段就保护账号互斥，两个工程空间不能抢占旧执行或彼此。

    :param account: 当前账号。
    :param work: 当前空间的工作。
    :param namespace: 受控的 projects 或 warmup。
    :param snapshot_only: 页面读取不等待运行时长锁；锁忙时明确返回状态暂不可读。
    :return: 共同门禁和独占运行判定。
    """
    if not account or not _m()._projects_account(account['id']):
        return {'allowed': False, 'reason': 'account_disabled', 'retryable': False,
            'retry_at': None, 'message': '账号已整体停用'}
    source = json.loads(work['runtime_json']).get('source') if work and work.get('runtime_json') else None
    owner = _m().pi_owners.owner(account['id']) if _m().pi_owners else None
    preparing_source = None
    connection = _m().get_db()
    try:
        if (work and not work.get('runtime_json') and work.get('account_id') == account['id']
                and owner and owner['kind'] == namespace):
            table = 'projects_agents' if namespace == 'projects' else 'warmup_projects_agents'
            controller = connection.execute('SELECT generation,current_work_id,status FROM ' + table + ' WHERE account_id=?',
                (account['id'],)).fetchone()
            # 恢复期间工作行仍可能保存旧代次，只有当前控制者与目标指针能证明这次准备属于自己。
            if (controller and controller['current_work_id'] == work.get('id')
                    and controller['generation'] == owner['generation'] and controller['status'] in ('running', 'waiting')):
                preparing_source = f"{namespace}:{work['id']}:{owner['generation']}"
        legacy = connection.execute("SELECT 1 FROM runs WHERE account_id=? "
            "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1", (account['id'],)).fetchone()
    finally:
        connection.close()
    quota_work, other_job = work, False
    cli_capacity = None
    if _m().account_runtime:
        if not _m().account_runtime.lock.acquire(blocking=not snapshot_only):
            return {'allowed': False, 'reason': 'unavailable', 'retryable': True, 'retry_at': None,
                'message': '执行状态正在更新，请稍后刷新', 'cli_capacity': None}
        try:
            jobs = [job for job in _m().account_runtime.jobs.values() if job['row']['account_id'] == account['id']]
            # 复用当前锁内登记，容量观察不额外访问Docker或触发执行。
            cli_capacity = {'active': len(jobs), 'limit': _m().PER_ACCOUNT_CONCURRENCY}
            own_jobs = [job for job in jobs if preparing_source and job['source'] == preparing_source]
            if own_jobs:
                source = preparing_source
                # 只有已真实认领的精确作业可沿用自己的单次恢复许可；仅有 Pi 所有者不能虚构来源。
                if any(job.get('claimed') is True for job in own_jobs):
                    quota_work = {**work, 'runtime_json': json.dumps({'source': source})}
            other_job = any(job['source'] != source for job in jobs)
        finally:
            _m().account_runtime.lock.release()
    if _m().cluster_terminal_sessions:
        try:
            remote_jobs = _m().cluster_terminal_sessions.ledger.active(account['id'])
        except ValueError:
            return {'allowed': False, 'reason': 'environment', 'retryable': False, 'retry_at': None,
                'message': '账号节点执行记录需要核对', 'cli_capacity': cli_capacity}
        if cli_capacity is not None:
            cli_capacity['active'] += len(remote_jobs)
        own_remote = [row for row in remote_jobs if row['source'] in (source, preparing_source)]
        if own_remote:
            original = own_remote[0]
            proof = original['record']['grant']
            if original['phase'] == 'reconcile' or original['phase'] == 'stopping' or proof and proof['not_after'] <= _m().time.time():
                return {'allowed': False, 'reason': 'environment', 'retryable': False, 'retry_at': None,
                    'message': '原节点执行停止或输入许可需要先核对', 'cli_capacity': cli_capacity}
            source = original['source']
            if original['record']['grant'] is not None:
                quota_work = {**work, 'runtime_json': json.dumps({'source': source})}
        other_job = other_job or any(row['source'] != source for row in remote_jobs)
    gate = _m()._pi_admission(account, quota_work, snapshot_only=snapshot_only)
    gate['cli_capacity'] = cli_capacity
    if not gate['allowed']:
        return gate
    busy = bool(legacy) or other_job or bool(_m().continue_manager and _m().continue_manager.has_active_account(account['id']))
    if busy or owner and owner['kind'] != namespace:
        return {**gate, 'allowed': False, 'reason': 'busy', 'retryable': True, 'retry_at': _m().time.time() + 60,
            'message': '账号已有执行，等待原工作结束后继续工程迭代'}
    return gate






def _merge_native_quota(current: dict, identity: str, facts: dict, observed: float) -> None:
    """合并已完成各业务原会话证明的原生拒绝，复用共同被动额度协议。

    :param current: 锁内有效账号。
    :param identity: 已核对的当前账号身份。
    :param facts: 原生结构化错误。
    :param observed: 原始可信观察时间。
    :return: None；只读取原额度证据。
    """
    _m().quota_guard.consume(current)
    with _m().quota_guard._lock:
        state = _m().quota_guard.snapshot(current)
        error = facts.get('account_error')
        if error in ('account_on_hold', 'invalid_grant'):
            # 原生旧认证错误不能覆盖后来正常响应确认的可用身份。
            if observed >= float(state.get('observed_at') or 0):
                _m().quota_guard.record_auth_failure(current, error)
            return
        if facts.get('quota_limited') is not True:
            return
        window = facts.get('window')
        window = window if window in ('five_hour', 'seven_day') else 'unknown'
        if window == 'unknown' and observed < float(state.get('observed_at') or 0):
            return
        rejected = {'observed_at': observed, 'rejected': True, 'exhausted': True}
        reset = quota_timestamp(facts.get('retry_at'))
        horizon = 6 * 3600 if window == 'five_hour' else 8 * 86400
        if reset is not None and observed < reset <= observed + horizon:
            rejected.update(reset_at=reset, resets_at=datetime.fromtimestamp(reset, timezone.utc).isoformat())
        # 保留原生时间；用当前时间重发旧拒绝会错误覆盖后续允许证据。
        _m().quota_guard._observe(current, identity, {'windows': {window: rejected},
            'observed_at': observed, 'allowed': False, 'origin': 'cli'})
        _m().quota_guard._publish(current)


def _projects_native_quota(account: dict, source: str, facts: dict) -> None:
    """把精确原生执行的结构化拒绝补证合并到共享被动门禁，不发起任何网络探测。

    :param account: 原终端登记的账号快照。
    :param source: 经过终端适配器核对的 projects 工作和执行代次。
    :param facts: 原生错误类别、真实观察时间、可选可信重置与去重键。
    :return: None；旧账号身份、旧代次或早于新允许事实的认证错误均不生效。
    """
    _m()._engineering_native_quota(account, source, facts, 'projects')


def _warmup_projects_native_quota(account: dict, source: str, facts: dict) -> None:
    """仅合并独立工程养号空间的精确执行证据。:param account: 账号。:param source: 原执行。:param facts: 结构化事实。:return: None。"""
    _m()._engineering_native_quota(account, source, facts, 'warmup')


def _engineering_native_quota(account: dict, source: str, facts: dict, namespace: str) -> None:
    """按可信空间绑定工程原生证明，禁止跨空间借用工作或执行代次。

    :param account: 原账号。
    :param source: 原生执行来源。
    :param facts: 结构化额度或认证补证。
    :param namespace: 固定工程空间。
    :return: None。
    """
    table = {'projects': 'projects_work', 'warmup': 'warmup_projects_work'}[namespace]
    if not _m().quota_guard or not isinstance(facts, dict):
        return
    match = re.fullmatch(namespace + r':([a-f0-9]{32}):([1-9][0-9]*)', source)
    observed = quota_timestamp(facts.get('observed_at'))
    if not match or observed is None or observed > _m().time.time() + 5:
        return
    with _m()._oauth_owner_lock(str(account['name'])):
        current = _m()._projects_account(account['id'])
        if not current:
            return
        connection = _m().get_db()
        try:
            work = connection.execute('SELECT account_id,generation,account_identity,runtime_json,'
                'segment_started_at,status FROM ' + table + ' WHERE id=?', (match[1],)).fetchone()
        finally:
            connection.close()
        identity = _m()._quota_identity(current)
        if (not work or work['account_id'] != account['id'] or work['generation'] != int(match[2])
                or work['status'] not in ('running', 'verifying') or work['account_identity'] != identity
                or _m()._quota_identity(account) != identity or not work['segment_started_at']
                or observed < work['segment_started_at']):
            return
        runtime = json.loads(work['runtime_json']) if work['runtime_json'] else {}
        if runtime.get('source') != source:
            return
        _m()._merge_native_quota(current, identity, facts, observed)






def _projects_quota_context(account: dict, source: str, flows: Path, controls: Path) -> dict:
    """为新控制者登记正式 CLI 的本地被动额度证据。

    :param account: 当前账号。
    :param source: 精确工作代次。
    :param flows: 当前运行证据目录。
    :param controls: 网络进程可发布暂停信号的位置。
    :return: 额度采集环境，不主动探测模型。
    """
    if _m().quota_guard and not _m().quota_guard.admit(account, source, warmup=True, workload='warmup'):
        raise RuntimeBusy('正式执行的额度恢复机会尚不可领取')
    try:
        return _m().quota_guard.prepare(account, source, flows, controls, warmup=True) if _m().quota_guard else {}
    except Exception:
        if _m().quota_guard:
            _m().quota_guard.release(account, source, unstarted=True)
        raise


def _projects_quota_release(account: dict, source: str, unstarted: bool) -> None:
    """仅在精确 CLI 收口后归还其额度认领。

    :param account: 执行账号。
    :param source: 精确工作代次。
    :param unstarted: 是否已确认没有启动正式执行。
    :return: None。
    """
    if _m().quota_guard:
        _m().quota_guard.release(account, source, unstarted=unstarted)


def _projects_credentials(account: dict) -> None:
    """启动前从唯一权威所有者同步绑定凭据，保持现有锁序。

    :param account: 当前账号。
    :return: None。
    """
    if account.get('cc2api_account_id') is not None:
        with _m()._oauth_owner_lock(account['name']):
            _m()._sync_bound_account_credentials_locked(account, _m().OAUTH_REFRESH_BUFFER_SEC)


def _remote_projects_quota_admit(account: dict, source: str) -> str:
    """从原中央额度所有者认领节点工程执行，保留原身份和恢复机会。

    :param account: 原已登记执行账号。
    :param source: 原projects或warmup工作和代次。
    :return: 本次真实额度认领的中央身份。
    """
    with _m()._oauth_owner_lock(account['name']):
        return _m()._remote_execution_quota_admit_locked(account, source)


def _remote_execution_quota_admit_locked(account: dict, source: str) -> str:
    """在原owner锁内认领节点执行，原Runner保持已有锁序。

    :param account: 原冻结账号。
    :param source: 原工程或Run尝试来源。
    :return: 原中央额度身份。
    """
    run_source = re.fullmatch(r'run:([a-f0-9]{12}):([0-9]+)', source)
    continue_source = re.fullmatch(r'continue:([a-f0-9]{12}):([0-9]+)', source)
    if (not re.fullmatch(r'(projects|warmup):[a-f0-9]{32}:[1-9][0-9]*', source) and run_source is None and continue_source is None
            or _m().quota_guard is None):
        raise ValueError('原远程工程额度来源或所有者无效')
    current = _m()._projects_account(account['id'])
    if current is None or current['name'] != account['name'] or current.get('cc2api_account_id') != account.get('cc2api_account_id'):
        raise ValueError('远程工程认领前账号或网关绑定已变化')
    if _m().credential_ownership:
        _m().credential_ownership.guard(current, source)
    workload = 'warmup'
    if continue_source is not None:
        if _m().continue_manager is None:
            raise ValueError('原续聊所有者尚未就绪')
        with _m().continue_manager._lock:
            matches = [run_id for run_id, sid in _m().continue_manager._run_locks.items() if sid == continue_source[1]]
            session = _m().continue_manager.sessions.get(continue_source[1])
            if (len(matches) != 1 or session is None and int(continue_source[2]) != 0
                    or session is not None and (session.account_id != current['id'] or session.generation != int(continue_source[2])
                        or session.status not in ('running', 'quota_wait'))):
                raise ValueError('原续聊控制代次或持有者已变化')
        connection = _m().get_db()
        try:
            run = connection.execute('SELECT account_id FROM runs WHERE id=? AND deleted_at IS NULL', (matches[0],)).fetchone()
        finally:
            connection.close()
        if run is None or run['account_id'] != current['id'] or not _m()._account_run_window(current)['allowed']:
            raise ValueError('原续聊账号、运行或允许窗口已变化')
        workload = None
    if run_source is not None:
        connection = _m().get_db()
        try:
            run = connection.execute('SELECT account_id,quota_attempt,run_kind,status FROM runs WHERE id=?', (run_source[1],)).fetchone()
        finally:
            connection.close()
        if (run is None or run['account_id'] != current['id'] or run['quota_attempt'] != int(run_source[2])
                or run['status'] != 'running'):
            raise ValueError('原远程Run尝试在额度认领前发生变化')
        workload = _m()._execution_workload(run['run_kind'])
        if run['run_kind'] in PROJECT_RUN_KINDS and (_m().project_iterations is None or not _m().project_iterations.can_start(run_source[1])):
            raise RuntimeBusy('原节点项目的批次或准入状态已经变化')
    if not _m().quota_guard.admit(current, source, warmup=workload == 'warmup', workload=workload):
        raise RuntimeBusy('正式执行的额度恢复机会尚不可领取')
    return _m()._quota_identity(current)


def _complete_remote_run_recovery(run_id: str, attempt: int, account: dict) -> None:
    """实际节点与许可均收口后，由原Scheduler保存运行和批次结果。

    :param run_id: 原Run。
    :param attempt: 原额度尝试。
    :param account: 原账号。
    :return: None；新尝试已替换旧指针时保持当前状态。
    """
    current = _m().scheduler._get_run_state(run_id)
    if current is None or current['quota_attempt'] != attempt:
        return
    if _m().quota_guard._cancel_changed_identity(current, account):
        current = _m().scheduler._get_run_state(run_id)
        if current is None:
            return
    if current['status'] in ('queued', 'running', 'stopping'):
        state = _m().quota_guard.snapshot(account)
        workload = _m()._execution_workload(current['run_kind'])
        threshold = (_m().quota_guard.warmup_snapshot(account)['enabled'] if workload == 'warmup'
            else _m().quota_guard.policy_snapshot(account, 'normal')['blocked'] if workload == 'normal' else False)
        if current.get('stop_requested_at') is not None or current['status'] == 'stopping':
            _m().scheduler._update_attempt(run_id, attempt, status='stopped', ended_at=_m().time.time())
        elif state.get('exhausted') or state.get('account_error') or attempt or threshold:
            _m().scheduler._mark_quota_wait(run_id, account, attempt)
        else:
            _m().scheduler._update_attempt(run_id, attempt, status='failed',
                error='服务重启前节点执行已中断，原作业已实际收口', ended_at=_m().time.time())
        current = _m().scheduler._get_run_state(run_id)
    if current is None or current['quota_attempt'] != attempt:
        return
    if _m().project_iterations and current['run_kind'] in PROJECT_RUN_KINDS:
        cleanup_error=None
        try:
            _m().runner.cleanup_quota_run(run_id)
        except Exception as error:
            cleanup_error='原项目执行证据需要核对：'+type(error).__name__
        _m().project_iterations.execution_released(run_id,attempt,cleanup_error)
    _m().scheduler._update_batch_item_for_run(run_id, current['status'])
    if _m().warmup_scheduler:
        _m().warmup_scheduler.handle_run_terminal(run_id, account.get('cc2api_account_id'))


def _complete_remote_continue_recovery(operation_id: str) -> None:
    """实际停止确认后清理仍登记的原续聊。:param operation_id: 原执行。:return: None。"""
    if _m().continue_manager is None:
        return
    with _m().continue_manager._lock:
        sessions = [session for session in _m().continue_manager.sessions.values()
            if session.worker_id == 'remote-continue:' + operation_id]
    for session in sessions:
        _m().continue_manager.cleanup(session.sid)


def _cluster_transport_dir() -> Path:
    """解析本编排实例独占的远端 SSH 隧道 socket 根目录。

    蓝绿双槽共用 `/data` 挂载卷，若不按槽位与容器私有目录隔离，旧槽退场执行 `SshNode.close()`
    时会 `unlink` 共享目录中的 `.sock`，触发新槽误判活隧道失效并强杀在途生成流。
    :return: 当前实例使用的隧道根目录路径。
    """
    configured = os.environ.get('V3_CLUSTER_TRANSPORT_DIR', '').strip()
    slot = current_slot()

    def slot_private_dir(slot_name: str) -> Path:
        # 优先使用容器私有 `/run`（0755 root 独占，全路径 ≤91 字节低于 100 字节 UDS 上限）；
        # 非 root 本地单测环境 `/run` 不可写时回退至解析去链接后的系统临时目录。
        run_root = Path('/run')
        if not run_root.is_symlink() and run_root.is_dir() and os.access(run_root, os.W_OK | os.X_OK):
            return run_root / f'v3-ct-{slot_name}'
        return Path(tempfile.gettempdir()).resolve() / f'v3-ct-{slot_name}'

    if configured:
        base = Path(configured)
        # 蓝绿模式下即使显式配置了公共 V3_CLUSTER_TRANSPORT_DIR（未按槽位区分），仍按槽位隔离防止双槽互踩；
        # 若追加槽位后拼接真实 32 位 node_key + 32 位 environment_id.sock 超过 100 字节 UDS 上限，自动回退槽位私有短目录。
        if slot is not None and base.name != slot and not base.name.endswith(f'-{slot}'):
            scoped = base / slot
            sample_sock = scoped / ('0' * 32) / ('0' * 32 + '.sock')
            if len(os.fsencode(sample_sock)) > 100:
                fallback = slot_private_dir(slot)
                logging.getLogger(__name__).warning(
                    '蓝绿模式显式 V3_CLUSTER_TRANSPORT_DIR 追加槽位后超出 UDS 长度上限，改用槽位私有短目录 slot=%s fallback=%s',
                    slot,
                    fallback,
                )
                return fallback
            return scoped
        return base
    if slot is not None:
        return slot_private_dir(slot)
    return _m().BENCH_DATA / 'cluster-transport'


class SlotLifecycleController:
    """编排进程三阶段蓝绿生命周期控制器（`standby -> serving -> active`）。

    - `standby`：零 DB 写、零 `reconcile`/`recover`、零后台循环，仅验证只读可读性；
    - `serving`：初始化 SQLite（WAL）与运行时对象以承接代理/管理请求，仍不启动后台循环；
    - `active`：仅在蓝组停止新调度后执行 `reconcile`/`recover`、启动全部后台循环并唤醒远端同步。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._serving_ready = False
        self._background_sync_ready = False
        self._background_ready = False
        self.work_controllers: list = []
        self.agy_tasks: list = []

    def activate_serving(self) -> str:
        """幂等推进至 `serving` 阶段：完成数据库初始化与运行时对象装配，不启动后台循环。

        :return: 当前槽位阶段名称。
        """
        with self._lock:
            if self._serving_ready:
                return _m().UPDATE_GATE.slot_stage()
            _m().init_db()
            _m().PROFILES_DIR.mkdir(parents=True, exist_ok=True)
            _m().FLOWS_DIR.mkdir(parents=True, exist_ok=True)
            _m().WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
            _m().CA_DIR.mkdir(parents=True, exist_ok=True)
            _m().runner = _m().Runner()
            _m().cluster_service = (ClusterService(ClusterStore(_m().get_db, _m()._db_lock), _m().BENCH_DATA, _m().runner.client,
                _cluster_transport_dir()) if _m().V3_ENABLED else None)
            _m().cluster_terminal_sessions = None
            _m().cluster_runner = None
            _m().cluster_logins = None
            _m().cluster_bound_logins = None
            _m().cluster_draft_logins = None
            _m().cluster_continues = None
            _m().migration_operations = None
            _m().agy_migrations = _m().agy_placement = None
            if _m().V3_ENABLED:
                _m().account_runtime = AccountRuntime(_m().runner.client, _m().BENCH_DATA, _m().HOST_BENCH_DATA, _m().get_db, derive_v3_fingerprint, _m().cc2api_client,
                    _m()._quota_identity, placement=_m().cluster_service.admit_local, locality=_m().cluster_service.owns_local)
                _m().credential_ownership = CredentialOwnership(_m().account_runtime, _m().cc2api_client, _m().get_db, _m()._db_lock,
                    read_profile=_m()._read_bench_profile_identity, mirror=_m()._sync_cc2api_credentials_to_profile,
                    mirror_locked=_m()._sync_cc2api_credentials_to_profile_locked, profile_lock=_m()._profile_lock,
                    identity=_m()._v3_cli_identity, read_identity=_m()._v3_cli_identity_readonly,
                    validate=_m()._validate_cc2api_identity, find=_m()._find_cc2api_account_for_profile,
                    idle=_m()._require_oauth_owner_transition_idle, available=_m()._require_cc2api_binding_available,
                    creation_payload=_m()._cc2api_creation_payload, refresh=_m().runner.refresh_account_oauth_token,
                    read_material=_m()._read_current_owner_material, read_bound_identity=_m()._read_remote_bound_identity,
                    reauth_idle=_m()._remote_reauth_idle, reauth_publish=_m()._remote_reauth_publish,
                    transition=_m()._account_owner_transition, sync_bound=_m()._sync_owner_credentials, matched_identity=_m()._v3_matched_cli_identity,
                    prepare_initial=_m()._prepare_initial_remote_owner)
                _m().account_runtime.credential_ownership = _m().credential_ownership
                _m().account_runtime.cluster_service = _m().cluster_service
                _m().migration_operations = MigrationOperations(MigrationCoordinator(_m().cluster_service, _m().account_runtime,
                    _m().cc2api_client, _m()._quota_identity, _m()._node_migration_guard))
                _m().agy_placement = AgyPlacement(_m().cluster_service, _m().account_runtime)
                _m().agy_migrations = MigrationOperations(AgyMigrationCoordinator(_m().agy_placement))
            _m().scheduler = _m().Scheduler(_m().runner)
            _m().login_manager = _m().LoginManager(_m().runner.client)
            _m().continue_manager = _m().ContinueManager(_m().runner)
            _m().oauth_refresh_scheduler = _m().OAuthRefreshScheduler(_m().runner)
            _m().warmup_scheduler = _m().WarmupScheduler(_m().scheduler)
            _m().quota_guard = _m().QuotaGuard(_m().runner)
            _m().project_iterations = None
            _m().project_iteration_error = None
            _m().projects_service = None
            _m().warmup_pi_service = None
            _m().pi_owners = AccountPiOwners()
            _m().project_requester_settings = ProjectRequesterSettings(_m().BENCH_DATA / 'settings/project-requester.json')
            library = None
            if _m().account_runtime:
                expects_prepared_library = bool(os.environ.get('V3_PREPARED_PROJECT_LIBRARY_IMAGE'))
                try:
                    if expects_prepared_library:
                        library = load_prepared_library(_m().PROJECT_LIBRARY_DIR, _m().BENCH_DATA)
                    else:
                        library = ProjectLibrary(_m().PROJECT_LIBRARY_DIR).install(_m().BENCH_DATA)
                except (ValueError, OSError) as error:
                    if expects_prepared_library and _m().UPDATE_GATE.state()['phase'] == 'blocked':
                        raise RuntimeError('候选项目库准备结果不可用') from error
                    # 当前内容准入失败不能遮住已冻结的历史发布、实例与成果。
                    _m().project_iteration_error = "项目内容库不可用：" + str(error)[:300]
                try:
                    _m().project_iterations = ProjectIterationManager(_m().BENCH_DATA, library, _m().get_db, _m()._db_lock,
                        _m().scheduler.submit, _m()._project_execution_settings, _m()._quota_identity, _m()._stop_project_run,
                        ProjectVerifier(_m().runner.client, _m().BENCH_DATA, _m().HOST_BENCH_DATA, _m().account_runtime.image), _m().scheduler.is_executing,
                        admission=_m()._project_admission, execution_control=_m()._project_execution_control,
                        schedule_admission=_m()._project_schedule_admission, concurrency_limit=_m().PER_ACCOUNT_CONCURRENCY,
                        library_installed=True)
                    _m().project_iterations.dialogue = _m().project_requester_settings.client()
                    _m().account_runtime.set_project_iterations(_m().project_iterations)
                    _m().project_iterations.review_admission = _m()._project_review_admission
                    _m().project_iterations.review_refresh = _m()._project_review_refresh
                except (ValueError, OSError) as error:
                    # 新内容损坏只隔离新入口，原题库执行仍可使用。
                    _m().project_iteration_error = "项目内容库不可用：" + str(error)[:300]
            if _m().account_runtime and _m().cluster_service:
                _m().cluster_terminal_sessions = TerminalSessions(NodeExecutions(_m().cluster_service.store, _m().account_runtime.release_id),
                    _m().cluster_service, _m().account_runtime, _m().cc2api_client, _m()._remote_projects_quota_admit, _m()._projects_quota_release,
                    run_quota_admit=_m()._remote_execution_quota_admit_locked, admission=_m()._remote_cli_admission)
                remote_quota = RemoteTerminalQuota(_m().cluster_terminal_sessions, _m().quota_guard, _m()._quota_identity)
                _m().cluster_terminal_sessions.quota_refresh = remote_quota.refresh
                _m().cluster_terminal_sessions.quota_finalize = remote_quota.finalize
                _m().cluster_runner = ClusterRunner(_m().cluster_terminal_sessions, _m()._quota_identity)
                _m().cluster_runner.owners = RemoteOwnerTransitions(_m().cluster_terminal_sessions, _m().credential_ownership, _m()._read_bench_profile_identity)
                _m().cluster_runner.credentials = RemoteCredentialRefresh(_m().cluster_terminal_sessions, _m().credential_ownership,
                    _m()._oauth_owner_lock, _m()._quota_identity, lambda account: _m()._resolve_account_cli_version(account)[0])
                _m().cluster_logins = ClusterAccountLogins(_m().cluster_terminal_sessions, _m().cluster_runner.credentials, _m()._oauth_owner_lock,
                    _m()._save_remote_login_authorization, _m()._remote_login_admission)
                _m().cluster_runner.logins = _m().cluster_logins
                _m().cluster_bound_logins = ClusterBoundAccountLogins(_m().cluster_terminal_sessions, _m().cluster_runner.credentials, _m()._oauth_owner_lock,
                    _m()._save_remote_bound_login_authorization, _m()._remote_login_admission)
                _m().cluster_runner.bound_logins = _m().cluster_bound_logins
                _m().cluster_draft_logins = ClusterDraftLogins(_m().cluster_terminal_sessions, _m()._oauth_owner_lock,
                    _m()._save_remote_draft_profile, _m()._record_remote_draft_authorization,
                    _m()._DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT, _m()._DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT, profile_lock=_m()._profile_lock,
                    prepare_admission=_m()._mark_remote_draft_node_prepare)
                _m().cluster_runner.draft_logins = _m().cluster_draft_logins
                if _m().project_iterations:
                    _m().cluster_runner.project_io = ClusterLegacyProjectIO(_m().cluster_runner, _m().project_iterations)
                    _m().cluster_runner.project_io.programs = RemoteRunPrograms(_m().cluster_runner.project_io, _m()._oauth_owner_lock)
                    _m().project_iterations.execution_io = _m().cluster_runner.project_io
                    _m().cluster_terminal_sessions.run_prepare = _m().cluster_runner.project_io.prepare
                _m().cluster_continues = ClusterContinues(_m().cluster_terminal_sessions, _m()._quota_identity)
                _m().quota_guard.remote_api = RemoteApiQuota(_m().cluster_service, _m().account_runtime, _m()._quota_identity)
            if _m().account_runtime and (_m().PROJECTS_AGENT_ENABLED or _m().WARMUP_PI_ENABLED):
                research = Path(os.environ.get('PROJECTS_RESEARCH_DIR', str(Path(__file__).resolve().parent.parent.parent / 'resources/project-research')))
                catalog = ProjectsCatalog(research, library)
                pi = ProjectsPi()
                if _m().PROJECTS_AGENT_ENABLED:
                    terminal = ProjectsTerminal(_m().account_runtime, catalog, _m()._project_execution_settings, _m()._projects_quota_context,
                        _m()._projects_quota_release, _m()._projects_credentials, quota_observation=_m()._projects_native_quota)
                    terminal = ClusterProjectsTerminal(terminal, _m().cluster_terminal_sessions, _m()._quota_identity)
                    verification = ProjectsVerification(catalog, terminal,
                        ProjectVerifier(_m().runner.client, _m().BENCH_DATA, _m().HOST_BENCH_DATA, _m().account_runtime.image),
                        pi, _m().project_requester_settings.agent_configuration, program=terminal.verify_program)
                    _m().projects_service = ProjectsService(_m().BENCH_DATA, _m().get_db, _m()._db_lock, catalog, terminal, _m()._projects_account,
                        _m()._projects_admission, _m().project_requester_settings.agent_configuration, verification, pi, _m()._quota_identity,
                        owners=_m().pi_owners, view_admission=partial(_m()._projects_admission, snapshot_only=True))
                    verification.event = _m().projects_service._event
                    verification.accepted = _m().projects_service.accepted_work
                if _m().WARMUP_PI_ENABLED:
                    warmup_terminal = ProjectsTerminal(_m().account_runtime, catalog, _m()._project_execution_settings, _m()._projects_quota_context,
                        _m()._projects_quota_release, _m()._projects_credentials, quota_observation=_m()._warmup_projects_native_quota, namespace='warmup')
                    warmup_terminal = ClusterProjectsTerminal(warmup_terminal, _m().cluster_terminal_sessions, _m()._quota_identity)
                    warmup_verification = ProjectsVerification(catalog, warmup_terminal,
                        ProjectVerifier(_m().runner.client, _m().BENCH_DATA, _m().HOST_BENCH_DATA, _m().account_runtime.image),
                        pi, _m().project_requester_settings.agent_configuration, program=warmup_terminal.verify_program)
                    _m().warmup_pi_service = ProjectsService(_m().BENCH_DATA, _m().get_db, _m()._db_lock, catalog, warmup_terminal, _m()._projects_account,
                        _m()._warmup_projects_admission, _m().project_requester_settings.agent_configuration, warmup_verification, pi, _m()._quota_identity,
                        owners=_m().pi_owners, namespace='warmup', auto_cycle=True,
                        view_admission=partial(_m()._warmup_projects_admission, snapshot_only=True))
                    warmup_verification.event = _m().warmup_pi_service._event
                    warmup_verification.accepted = _m().warmup_pi_service.accepted_work
            self._serving_ready = True
            if _m().UPDATE_GATE.slot_stage() == 'standby':
                _m().UPDATE_GATE.set_slot_stage('serving')
            return _m().UPDATE_GATE.slot_stage()

    def _activate_background_sync(self) -> bool:
        """同步部分后台接管：执行 `reconcile`/`recover`、清理残留容器并启动全部后台线程。

        :return: 本次是否首次执行（用于仅创建一次 asyncio 后台协程）。
        """
        self.activate_serving()
        with self._lock:
            if self._background_sync_ready:
                return False
            if _m().V3_ENABLED and _m().account_runtime:
                _m().account_runtime.reconcile()
                _m().account_runtime.start()
            if _m().cluster_terminal_sessions:
                _m().cluster_terminal_sessions.recover()
            if _m().cluster_runner and getattr(_m().cluster_runner, 'project_io', None):
                _m().cluster_runner.project_io.programs.recover()
            _m().quota_guard.recover()
            if _m().account_runtime and _m().cluster_service:
                _m().cluster_runner.start_recovery(_m()._complete_remote_run_recovery)
                _m().cluster_continues.start_recovery(_m()._complete_remote_continue_recovery)
            if _m().project_iterations and not _m().PROJECTS_AGENT_ENABLED:
                _m().project_iterations.recover(_m().runner.cleanup_quota_run)
            if _m().projects_service:
                _m().projects_service.recover()
            if _m().warmup_pi_service:
                migrate_warmup_configuration(_m().get_db, _m()._db_lock)
                _m().warmup_pi_service.recover()
            # 清掉上次进程残留的 login 容器，避免重启后僵尸容器堆积
            _m().login_manager.cleanup_stale()
            _m().continue_manager.cleanup_stale()
            _m().oauth_refresh_scheduler.cleanup_stale()
            self.work_controllers = [_m()._account_work_controller(), _m()._account_work_controller(gateway_only=True)]
            for controller in self.work_controllers:
                controller.start()
            _m().oauth_refresh_scheduler.start()
            if not _m().V3_ENABLED:
                _m().warmup_scheduler.start()
            _m().quota_guard.start()
            if _m().projects_service:
                _m().projects_service.start_scheduler()
            if _m().warmup_pi_service:
                _m().warmup_pi_service.start_scheduler()
            if _m().V3_ENABLED:
                _m().scheduler.recover_window_waits()
                _m().scheduler.recover_active_batches()
            if _m().project_iterations and not _m().PROJECTS_AGENT_ENABLED:
                _m().project_iterations.start()
            if _m().account_runtime and _m().cluster_service:
                _m().cluster_service.start_synchronization(_m().account_runtime, _m().cc2api_client, _m()._quota_identity,
                    lambda account: _m()._resolve_account_cli_version(account)[0])
                # 切流成为活跃槽后立即唤醒远端同步循环，缩短跨版本远端滚动等待。
                _m().cluster_service.wake_synchronization()
            self._background_sync_ready = True
            return True

    async def activate_background(self) -> str:
        """幂等推进至完整 `active` 阶段并在事件循环启动异步后台巡检任务。

        :return: 当前槽位阶段名称（`'active'`）。
        """
        first = await asyncio.to_thread(self._activate_background_sync)
        if first and _m().V3_ENABLED:
            self.agy_tasks = [_m().asyncio.create_task(loop()) for loop in (_m()._agy_auth_cleanup_loop, _m()._agy_kernel_reconcile_loop)]
        self._background_ready = True
        return _m().UPDATE_GATE.set_slot_stage('active')

    async def shutdown(self) -> None:
        """优雅关闭已启动的后台控制器、异步巡检任务及全部可选运行组件（兼容 Standby/Active 退出）。

        :return: None。
        """
        for controller in self.work_controllers:
            controller.close()
        for task in self.agy_tasks:
            task.cancel()
        for task in self.agy_tasks:
            try:
                await task
            except _m().asyncio.CancelledError:
                pass
        for attr, method in (
            ('migration_operations', 'close'),
            ('agy_migrations', 'close'),
            ('warmup_scheduler', 'stop'),
            ('warmup_pi_service', 'close'),
            ('projects_service', 'close'),
            ('project_iterations', 'stop'),
            ('scheduler', 'stop_window_waits'),
            ('quota_guard', 'stop'),
            ('oauth_refresh_scheduler', 'stop'),
        ):
            obj = getattr(_m(), attr, None)
            if obj is not None:
                getattr(obj, method)()
        if getattr(_m(), 'account_runtime', None):
            if getattr(_m(), 'cluster_terminal_sessions', None):
                if getattr(_m(), 'cluster_runner', None):
                    if _m().cluster_runner.project_io and _m().cluster_runner.project_io.programs:
                        _m().cluster_runner.project_io.programs.close()
                    _m().cluster_runner.close()
                if getattr(_m(), 'cluster_continues', None):
                    _m().cluster_continues.close()
                _m().cluster_terminal_sessions.close()
            _m().account_runtime.stop()
        if getattr(_m(), 'cluster_service', None):
            _m().cluster_service.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if _m().V3_ENABLED and os.environ.get('V3_UPDATE_GATE_DIR') and _m().UPDATE_GATE.state()['phase'] not in ('idle', 'blocked'):
        raise RuntimeError('平台维护状态需要先对账，暂停初始化')
    if _m().V3_ENABLED and os.environ.get('V3_ORCHESTRATOR_GATEWAY_DEPENDENCY') == 'service_started':
        await wait_for_gateway_start(_m().CC2API_BASE_URL)
    controller = SlotLifecycleController()
    app.state.slot_controller = controller
    stage = initial_slot_stage()
    _m().UPDATE_GATE.set_slot_stage(stage)
    if stage == 'standby':
        # 待机槽仅执行只读 DB 校验，严禁写 SQLite、reconcile/recover 或启动后台循环。
        db_path = Path(_m().DB_PATH)
        if db_path.is_file():
            ro_conn = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=5.0)
            try:
                ro_conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
            finally:
                ro_conn.close()
    else:
        controller.activate_serving()
        await controller.activate_background()
    try:
        yield
    finally:
        await controller.shutdown()


# ---------- tasks ----------
# ---------- 项目迭代 ----------
class ProjectIterationBatchIn(BaseModel):
    """创建独立项目批次的输入。

    :param account_id: 运行账号。
    :param name: 批次名称。
    :param project_keys: 所选项目，省略时选择全部。
    :param scenario_entries: 按项目／场景选择的固定入口，省略时使用冻结默认入口。
    :param concurrency: 同账号并发，省略时按有效容量取默认值。
    :param active_projects: 活动项目池容量。
    :param rotation_steps: 连续验收通过后轮换的步数。
    :param steps_per_plan: 逻辑计划的任务数；旧策略 2 在同一 CLI 中推进。
    :param timeout_sec: 单次候选执行上限；旧策略 2 覆盖整个 CLI 计划。
    :param task_budget_sec: 新场景任务跨执行的累计工作预算。
    :param review_timeout_sec: 同模型每次逻辑评审的累计工作上限。
    :param review_budget_sec: 新场景任务全部轮次的累计评审预算。
    :param interval_min_sec: 两次计划补位的随机间隔下限。
    :param interval_max_sec: 两次计划补位的随机间隔上限。
    """
    account_id: StrictInt
    name: StrictStr = "项目迭代批次"
    project_keys: Optional[list[StrictStr]] = None
    scenario_entries: Optional[dict[StrictStr,dict[StrictStr,StrictStr]]] = None
    concurrency: Optional[StrictInt] = None
    active_projects: StrictInt = 3
    rotation_steps: StrictInt = 5
    steps_per_plan: StrictInt = 2
    timeout_sec: StrictInt = 1800
    task_budget_sec: StrictInt = 1800
    review_timeout_sec: StrictInt = 180
    review_budget_sec: StrictInt = 720
    interval_min_sec: StrictInt = 0
    interval_max_sec: StrictInt = 0

    model_config = ConfigDict(extra="forbid")


def _project_manager(*, require_catalog: bool = False, writable: bool = False) -> ProjectIterationManager:
    """取得可用的 v3 项目迭代能力。

    :param require_catalog: 新目录准入是否必须就绪；历史读取不依赖它。
    :param writable: 是否修改旧批次；新 Projects 启用时仅允许读取历史。
    :return: 项目管理器；不可用时返回明确的 HTTP 错误。
    """
    if not _m().project_iterations:
        raise HTTPException(503, _m().project_iteration_error or "项目迭代需要 v3 固定账号运行环境")
    if writable and _m().PROJECTS_AGENT_ENABLED:
        raise HTTPException(409, '旧项目批次已归入只读历史，请在 Pi Projects 中开始新工作')
    if require_catalog and _m().project_iterations.library is None:
        raise HTTPException(503, _m().project_iteration_error or "当前项目内容库不可用，历史批次仍可读取")
    return _m().project_iterations


def project_catalog() -> dict:
    """浏览预置项目和固定基线版本。@return 公开项目摘要。"""
    return _m()._project_manager(require_catalog=True).catalog()


def project_catalog_entry(key: str) -> dict:
    """读取一条项目路线。@param key 项目标识。@return 不含参考实现的路线。"""
    project = _m()._project_manager(require_catalog=True).library.projects.get(key)
    if project is None:
        raise HTTPException(404, "项目不存在")
    return project.summary(include_steps=True)


def create_project_iteration_batch(body: ProjectIterationBatchIn) -> dict:
    """创建尚未投放的独立批次。@param body 账号与项目选择。@return 批次详情。"""
    try:
        policy = body.model_dump(exclude={"account_id", "name", "project_keys", "scenario_entries"}, exclude_unset=True)
        if policy.get('concurrency', 1) is None:
            policy.pop('concurrency')
        return _m()._project_manager(require_catalog=True, writable=True).create_batch(body.account_id, body.name, body.project_keys, policy, body.scenario_entries)
    except ValueError as error:
        raise HTTPException(400, str(error))


def list_project_iteration_batches() -> list[dict]:
    """读取自动批次列表。@return 不包含账号身份材料的列表。"""
    return _m()._project_manager().batches()


def get_project_iteration_batch(bid: int) -> dict:
    """读取批次进度。@param bid 批次 ID。@return 项目与调度状态。"""
    try:
        return _m()._project_manager().batch(bid)
    except ValueError as error:
        raise HTTPException(404, str(error))


def _transition_project_batch(bid: int, action: str) -> dict:
    try:
        return _m()._project_manager(writable=True).transition(bid, action)
    except ValueError as error:
        raise HTTPException(409, str(error))


def start_project_iteration_batch(bid: int) -> dict:
    """启用批次自动推进。@param bid 批次 ID。@return 最新状态。"""
    return _m()._transition_project_batch(bid, "start")


def pause_project_iteration_batch(bid: int) -> dict:
    """暂停后续投放并收尾当前步骤。@param bid 批次 ID。@return 最新状态。"""
    return _m()._transition_project_batch(bid, "pause")


def stop_project_iteration_batch(bid: int) -> dict:
    """立即停止批次并保留全部已开始项目。@param bid 批次 ID。@return 最新状态。"""
    return _m()._transition_project_batch(bid, "stop")


def get_project_instance(iid: int) -> dict:
    """读取持久实例和路线。@param iid 实例 ID。@return 步骤及尝试详情。"""
    try:
        return _m()._project_manager().instance(iid)
    except ValueError as error:
        raise HTTPException(404, str(error))


def get_project_instance_usage(iid: int) -> dict:
    """按步骤汇总已有统计，缺少证据不冒充零消耗。

    :param iid: 项目实例 ID。
    :return: 每步骤的请求、输出和数据完整性。
    """
    instance = _m().get_project_instance(iid)
    if instance.get('content_schema') in (2, 3):
        return _m()._project_manager().scenarios.usage(iid)
    steps = {}
    for attempt in instance["attempts"]:
        item = steps.setdefault(attempt["step_id"], {"step_id": attempt["step_id"], "tokens_in": 0,
            "tokens_out": 0, "requests": 0, "attempts": 0, "known_attempts": 0})
        item["attempts"] += 1
        try:
            usage = (_m()._project_manager().step_usage(attempt["id"], _m()._usage_input_tokens)
                if attempt.get("plan_id") else _m().get_stats(attempt["run_id"]))
        except (HTTPException, OSError, ValueError):
            usage = {}
        if usage.get("usage_available"):
            item["known_attempts"] += 1
            for key in ("tokens_in", "tokens_out", "requests"):
                item[key] += usage.get(key, 0)
    for item in steps.values():
        item["complete"] = item["known_attempts"] == item["attempts"]
        if not item["known_attempts"]:
            item.update(tokens_in=None, tokens_out=None, requests=None)
    return {"instance_id": iid, "steps": list(steps.values())}


def get_project_attempt_artifacts(aid: int) -> dict:
    """读取历史成果。@param aid 步骤尝试 ID。@return 验收和文件清单。"""
    try:
        return _m()._project_manager().artifacts(aid)
    except ValueError as error:
        raise HTTPException(404, str(error))


def get_project_scenario_attempts(iid: int, tid: int) -> dict:
    """读取场景任务的实际尝试。@param iid 实例。@param tid 任务。@return 尝试与执行。"""
    try:
        return _m()._project_manager().scenarios.attempts(iid,tid)
    except ValueError as error:
        raise HTTPException(404,str(error))


def get_project_scenario_artifacts(iid: int, tid: int, evaluation_id: Optional[int] = None) -> dict:
    """读取固定场景回答与证据。@param iid 实例。@param tid 任务。@param evaluation_id 版本。@return 固定成果。"""
    try:
        return _m()._project_manager().scenarios.artifacts(iid,tid,evaluation_id)
    except ValueError as error:
        raise HTTPException(404,str(error))


def get_project_scenario_file(iid: int, tid: int, path: str, evaluation_id: Optional[int] = None) -> dict:
    """预览清单内固定文件。@param iid 实例。@param tid 任务。@param path 路径。@param evaluation_id 版本。@return 文本。"""
    try:
        return _m()._project_manager().scenarios.artifact_file(iid,tid,path,evaluation_id)
    except ValueError as error:
        raise HTTPException(404,str(error))


async def project_iterations_stream(request: Request, batch_id: int = 0, instance_id: int = 0):
    """推送页面所需状态。

    :param request: HTTP 请求。
    :param batch_id: 当前批次，零表示仅订阅批次列表。
    :param instance_id: 当前实例，非零时必须属于所选批次。
    :return: 状态事件流。
    """
    manager = _m()._project_manager()
    if batch_id:
        _m().get_project_iteration_batch(batch_id)
    if instance_id:
        instance = _m().get_project_instance(instance_id)
        if not batch_id or instance["batch_id"] != batch_id:
            raise HTTPException(400, "项目实例不属于当前批次")

    async def events():
        while not await request.is_disconnected():
            payload = {"batches": manager.batches()}
            if batch_id:
                payload["batch"] = manager.batch(batch_id)
            if instance_id:
                payload["instance"] = manager.instance(instance_id)
            yield {"event": "project-state", "data": json.dumps(payload, ensure_ascii=False)}
            await _m().asyncio.sleep(2)

    return EventSourceResponse(events())


def get_project_attempt_file(aid: int, path: str) -> dict:
    """预览固定历史文件。@param aid 尝试 ID。@param path 相对路径。@return 有界文本。"""
    try:
        return _m()._project_manager().artifact_file(aid, path)
    except ValueError as error:
        raise HTTPException(404, str(error))


def register_routes(app: FastAPI) -> None:
    """将本模块全部 FastAPI 路由按原声明顺序注册到共享 ``app`` 实例。

    :param app: 共享 FastAPI 应用实例。
    :return: None。
    """
    app.get("/api/project-catalog")(project_catalog)
    app.get("/api/project-catalog/{key}")(project_catalog_entry)
    app.post("/api/project-iteration-batches")(create_project_iteration_batch)
    app.get("/api/project-iteration-batches")(list_project_iteration_batches)
    app.get("/api/project-iteration-batches/{bid}")(get_project_iteration_batch)
    app.post("/api/project-iteration-batches/{bid}/start")(start_project_iteration_batch)
    app.post("/api/project-iteration-batches/{bid}/pause")(pause_project_iteration_batch)
    app.post("/api/project-iteration-batches/{bid}/stop")(stop_project_iteration_batch)
    app.get("/api/project-instances/{iid}")(get_project_instance)
    app.get("/api/project-instances/{iid}/usage")(get_project_instance_usage)
    app.get("/api/project-step-attempts/{aid}/artifacts")(get_project_attempt_artifacts)
    app.get('/api/project-instances/{iid}/scenario-tasks/{tid}/attempts')(get_project_scenario_attempts)
    app.get('/api/project-instances/{iid}/scenario-tasks/{tid}/artifacts')(get_project_scenario_artifacts)
    app.get('/api/project-instances/{iid}/scenario-tasks/{tid}/file')(get_project_scenario_file)
    app.get("/api/project-iterations-stream")(project_iterations_stream)
    app.get("/api/project-step-attempts/{aid}/file")(get_project_attempt_file)
