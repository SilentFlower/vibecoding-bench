"""账号管理、凭据绑定、预热、停启用与配额 `/api/accounts/*` 路由模块。"""
from __future__ import annotations

from account_environment_deletion import archive_environment
from account_environment_deletion import remember_deletion
from account_runtime import AccountRuntime
from account_runtime import RuntimeBusy
from account_runtime import atomic_json
from account_work_control import AccountWorkCoordinator
from cluster_environment_control import RemoteEnvironmentControl
from cluster_execution_grants import ExecutionScope
from cluster_nodes import AccountNodeChange
from contextlib import ExitStack
from contextlib import contextmanager
from contextlib import nullcontext
from datetime import timezone
from docker.errors import DockerException
from fastapi import HTTPException
from fastapi import Request
from projects import ProjectsService
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import StrictBool
from pydantic import StrictInt
from pydantic import StrictStr
from requests.exceptions import RequestException
from run_windows import normalize_run_window
from task_proxy import ProxySelectionConflict
from task_proxy import TaskProxyActivity
from task_proxy import read_account as read_proxy_account
from task_proxy import save_selection as save_task_proxy_selection
from task_proxy import snapshot as task_proxy_snapshot
from typing import Optional
import json
import os
import random
import re
import sqlite3
import threading
from fastapi import FastAPI
from main_runtime_bridge import main_module as _m


# ---------- accounts ----------
class AccountIn(BaseModel):
    """账号创建请求体，包含兼容旧字段名的上游代理配置。"""

    name: str
    timezone: Optional[str] = None
    upstream_proxy_scheme: Optional[str] = None
    upstream_socks5_host: Optional[str] = None
    upstream_socks5_port: Optional[int] = None
    upstream_socks5_user: Optional[str] = None
    upstream_socks5_pass: Optional[str] = None
    enabled: bool = True


class AccountCliSettingsIn(BaseModel):
    """账号 CLI 设置增量请求，省略字段保持不变。

    :param display_name: 可编辑的显示名称，null 恢复原账号标识。
    :param claude_code_version: 精确版本，null 表示继承全局。
    :param projects_capture_enabled: 当前账号在项目迭代空间的抓包开关。
    :param warmup_capture_enabled: 当前账号在养号迭代空间的抓包开关。
    """

    model_config = ConfigDict(extra="forbid")
    display_name: Optional[StrictStr] = None
    claude_code_version: Optional[StrictStr] = None
    projects_capture_enabled: StrictBool = False
    warmup_capture_enabled: StrictBool = False


def get_account_cli_settings(aid: int) -> dict:
    """读取账号版本和抓包设置，不启动任何执行。

    :param aid: 账号标识。
    :return: 权威配置和当前有效版本来源。
    """
    connection = _m().get_db()
    try:
        row = connection.execute("SELECT a.*, s.value AS display_name FROM accounts a LEFT JOIN app_settings s "
            "ON s.key='account_display_name:' || a.id WHERE a.id=? AND a.deleted_at IS NULL", (aid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "账号不存在")
    return _m()._account_cli_settings(dict(row))


def update_account_cli_settings(aid: int, body: AccountCliSettingsIn) -> dict:
    """仅保存显式提交的设置，当前执行及已有快照保持原值。

    :param aid: 账号标识。
    :param body: 显示名称、版本与两个空间开关的增量配置。
    :return: 保存后的权威配置及有效版本来源。
    """
    values = body.model_dump(exclude_unset=True)
    rename = "display_name" in values
    display_name = values.pop("display_name", None)
    if display_name is not None:
        display_name = display_name.strip()
        if not display_name or len(display_name) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in display_name):
            raise HTTPException(400, "名称须为1～128个字符，且不包含控制字符")
    if "claude_code_version" in values:
        try:
            values["claude_code_version"] = _m()._normalize_claude_code_version(values["claude_code_version"], "claude_code_version")
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
    with _m()._db_lock:
        connection = _m().get_db()
        try:
            with connection:
                row = connection.execute("SELECT a.*, s.value AS display_name FROM accounts a LEFT JOIN app_settings s "
                    "ON s.key='account_display_name:' || a.id WHERE a.id=? AND a.deleted_at IS NULL", (aid,)).fetchone()
                if row is None:
                    raise HTTPException(404, "账号不存在")
                if values:
                    columns = ", ".join(key + "=?" for key in values)
                    connection.execute(f"UPDATE accounts SET {columns} WHERE id=?", (*values.values(), aid))
                account = dict(row)
                account.update(values)
                if rename:
                    # name 参与既有路径与锁归属，显示名称独立持久化，禁止随重命名移动身份。
                    key = f"account_display_name:{aid}"
                    if display_name is None or display_name == account["name"]:
                        connection.execute("DELETE FROM app_settings WHERE key=?", (key,))
                    else:
                        connection.execute("INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,julianday('now')) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (key, display_name))
                    account["display_name"] = display_name
        finally:
            connection.close()
    return _m()._account_cli_settings(account)


class RunWindowIntervalIn(BaseModel):
    """单个账号当地时间段，跨午夜由开始星期归属。"""

    model_config = ConfigDict(extra="forbid")
    start: StrictStr
    end: StrictStr


class RunWindowConfigIn(BaseModel):
    """账号运行窗口配置；时区沿用固化环境，不接受单独覆盖。"""

    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    days: list[StrictInt]
    intervals: list[RunWindowIntervalIn]


def get_account_run_window(aid: int) -> dict:
    """返回账号当地时钟及运行时段，不唤醒环境或申请执行许可。

    :param aid: bench 账号标识。
    :return: 公开运行窗口摘要。
    """
    connection = _m().get_db()
    try:
        row = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "账号不存在")
    return _m()._account_run_window(dict(row), public=True)


def update_account_run_window(aid: int, body: RunWindowConfigIn) -> dict:
    """保存 v3 账号当地时段，仅约束后续执行，不打断当前整轮。

    :param aid: bench 账号标识。
    :param body: 开关、星期及当地时间区间。
    :return: 保存成功及当前公开窗口摘要。
    """
    if not _m().account_runtime:
        raise HTTPException(409, "运行时段配置仅适用于 v3 固定账号环境")
    try:
        configuration = normalize_run_window({"schema": 1, **body.model_dump()})
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    connection = _m().get_db()
    try:
        row = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "账号不存在")
    with _m()._oauth_owner_lock(row["name"]):
        with _m()._db_lock:
            connection = _m().get_db()
            try:
                with connection:
                    current = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
                    if current is None:
                        raise HTTPException(404, "账号不存在")
                    saved = json.dumps(configuration, separators=(",", ":"))
                    connection.execute("UPDATE accounts SET run_window_json=? WHERE id=?", (saved, aid))
                    account = {**dict(current), "run_window_json": saved}
            finally:
                connection.close()
    return {"ok": True, "run_window": _m()._account_run_window(account, public=True)}


class WarmupConfigIn(BaseModel):
    """账号 cc2api 绑定、养号间隔与普通任务/养号共用额度阈值。

    :param cc2api_account_id: 可选网关账号；省略或 null 表示保留当前绑定
    :param enabled: 是否启用养号
    :param interval_min_hours: 最小随机间隔小时数
    :param interval_max_hours: 最大随机间隔小时数
    :param warmup_quota_5h_limit_percent: 兼容字段名；5h 已用整数阈值，null 关闭，省略保留
    :param warmup_quota_7d_limit_percent: 兼容字段名；7d 已用整数阈值，null 关闭，省略保留
    """

    cc2api_account_id: Optional[StrictInt] = None
    enabled: bool = False
    interval_min_hours: int = 3
    interval_max_hours: int = 5
    warmup_quota_5h_limit_percent: Optional[StrictInt] = None
    warmup_quota_7d_limit_percent: Optional[StrictInt] = None


class WarmupProjectsResumeIn(BaseModel):
    """恢复原工程时仅按明确请求调整独立养号计划。

    :param enable_schedule: 省略保留原计划，显式布尔值才改变开关。
    """
    enable_schedule: StrictBool | None = None
    model_config = ConfigDict(extra='forbid')


def _oauth_owner_transition_blocker(account: dict, login_sid: Optional[str] = None, *, refresh_operation_id: Optional[str] = None) -> Optional[str]:
    """
    查找会让 AT/RT 所有权切换不安全的活跃工作。

    :param account: accounts 表行
    :param login_sid: 提交时允许的当前登录会话；其他登录仍阻塞
    :param refresh_operation_id: 已由具体登录协调器核对实际停止的原RT父操作。
    :return: 阻塞原因；账号空闲时返回 None
    """
    owner = _m().pi_owners.owner(int(account['id'])) if _m().pi_owners else None
    connection = _m().get_db()
    try:
        pending = connection.execute('SELECT value FROM app_settings WHERE key=?',
            (f"account_work_control:{account['id']}",)).fetchone()
        if pending and json.loads(pending['value'])['phase'] in ('pending', 'draining', 'reconcile'):
            return '账号整体启停仍待核对，请先完成原控制操作'
    finally:
        connection.close()
    if owner:
        return f"账号正在由 {owner['kind']} Pi 指挥（代次 {owner['generation']}）"
    if _m().cluster_runner and _m().cluster_runner.project_io and _m().cluster_runner.project_io.programs:
        try:
            if _m().cluster_runner.project_io.programs.active(account['id']):
                return '账号存在未收口的节点独立程序，请先停止原验收'
        except (OSError,ValueError):
            return '账号节点独立程序记录需要核对'
    conn = _m().get_db()
    try:
        active_run = conn.execute(
            "SELECT id, status FROM runs WHERE account_id=? "
            "AND status IN ('queued','running','stopping','quota_wait') ORDER BY created_at LIMIT 1",
            (account["id"],),
        ).fetchone()
        remote = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_executions'").fetchone():
            remote = conn.execute("SELECT source,phase FROM node_executions WHERE account_id=? "
                "AND phase<>'closed' AND source<>? AND operation_id<>? ORDER BY created_at LIMIT 1",
                (account['id'], 'login:' + login_sid if login_sid else '', refresh_operation_id or '')).fetchone()
    finally:
        conn.close()
    if active_run:
        return f"run {active_run['id']} 当前为 {active_run['status']}"
    if remote:
        return '账号存在未收口的节点执行，需先核对原作业'
    if _m().continue_manager and _m().continue_manager.has_active_account(int(account["id"])):
        return "账号存在活跃的继续对话会话"
    if _m().login_manager and _m().login_manager.has_active_name(str(account["name"])):
        own_login = _m().login_manager.get(login_sid) if login_sid else None
        if not own_login or own_login.name != account["name"]:
            with _m().login_manager._lock:
                reserved=bool(login_sid and _m().login_manager._name_locks.get(account['name'])==login_sid)
            if not reserved:
                return "账号存在活跃的登录或重授权会话"
    return None


def _remote_login_admission(account: dict, sid: str, refresh_scope: ExecutionScope | None) -> None:
    """沿原业务活动门禁检查明确登录，原RT父来源由协调器先核对。

    :param account: 当前独立账号。
    :param sid: 原登录标识。
    :param refresh_scope: 已确认原Node实际停止的RT维护。
    :return: None；其它活动继续阻塞。
    """
    blocker=_m()._oauth_owner_transition_blocker(account,sid,
        refresh_operation_id=refresh_scope.operation_id if refresh_scope else None)
    if blocker:
        raise ValueError('账号仍有活动工作：'+blocker)


def _save_remote_login_authorization(account: dict, snapshot: dict, version: str) -> None:
    """在原owner锁内保存Node新授权镜像、来源证明和原独立登录状态。

    :param account: 原已有独立账号。
    :param snapshot: 已核对Scope和摘要的受信Node快照。
    :param version: 本次实际冻结CLI版本。
    :return: None；任一阶段失败继续保留节点材料和中央维护。
    """
    if _m().credential_ownership is None:
        raise ValueError('原凭据所有权服务尚未就绪')
    profile=_m().PROFILES_DIR/account['name']
    identity=snapshot['identity']
    with _m()._profile_lock(account['name']):
        try:
            top=json.loads((profile/'.claude.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            raise ValueError('原管理镜像身份文件需要核对') from None
        if not isinstance(top,dict):
            raise ValueError('原管理镜像身份文件需要核对')
        _m()._sync_cc2api_credentials_to_profile_locked(account['name'],snapshot['material'])
        tiers={target:snapshot['material'][source] for source,target in
            (('subscription_type','subscriptionType'),('rate_limit_tier','rateLimitTier'))
            if snapshot['material'].get(source) is not None}
        if tiers:
            credentials=json.loads((profile/'.credentials.json').read_text(encoding='utf-8'))
            credentials['claudeAiOauth'].update(tiers)
            atomic_json(profile/'.credentials.json',credentials)
            _m()._make_worker_owned(profile/'.credentials.json')
        top['oauthAccount']={'emailAddress':identity['email'],'accountUuid':identity['account_uuid']}
        if identity.get('organization_uuid') is not None:
            top['oauthAccount']['organizationUuid']=identity['organization_uuid']
        if identity.get('user_id') is not None:
            top['userID']=identity['user_id']
        else:
            top.pop('userID',None)
        atomic_json(profile/'.claude.json',top)
        _m()._make_worker_owned(profile/'.claude.json')
    # 原只读设备核验自行取得profile锁；在此先释放不可重入的短文件锁。
    _m().credential_ownership.record_local_authorization(account['id'],version)
    with _m()._db_lock:
        connection=_m().get_db()
        try:
            with connection:
                row=connection.execute('SELECT * FROM accounts WHERE id=?',(account['id'],)).fetchone()
                if (row is None or row['name']!=account['name'] or row['cc2api_account_id'] is not None
                        or row['deleted_at'] is not None):
                    raise ValueError('原登录账号归属已经变化')
                connection.execute('DELETE FROM account_quota_states WHERE account_id=?',(account['id'],))
                connection.execute('DELETE FROM quota_observation_cursors WHERE account_id=?',(account['id'],))
                connection.execute('UPDATE accounts SET enabled=1 WHERE id=?',(account['id'],))
        finally:
            connection.close()


def _save_remote_draft_profile(name: str, documents: dict) -> None:
    """在原profile锁内镜像已核对的完整草稿授权，未知配置字段完整保留。

    :param name: 原冻结名称。
    :param documents: 具体草稿协调器已验证的固定文件集合。
    :return: None；文件失败保留中央提交记录及Node授权。
    """
    if _m().cluster_draft_logins is None or _m().account_runtime is None:
        raise ValueError('原节点草稿服务尚未就绪')
    connection=_m().get_db()
    try:
        environment=connection.execute('SELECT * FROM account_environments WHERE name=?',(name,)).fetchone()
    finally:
        connection.close()
    if environment is None:
        raise ValueError('原节点草稿环境需要核对')
    row=_m()._remote_draft_record(dict(environment))
    if row is None:
        raise ValueError('原节点草稿范围需要核对')
    _m().cluster_draft_logins.ledger.admit(row['operation_id'])
    allowed={'.claude.json','.claude/.credentials.json','.claude/settings.json'}
    if set(documents)-allowed or not {'.claude.json','.claude/.credentials.json'}<=set(documents):
        raise ValueError('原节点草稿授权文件尚未完整')
    AccountRuntime._local_oauth(documents['.claude/.credentials.json'])
    with _m()._profile_lock(name):
        profile=_m().PROFILES_DIR/name
        drafts=_m()._login_drafts()
        drafts._safe_tree(profile,_m().PROFILES_DIR)
        drafts.save(dict(environment),phase='submitting')
        for source,target in (('.claude.json','.claude.json'),('.claude/.credentials.json','.credentials.json'),
                ('.claude/settings.json','settings.json')):
            if source in documents:
                atomic_json(profile/target,documents[source])
                _m()._make_worker_owned(profile/target)
        _m()._make_worker_owned(profile)


def _record_remote_draft_authorization(account_id: int, version: str) -> None:
    """按原Owner当前Node资料登记首次独立授权。:param account_id: 真实账号。:param version: 原版本。:return: None。"""
    if _m().credential_ownership is None:
        raise ValueError('原凭据所有权服务尚未就绪')
    _m().credential_ownership.record_local_authorization(account_id,version)


def _save_remote_bound_login_authorization(account: dict, snapshot: dict, version: str) -> None:
    """镜像原Gateway当前凭据，绑定账号继续保持原设备、策略与额度。

    :param account: 原绑定账号。
    :param snapshot: 协调器核验的权威快照及本次身份。
    :param version: 本次冻结CLI版本。
    :return: None；文件发布失败保留原登录维护。
    """
    scope=ExecutionScope.model_validate(snapshot['scope'])
    if (scope.account_id!=account['id'] or scope.gateway_account_id!=account.get('cc2api_account_id')
            or scope.gateway_account_id is None or snapshot['version']!=version):
        raise ValueError('原绑定新授权的镜像来源已经变化')
    profile=_m().PROFILES_DIR/account['name']
    identity=snapshot['identity']
    with _m()._profile_lock(account['name']):
        try:
            top=json.loads((profile/'.claude.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):
            raise ValueError('原管理镜像身份文件需要核对') from None
        if not isinstance(top,dict) or top.get('userID')!=identity['user_id']:
            raise ValueError('原绑定设备与新授权身份不一致')
        oauth=top.get('oauthAccount')
        if not isinstance(oauth,dict):
            raise ValueError('原绑定账号身份文件需要核对')
        _m()._sync_cc2api_credentials_to_profile_locked(account['name'],snapshot['material'])
        oauth.update(emailAddress=identity['email'],accountUuid=identity['account_uuid'])
        if identity.get('organization_uuid') is not None:
            oauth['organizationUuid']=identity['organization_uuid']
        atomic_json(profile/'.claude.json',top)
        _m()._make_worker_owned(profile/'.claude.json')


def _require_oauth_owner_transition_idle(account: dict) -> None:
    """
    要求账号在 cc2api 绑定所有权切换前没有活跃 worker。

    :param account: accounts 表行
    :return: None
    """
    blocker = _m()._oauth_owner_transition_blocker(account)
    if blocker:
        raise HTTPException(409, f"账号凭据所有权暂不能切换：{blocker}，请先停止并收口")


def _account_owner_transition(account, target_id, *, handoff_credentials=True, record=None):
    """按原人工归属选择凭据交接的实际执行位置。"""
    if _m().cluster_service and _m().cluster_service.store.assignment(account['id'])['kind']=='ssh':
        if _m().cluster_runner is None or _m().cluster_runner.owners is None:
            raise ValueError('所属节点凭据交接服务尚未就绪')
        return _m().cluster_runner.owners.transition(account,target_id,handoff_credentials=handoff_credentials,record=record)
    return _m().account_runtime.owner_transition(account,target_id,handoff_credentials=handoff_credentials)


def _sync_owner_credentials(account):
    """原owner锁内向实际所有者发布已镜像的当前凭据。"""
    if _m().cluster_service and _m().cluster_service.store.assignment(account['id'])['kind']=='ssh':
        with _m()._account_owner_transition(account,account['cc2api_account_id']):
            pass
        return
    _m().account_runtime.sync_credentials(_m().account_runtime._row(account['name'],account['id']),account)


@contextmanager
def _runtime_owner_transition(account: dict, target_id: Optional[int], needed: bool = True,
    *, handoff_credentials: bool = True):
    """在所有权事务期间协调固定环境和两端 API 门禁。

    :param account: 修改前账号
    :param target_id: 修改后绑定，None 表示解绑或删除
    :param needed: 是否实际修改所有权
    :param handoff_credentials: 显式删除本地账号时不发布运行凭据
    :return: 持有相应门禁的上下文
    """
    if not _m().account_runtime or not needed:
        yield
        return
    try:
        with _m()._profile_lock(account["name"]):
            with _m()._account_owner_transition(account, target_id, handoff_credentials=handoff_credentials):
                yield
    except (ValueError, ConnectionError) as exc:
        raise HTTPException(409, _m()._redact_cc2api_error(exc))


def _require_cc2api_binding_available(
    bench_account_id: int,
    cc2api_account_id: int,
) -> None:
    """
    要求 cc2api 账号尚未绑定到其他可见 bench 账号。

    :param bench_account_id: 当前 bench accounts.id
    :param cc2api_account_id: 待绑定的 cc2api 账号 ID
    :return: None
    """
    conn = _m().get_db()
    try:
        bound = conn.execute(
            "SELECT id FROM accounts WHERE cc2api_account_id=? AND id!=? "
            "AND deleted_at IS NULL LIMIT 1",
            (cc2api_account_id, bench_account_id),
        ).fetchone()
    finally:
        conn.close()
    if bound:
        raise HTTPException(409, "该 cc2api 账号已绑定其他 bench 账号")


def _guard_remote_draft_name(name: str) -> None:
    """在原名称锁内保护节点草稿与尾段标记，创建和新登录共用同一边界。"""
    connection=_m().get_db()
    try:
        table=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_login_drafts'").fetchone()
        pending=(connection.execute("SELECT 1 FROM node_login_drafts d JOIN account_environments e ON e.environment_id=d.environment_id "
            "WHERE e.name=? AND (d.phase<>'closed' OR d.saved_account_id IS NULL)",(name,)).fetchone() if table else None)
    finally:
        connection.close()
    if pending:
        raise ValueError('该名称属于节点登录草稿，请继续原登录并提交保存')
    if _m().account_runtime and _m().login_manager and (_m().BENCH_DATA/'login-drafts').exists():
        drafts=_m()._login_drafts()
        if any(row['name']==name and drafts.record(row).get('node_id') is not None for row in drafts.rows()):
            raise ValueError('原节点登录草稿仍在保存或清理，请先收口原操作')


def create_account(body: AccountIn):
    """在原名称锁内保护节点草稿，只通过完整登录提交创建其正式账号。

    :param body: 原账号导入配置。
    :return: 原导入结果；节点草稿继续使用独立提交入口。
    """
    with _m()._oauth_owner_lock(body.name):
        try:
            _m()._guard_remote_draft_name(body.name)
        except (ValueError,OSError,TypeError):
            raise HTTPException(409,'原登录草稿归属需要核对，请先继续或收口原操作') from None
        return _m()._create_account_locked(body)


def _create_account_locked(body: AccountIn):
    """创建已有 profile 对应的账号记录并初始化工程额度闸线。

    :param body: 账号名、代理配置、时区及启用状态。
    :return: 账号标识及可选的软删除恢复标记。
    """
    pp = _m().PROFILES_DIR / body.name
    if not pp.exists() or not any(pp.iterdir()):
        raise HTTPException(
            400,
            f"profile empty or missing: {pp}. "
            f"Run scripts/init-account.sh {body.name} first.",
        )
    try:
        proxy_scheme = _m()._normalize_upstream_proxy_scheme(body.upstream_proxy_scheme)
        timezone = _m()._normalize_account_timezone(body.timezone)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                soft_deleted_row = conn.execute(
                    "SELECT id FROM accounts WHERE name=? AND deleted_at IS NOT NULL",
                    (body.name,),
                ).fetchone()
                if soft_deleted_row:
                    account_id = _m()._restore_deleted_account(
                        conn,
                        int(soft_deleted_row["id"]),
                        body.name,
                        proxy_scheme,
                        body.upstream_socks5_host,
                        body.upstream_socks5_port,
                        body.upstream_socks5_user,
                        body.upstream_socks5_pass,
                        timezone,
                        int(body.enabled),
                    )
                    return {"id": account_id, "restored": True}
                restored_account_id = _m()._infer_deleted_account_id(conn, body.name)
                columns = (
                    "id, name, profile_path, upstream_proxy_scheme, "
                    "upstream_socks5_host, upstream_socks5_port, "
                    "upstream_socks5_user, upstream_socks5_pass, timezone, enabled, "
                    "warmup_quota_5h_limit_percent, warmup_quota_7d_limit_percent"
                ) if restored_account_id is not None else (
                    "name, profile_path, upstream_proxy_scheme, "
                    "upstream_socks5_host, upstream_socks5_port, "
                    "upstream_socks5_user, upstream_socks5_pass, timezone, enabled, "
                    "warmup_quota_5h_limit_percent, warmup_quota_7d_limit_percent"
                )
                values_sql = "(?,?,?,?,?,?,?,?,?,?,?,?)" if restored_account_id is not None else "(?,?,?,?,?,?,?,?,?,?,?)"
                base_values = (
                    body.name,
                    f"profiles/{body.name}",
                    proxy_scheme,
                    body.upstream_socks5_host,
                    body.upstream_socks5_port,
                    body.upstream_socks5_user,
                    body.upstream_socks5_pass,
                    timezone,
                    int(body.enabled),
                    _m()._DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,
                    _m()._DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,
                )
                values = ((restored_account_id,) + base_values) if restored_account_id is not None else base_values
                cur = conn.execute(
                    f"INSERT INTO accounts({columns}) VALUES{values_sql}",
                    values,
                )
                return {"id": restored_account_id if restored_account_id is not None else cur.lastrowid}
        except sqlite3.IntegrityError as e:
            raise HTTPException(400, f"account exists: {e}")
        finally:
            conn.close()


task_proxy_activity = TaskProxyActivity()


class TaskProxySelectionIn(BaseModel):
    """仅由受信任桥提供的比较版本与连接。"""
    model_config = ConfigDict(extra='forbid')
    selection_revision: StrictStr
    connection: StrictStr
    operation_id: StrictStr


def get_task_proxy_selection(aid: int):
    """返回受信任桥使用的选择快照，桥负责公开字段投影。@param aid 任务ID。@return 私有内部快照。"""
    if not _m().V3_ENABLED:
        raise HTTPException(404)
    try:
        return task_proxy_snapshot(read_proxy_account(_m().get_db, aid), _m().cc2api_client._request, os.environ.get('V3_INTERNAL_TOKEN', ''))
    except LookupError:
        raise HTTPException(404, '任务账号已不可用') from None
    except (ValueError, ConnectionError, OSError, RuntimeError):
        raise HTTPException(503, '代理配置暂不可读取，请稍后重试') from None


def put_task_proxy_selection(aid: int, body: TaskProxySelectionIn):
    """沿原维护锁保存桥解析后的代理选择。@param aid 任务ID。@param body 私有选择。@return 内部快照。"""
    if not _m().V3_ENABLED or not _m().account_runtime or not _m().login_manager:
        raise HTTPException(503, '代理配置服务尚未就绪')
    try:
        with _m().UPDATE_GATE.admission('task-proxy-selection'), _m().task_proxy_activity.track(body.operation_id):
            def authorize(account):
                """在身份锁内领取已登记的切线。@param account 当前账号。@return 操作ID。"""
                result = _m().cc2api_client._request('POST', f'/admin/runtime/task-proxy-operations/{body.operation_id}/claim',
                    {'account_id': aid, 'gateway_account_id': account.get('cc2api_account_id'),
                     'selection_revision': body.selection_revision, 'connection': body.connection})
                if result.get('claimed') is not True:
                    raise ProxySelectionConflict('代理切换授权已失效，请重新读取')
                return body.operation_id
            return save_task_proxy_selection(aid, body.model_dump(exclude={'operation_id'}), _m().get_db, _m()._db_lock, _m().account_runtime,
                _m()._oauth_owner_lock, _m()._profile_lock, _m().login_manager.has_active_name, _m().cc2api_client._request,
                os.environ.get('V3_INTERNAL_TOKEN', ''), _m().credential_ownership.guard if _m().credential_ownership else None, authorize)
    except LookupError:
        raise HTTPException(404, '任务账号已不可用') from None
    except ProxySelectionConflict as error:
        raise HTTPException(409, {'code': error.code}) from None
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, ConnectionError, DockerException):
        raise HTTPException(409, '代理切换未完成，请核对账号空闲状态并重新读取配置') from None


def account_node_assignment(aid: int) -> dict:
    """读取账号的权威执行节点。:param aid: 账号ID。:return: 公开归属及版本。"""
    if not _m().cluster_service:
        raise HTTPException(503, '节点管理服务尚未就绪')
    try:
        return _m().cluster_service.store.assignment(aid)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None


def agy_node_assignments() -> dict:
    """读取已登记 AGY 的归属。@return 已登记账号和固定节点。"""
    if _m().agy_placement is None:
        raise HTTPException(503, 'AGY 节点服务尚未就绪')
    return {'items': _m().agy_placement.store.agy_assignments()}


def agy_node_assignment(account_id: int) -> dict:
    """读取一个 AGY 网关账号的持久节点。@param account_id 网关账号。@return 原分配及版本。"""
    if _m().agy_placement is None:
        raise HTTPException(503, 'AGY 节点服务尚未就绪')
    try:
        result = _m().agy_placement.store.agy_assignment(account_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None
    row = _m().lookup_agy_environment(_m().account_runtime, account_id)
    return {**result, 'migration_ready': result['phase'] == 'ready' and row['generation'] > 0
        and row['state'] in ('ready', 'stopped')}


@contextmanager
def _node_migration_guard(aid: int):
    """在owner/profile顺序中冻结账号并核对中央作业，环境锁由排空后的协调器取得。

    :param aid: 原中央账号。
    :return: 当前账号与权威环境的互斥上下文。
    """
    if not _m().account_runtime:
        raise ValueError('账号运行时尚未就绪')
    connection = _m().get_db()
    try:
        original = _m()._get_available_account(connection, aid, include_disabled=True)
    finally:
        connection.close()
    if original is None:
        raise ValueError('账号不存在')
    original = dict(original)
    with ExitStack() as locks:
        for guard in (_m()._oauth_owner_lock(original['name']), _m()._profile_lock(original['name'])):
            if not guard.acquire(blocking=False):
                raise RuntimeBusy('账号身份或配置正在操作，请先等待原操作完成')
            locks.callback(guard.release)
        connection = _m().get_db()
        try:
            current = _m()._get_available_account(connection, aid, include_disabled=True)
            row = connection.execute('SELECT * FROM account_environments WHERE account_id=?', (aid,)).fetchone()
        finally:
            connection.close()
        if (current is None or current['name'] != original['name'] or current['profile_path'] != original['profile_path']
                or row is None):
            raise ValueError('账号或环境已变化，请重新读取归属')
        account, environment = dict(current), dict(row)
        if 'account_deletion' in json.loads(environment['fingerprint_json']):
            raise RuntimeBusy('原工程账号正在删除')
        _m()._require_oauth_owner_transition_idle(account)
        if _m().credential_ownership:
            _m().credential_ownership.guard(account)
        if _m().account_runtime.environment_jobs(environment['environment_id']):
            raise RuntimeBusy('账号仍有实际CLI作业，请先收口')
        yield account, environment


def set_initial_account_node(aid: int, body: AccountNodeChange) -> dict:
    """人工选择首次执行节点。:param aid: 账号。:param body: 目标及原版本。:return: 持久归属。"""
    if not _m().cluster_service or not _m().account_runtime:
        raise HTTPException(503, '节点管理服务尚未就绪')
    connection = _m().get_db()
    try:
        account = _m()._get_available_account(connection, aid, include_disabled=True)
    finally:
        connection.close()
    if account is None:
        raise HTTPException(404, '账号不存在')
    account = dict(account)
    try:
        with _m().UPDATE_GATE.admission('account-node-placement'), _m()._oauth_owner_lock(account['name']), _m()._profile_lock(account['name']):
            return _m().cluster_service.assign_initial(account, _m().account_runtime, body.node_id, body.revision)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None


account_work_coordinator: Optional[AccountWorkCoordinator] = None
gateway_work_coordinator: Optional[AccountWorkCoordinator] = None
_account_work_coordinator_lock = threading.Lock()


def _account_work_activity(aid: int) -> int:
    """读取真实任务占用。:param aid: 账号。:return: 尚未收口的占用数量。"""
    connection = _m().get_db()
    try:
        count = connection.execute("SELECT COUNT(*) FROM runs WHERE account_id=? AND status IN ('queued','running','stopping','quota_wait')", (aid,)).fetchone()[0]
    finally:
        connection.close()
    for service in (_m().projects_service, _m().warmup_pi_service):
        if service is not None:
            with service.lock:
                count += int(aid in service.controllers)
    if _m().continue_manager:
        count += int(_m().continue_manager.has_active_account(aid))
    if _m().account_runtime:
        with _m().account_runtime.lock:
            count += sum(job['row']['account_id'] == aid for job in _m().account_runtime.jobs.values())
    if _m().cluster_terminal_sessions:
        count += len(_m().cluster_terminal_sessions.ledger.active(aid))
    if _m().cluster_runner and _m().cluster_runner.project_io and _m().cluster_runner.project_io.programs:
        count += len(_m().cluster_runner.project_io.programs.active(aid))
    return count


def _stop_account_work(aid: int) -> None:
    """沿原执行身份停止任务并保留独立计划。:param aid: 账号。:return: None。"""
    failures = []

    def stop(action):
        try:
            action()
        except Exception as error:
            failures.append(error)

    for service in (_m().projects_service, _m().warmup_pi_service):
        if service is not None:
            stop(lambda service=service: service.pause(aid, disable_schedule=False))
    connection = _m().get_db()
    try:
        runs = [row['id'] for row in connection.execute("SELECT id FROM runs WHERE account_id=? AND status IN ('queued','running','stopping','quota_wait')", (aid,))]
        batches = [row['id'] for row in connection.execute("SELECT id FROM project_iteration_batches WHERE account_id=? AND status IN ('active','pausing','stopping')", (aid,))] if _m().project_iterations else []
    finally:
        connection.close()
    for bid in batches:
        stop(lambda bid=bid: _m().project_iterations.transition(bid, 'stop'))
    for rid in runs:
        stop(lambda rid=rid: _m()._stop_project_run(rid, recover_stopping=True))
    if _m().continue_manager:
        with _m().continue_manager._lock:
            sessions = [sid for sid, session in _m().continue_manager.sessions.items() if session.account_id == aid]
        for sid in sessions:
            stop(lambda sid=sid: _m().continue_manager.cleanup(sid))
    if _m().cluster_terminal_sessions:
        for execution in _m().cluster_terminal_sessions.ledger.active(aid):
            stop(lambda execution=execution: _m().cluster_terminal_sessions.stop(execution['operation_id']))
    if _m().cluster_runner and _m().cluster_runner.project_io and _m().cluster_runner.project_io.programs:
        programs = _m().cluster_runner.project_io.programs
        for program in programs.active(aid):
            stop(lambda program=program: programs.cancel(program))
    if failures:
        raise RuntimeBusy('部分工作停止结果需要核对，请继续整体停用以接续原操作') from failures[0]


def _settle_account_environment(account: dict, enabled: bool, stop_id: str | None) -> None:
    """只对原绑定的已有环境收尾或准备，保留独立的资格和接单偏好。

    :param account: 仍由原启停操作持有的账号。
    :param enabled: 本次实际目标。
    :param stop_id: 尚待收口的停用编号，没有旧操作时使用当前启停编号。
    :return: 已完成，首次登记继续由原入口负责。
    """
    from agy_environment import lookup as lookup_agy
    from cluster_ssh import NodeSshError

    gateway_id = account.get('cc2api_account_id')
    if not _m().account_runtime or gateway_id is None:
        return
    agy = account['id'] is None
    if agy:
        row = lookup_agy(_m().account_runtime, gateway_id)
    else:
        connection = _m().get_db()
        try:
            stored = connection.execute('SELECT e.* FROM account_environments e JOIN accounts a ON e.account_id=a.id '
                'WHERE a.id=? AND a.cc2api_account_id=? AND a.deleted_at IS NULL', (account['id'], gateway_id)).fetchone()
            row = dict(stored) if stored else None
        finally:
            connection.close()
    if not row or row['state'] == 'retired':
        return
    remote = False
    if _m().cluster_service:
        assignment = (_m().cluster_service.store.agy_assignment(gateway_id) if agy
            else _m().cluster_service.store.assignment(account['id']))
        if assignment['phase'] != 'ready':
            raise RuntimeBusy('账号正在迁移，等待原节点归属稳定')
        if assignment['kind'] == 'ssh':
            remote = True
            node = _m().cluster_service.store.get(assignment['node_id'])
            prepared = json.loads(node['preparation_json'] or '{}')
            if prepared.get('state') != 'prepared' or prepared.get('release') != _m().account_runtime.release_id:
                raise RuntimeBusy('所属节点正在升级，完成后接续账号启停')
    if not agy and _m()._transport_install_blocked(account):
        raise RuntimeBusy('账号正在升级，完成后接续启停')
    try:
        repair_partial = False
        if enabled and not agy and row['state'] in ('ready', 'cli_reconcile') and row['isolation_version'] == 2:
            # 角色只有部分存活时直接唤醒会进入对账。确认同代角色后走原空闲停机流程，再按新镜像准备。
            roles = (_m().cluster_service.remote_summary(row, _m().account_runtime, _m()._resolve_account_cli_version(account)[0])['role_status']
                if remote else _m().account_runtime.role_status(row))
            states = {roles.get(role) for role in ('cli', 'network', 'sender')}
            repair_partial = ('running' in states and len(states) > 1
                and states <= {'running', 'exited', 'dead', 'created'})
        if not agy and stop_id and row['generation'] > 0:
            # 丢失停止回执后，重新启用也要先核对同一操作留下的许可，严禁清理其它维护。
            with ExitStack() as locks:
                if remote:
                    node_id = assignment['node_id']
                    locks.enter_context(_m().cluster_service.migration_nodes({'source_node_id': node_id, 'target_node_id': node_id}))
                locks.enter_context(_m()._oauth_owner_lock(account['name']))
                locks.enter_context(_m()._profile_lock(account['name']))
                if _m().cluster_service and _m().cluster_service.store.assignment(account['id']) != assignment:
                    raise RuntimeBusy('账号节点正在切换')
                if remote:
                    RemoteEnvironmentControl(_m().cluster_service, _m().account_runtime, _m().cc2api_client, _m()._quota_identity).call(
                        row, 'environment-maintenance', {'operation': 'stop', 'expected_generation': row['generation']},
                        work_stop=stop_id, recover_only=enabled and not repair_partial)
                else:
                    _m().account_runtime.maintenance(row['environment_id'], 'stop', row['generation'],
                        work_stop=stop_id, recover_only=enabled and not repair_partial)
            if not enabled:
                return
        if enabled:
            config = _m().cc2api_client._request('GET', f'/admin/runtime/accounts/{gateway_id}/config')
            if config.get('account_id') != gateway_id or config.get('platform') != ('antigravity' if agy else 'claude_code'):
                raise ValueError('账号运行配置归属已变化')
            # 资格和接单偏好独立保存。待授权的账号保留工作选择，授权恢复前由网关阻止调度。
            ownership = config.get('credential_ownership')
            if (config.get('status') != 'active'
                    or agy and config.get('credential_state', {}).get('phase') != 'ready'
                    or not agy and ownership is not None and (
                        ownership.get('owner') != 'gateway' or ownership.get('phase') != 'ready')):
                return
            binding = _m().v3_transport(gateway_id, wake=True, prepare_tui=not agy and config.get('request_backend') == 'tui_v2')
            if not binding or binding.get('account_id') != gateway_id or binding.get('environment_id') != row['environment_id']:
                raise ValueError('账号环境准备回执与原绑定不一致')
        elif agy and row['state'] != 'stopped':
            # API 响应结束后仍可能有工具轮或原生工作。沿原节点门禁等待，继续复用环境页的停止校验。
            active = _m().cc2api_client._request('GET', f'/admin/runtime/accounts/{gateway_id}/lease')
            if any(active.get(key) for key in ('active', 'waiting', 'importing', 'tui_pending', 'holders', 'lease')):
                raise RuntimeBusy('等待反重力原请求或工具轮收尾')
            _m().v3_environment_maintenance(row['environment_id'], {'operation': 'stop', 'expected_generation': row['generation']})
    except NodeSshError as error:
        if error.reason in ('timeout', 'connection_failed'):
            raise RuntimeBusy('正在等待原账号环境可用') from error
        raise
    except HTTPException as error:
        cause = error.__context__
        if (isinstance(cause, (RuntimeBusy, OSError, RequestException))
                or isinstance(cause, NodeSshError) and cause.reason in ('timeout', 'connection_failed')):
            raise RuntimeBusy('正在等待原账号环境可用') from error
        raise ValueError('账号环境或凭据需要核对') from error


def _account_work_controller(*, gateway_only: bool = False) -> AccountWorkCoordinator:
    """取得当前进程的账号启停协调器。@param gateway_only 使用独立网关账号编号。@return 共享协调器。"""
    with _m()._account_work_coordinator_lock:
        controller = _m().gateway_work_coordinator if gateway_only else _m().account_work_coordinator
        if controller is None:
            controller = AccountWorkCoordinator(lambda: _m().get_db(), _m()._db_lock, _m()._oauth_owner_lock, _m().cc2api_client,
                _m()._stop_account_work, _m()._account_work_activity, environment=_m()._settle_account_environment, gateway_only=gateway_only)
            if gateway_only:
                _m().gateway_work_coordinator = controller
            else:
                _m().account_work_coordinator = controller
        return controller


class AccountWorkIn(BaseModel):
    """整体启停目标。:param enabled: 是否允许账号工作。"""
    enabled: StrictBool
    model_config = ConfigDict(extra='forbid')


def account_work_status(aid: int) -> dict:
    """读取整体启停进度。:param aid: 账号。:return: 实际观察。"""
    try:
        return _m()._account_work_controller().snapshot(aid)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None


def change_account_work(aid: int, body: AccountWorkIn) -> dict:
    """协调账号整体启停。:param aid: 账号。:param body: 目标。:return: 收尾进度。"""
    try:
        # 已受理的管理请求沿用原准入，避免在平台刚切入维护时重复申请。
        with nullcontext() if _m().UPDATE_GATE.continuing() else _m().UPDATE_GATE.admission('account-work-control'):
            return _m()._account_work_controller().change(aid, body.enabled)
    except (ValueError, RuntimeBusy) as error:
        raise HTTPException(409, str(error)) from None
    except (ConnectionError, OSError):
        raise HTTPException(503, '整体启停结果待核对，请按原账号重试') from None


def gateway_account_work(gateway_id: int, request: Request, body: Optional[AccountWorkIn] = None) -> dict:
    """按原关联定位整体控制入口。:param gateway_id: 网关账号。:param request: 原方法。:param body: 目标。:return: 实际进度。"""
    if request.method == 'PUT' and body is None:
        raise HTTPException(422, '请提交整体启停目标')
    connection = _m().get_db()
    try:
        row = connection.execute('SELECT id FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL', (gateway_id,)).fetchone()
    finally:
        connection.close()
    controller = _m()._account_work_controller(gateway_only=row is None)
    account_id = row['id'] if row else gateway_id
    try:
        if request.method == 'PUT':
            if body is None:
                raise HTTPException(422, '请提交整体启停目标')
            with nullcontext() if _m().UPDATE_GATE.continuing() else _m().UPDATE_GATE.admission('account-work-control'):
                return controller.change(account_id, body.enabled, expected_gateway=gateway_id)
        return controller.snapshot(account_id)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except OSError:
        raise HTTPException(503, '网关整体工作状态待核对') from None


def gateway_account_recover_refresh(gateway_id: int) -> dict:
    """按唯一绑定协调网关与编排器执行受控「解锁并重试刷新」。

    :param gateway_id: 网关账号正整数 ID。
    :return: 不含凭据秘密的结构化恢复结果摘要。
    """
    if gateway_id <= 0:
        raise HTTPException(400, '网关账号编号无效')
    if not _m().credential_ownership:
        raise HTTPException(409, '当前部署未启用 v3 凭据归属协同')
    try:
        # 复用已受理的管理请求准入，避免平台切换维护瞬间重复登记被拒。
        with nullcontext() if _m().UPDATE_GATE.continuing() else _m().UPDATE_GATE.admission('oauth-refresh-recover'):
            connection = _m().get_db()
            try:
                rows = connection.execute(
                    'SELECT * FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL',
                    (gateway_id,),
                ).fetchall()
            finally:
                connection.close()
            if len(rows) != 1:
                raise HTTPException(409, '当前网关账号未绑定唯一运行环境，请先恢复原环境绑定或重新授权')
            account = dict(rows[0])
            owner_lock = _m()._oauth_owner_lock(str(account['name']))
            # 非阻塞获取账号归属锁，避免同一账号两次并发恢复排队后依次重放同一份一次性 RT。
            if not owner_lock.acquire(blocking=False):
                raise HTTPException(409, '当前账号正在执行凭据交接或解锁恢复，请等待完成后核对状态')
            try:
                connection = _m().get_db()
                try:
                    current_row = connection.execute(
                        'SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL',
                        (account['id'],),
                    ).fetchone()
                finally:
                    connection.close()
                if not current_row or current_row['cc2api_account_id'] != gateway_id:
                    raise HTTPException(409, '账号绑定已变化，请刷新页面后核对')
                return _m().credential_ownership.recover_gateway_refresh(dict(current_row))
            finally:
                owner_lock.release()
    except HTTPException:
        raise
    except (ValueError, RuntimeBusy) as error:
        raise HTTPException(409, _m()._redact_cc2api_error(error)) from None
    except (ConnectionError, OSError):
        raise HTTPException(503, '解锁并重试刷新结果待核对，请稍后重试') from None


def list_accounts():
    """读取账号、OAuth 状态和已保存节点归属。

    :return: 账号资料、节点归属及缓存观察摘要。
    """
    ownerships = _m().credential_ownership.summaries() if _m().credential_ownership else {}
    nodes = _m().cluster_service.store.assignment_summaries() if _m().cluster_service else {}
    conn = _m().get_db()
    try:
        environment_field = 'e.environment_id' if _m().account_runtime else 'NULL'
        environment_join = 'LEFT JOIN account_environments e ON e.account_id=a.id ' if _m().account_runtime else ''
        rows = conn.execute(
            f"SELECT a.*, s.value AS display_name,{environment_field} AS owned_environment_id FROM accounts a "
            + environment_join + "LEFT JOIN app_settings s "
            "ON s.key='account_display_name:' || a.id WHERE a.deleted_at IS NULL ORDER BY a.id"
        ).fetchall()
        accounts = []
        for row in rows:
            if _m()._login_save_pending(conn, row["name"]):
                continue
            account = dict(row)
            account["effective_claude_code_version"], account["claude_code_version_source"] = _m()._resolve_account_cli_version(account)
            account.update(nodes.get(account['id'], {'node': None, 'node_observation': None}))
            account['credential_ownership'] = ownerships.get(account['id'])
            account['warmup_engine'] = 'projects' if isinstance(_m().warmup_pi_service, ProjectsService) else 'worker'
            account['project_pi'] = None
            if isinstance(_m().warmup_pi_service, ProjectsService):
                agents = _m().warmup_pi_service.state(account['id'], summary_only=True)['agents']
                if agents:
                    account['project_pi'] = {key: agents[0].get(key) for key in
                        ('status', 'message', 'controller_active', 'schedule', 'work')}
            account["cli_concurrency_limit"] = min(2, _m().PER_ACCOUNT_CONCURRENCY)
            account["upstream_proxy_scheme"] = _m()._normalize_upstream_proxy_scheme(
                account.get("upstream_proxy_scheme")
            )
            timezone = _m()._normalize_account_timezone(account.get("timezone"))
            account["timezone"] = timezone
            account["effective_timezone"] = _m()._effective_account_timezone(
                account,
                timezone,
            )
            account["timezone_mode"] = "manual" if timezone else "auto"
            account["run_window"] = _m()._account_run_window(account, public=True, zone=account["effective_timezone"])
            account.update(_m()._account_oauth_status(account))
            account["passive_quota"] = _m()._public_quota(account)
            policies = _m().quota_guard.policy_snapshots(account) if _m().quota_guard else {}
            quota_policy = policies.get("normal", {})
            account["quota_policy"] = {key: quota_policy.get(key) for key in (
                "enabled", "limits", "hit", "unknown", "blocked", "resume_at", "message", "refresh_retry_at")}
            warmup_state = policies.get("warmup", {})
            account["warmup_quota"] = {key: warmup_state.get(key) for key in (
                "enabled", "limits", "hit", "unknown", "blocked", "sample_used", "resume_at", "message")}
            accounts.append(account)
        return accounts
    finally:
        conn.close()


def list_cc2api_accounts():
    """
    返回可关联账号，包含由本地接管且保留原停用状态的目标。

    :return: 不含任何凭据的账号摘要列表
    """
    try:
        accounts = _m().cc2api_client.list_accounts()
    except ConnectionError as exc:
        raise HTTPException(502, _m()._redact_cc2api_error(exc))
    except ValueError as exc:
        raise HTTPException(400, _m()._redact_cc2api_error(exc))
    local_targets = {value['remote_id'] for value in _m().credential_ownership.summaries().values()
        if value['owner'] == 'local' and value['phase'] == 'ready'} if _m().credential_ownership else set()
    if _m().credential_ownership:
        local_targets.update(_m().credential_ownership.authorized_targets(accounts))
    return [
        _m()._cc2api_account_summary(account)
        for account in accounts
        if _m()._cc2api_account_is_active_oauth(account)
            or (account['id'] in local_targets and account.get('auth_type') == 'oauth')
    ]


def _v3_cli_identity(account: dict) -> dict:
    """在既有账号 owner 锁内保护 profile 与固定环境的身份导出。

    :param account: 当前 bench 账号
    :return: 已核验的无凭据 CLI 身份载荷
    """
    with _m()._profile_lock(account["name"]):
        owner=_m()._remote_credential_owner(account)
        if owner is not None:
            return owner.identity_import(account)
        return _m().account_runtime.identity_import(account, _m()._resolve_account_cli_version(account)[0])


def _v3_matched_cli_identity(account: dict) -> dict:
    """已有Gateway目标只核对Node设备，保留本机原首次环境准备。"""
    owner=_m()._remote_credential_owner(account)
    return _m()._v3_cli_identity_readonly(account) if owner is not None else _m()._v3_cli_identity(account)


def _prepare_initial_remote_owner(account: dict) -> None:
    """显式关联的目标核对后准备首次Node布局，纯材料读取保持只读。

    :param account: 原owner锁内的正式账号。
    :return: None；已有实际代次沿原Node HOME读取。
    """
    owner=_m()._remote_credential_owner(account)
    if owner is not None:
        with _m()._profile_lock(account['name']):
            row=_m().account_runtime._row(account['name'],account['id'])
            if row['generation']==0:
                _m().cluster_service.prepare_remote_cli(account,_m().account_runtime,_m().cc2api_client,_m()._quota_identity(account))


def _v3_cli_identity_readonly(account: dict, version: str | None = None) -> dict:
    """核对已完成本地新授权的原设备，不唤醒或改写环境。

    :param account: 原账号。
    :param version: 原登录冻结的精确版本；未提供时沿用账号当前版本。
    :return: 已核验设备身份及固定环境 ID。
    """
    with _m()._profile_lock(account['name']):
        owner=_m()._remote_credential_owner(account)
        if owner is not None:
            return owner.read_identity(account,version)
        row = _m().account_runtime._row(account['name'], account['id'])
        identity = _m().account_runtime.read_cli_identity(row, version or _m()._resolve_account_cli_version(account)[0])
        return {**identity, 'environment_id': row['environment_id']}


def sync_account_to_cc2api(aid: int):
    """
    把单个 bench 账号安全创建或关联到 cc2api。

    :param aid: bench accounts.id
    :return: 绑定结果和脱敏 cc2api 账号摘要
    """
    return _m()._associate_account_to_cc2api(aid, "sync")


class Cc2apiBindingIn(BaseModel):
    """显式关联已有账号的请求体，仅接受目标账号 ID。"""

    model_config = ConfigDict(extra="forbid")
    cc2api_account_id: StrictInt


def create_account_in_cc2api(aid: int) -> dict:
    """仅创建并关联新 cc2api 账号，不自动改为关联已有账号。

    :param aid: bench 账号 ID。
    :return: 新建账号的脱敏结果。
    """
    return _m()._associate_account_to_cc2api(aid, "create")


def bind_account_to_cc2api(aid: int, body: Cc2apiBindingIn) -> dict:
    """仅关联显式选择的已有账号，不创建账号或修改养号设置。

    :param aid: bench 账号 ID。
    :param body: 目标 cc2api 账号 ID。
    :return: 已关联账号的脱敏结果。
    """
    if body.cc2api_account_id <= 0:
        raise HTTPException(400, "请选择有效的 cc2api 账号")
    return _m()._associate_account_to_cc2api(aid, "bind", body.cc2api_account_id)


def update_account_process(aid: int) -> dict:
    """只更新原关联账号的进程指标，不解析或刷新凭据。

    :param aid: bench 账号 ID。
    :return: 指标更新结果，不包含秘密。
    """
    if not _m().account_runtime:
        raise HTTPException(409, "进程实测仅支持 v3 固定账号环境")
    connection = _m().get_db()
    try:
        account = _m()._get_available_account(connection, aid)
        if not account:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(account)
    finally:
        connection.close()
    with _m()._oauth_owner_lock(account["name"]):
        connection = _m().get_db()
        try:
            account = dict(_m()._get_available_account(connection, aid) or {})
        finally:
            connection.close()
        if not account:
            raise HTTPException(404, "账号不存在或已停用")
        if account.get("cc2api_account_id") is None:
            raise HTTPException(409, "账号尚未关联 cc2api，无法更新进程指标")
        _m()._require_oauth_owner_transition_idle(account)
        try:
            with _m()._profile_lock(account["name"]):
                remote = _m()._remote_account_logins(account)
                if remote is not None:
                    _m().cluster_service.prepare_remote_cli(account, _m().account_runtime, _m().cc2api_client, _m()._quota_identity(account))
                    configuration = _m().cc2api_client._request('GET', f"/admin/runtime/accounts/{int(account['cc2api_account_id'])}/config")
                    payload = remote.identity_reader.process(account, configuration)
                else:
                    payload = _m().account_runtime.process_identity_import(account, _m()._resolve_account_cli_version(account)[0])
            result = _m().cc2api_client._request("POST",
                f"/admin/accounts/{int(account['cc2api_account_id'])}/cli-process/import", payload)
        except ConnectionError as exc:
            raise HTTPException(502, _m()._redact_cc2api_error(exc))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, _m()._redact_cc2api_error(exc))
    return {"ok": True, "cc2api_account_id": account["cc2api_account_id"],
        "canonical_process": result["canonical_process"]}


def _cc2api_creation_payload(account: dict, profile: dict, observed: Optional[dict]) -> dict:
    """构造任务侧首次创建载荷，沿部署策略选择 Claude 运行时和额度闸线。

    :param account: 本地账号。
    :param profile: 已读取的身份与凭据。
    :param observed: v3 已核验 CLI 身份，旧模式为 None。
    :return: 只交给受信任管理端的创建载荷。
    """
    return {**({'cli_identity': observed} if observed is not None else {}),
        'name': account['name'], 'email': profile['email'], 'auth_type': 'oauth',
        'access_token': profile['access_token'], 'refresh_token': profile['refresh_token'],
        'expires_at': profile['expires_at'], 'proxy_url': _m()._account_proxy_url(account),
        'account_uuid': profile.get('account_uuid'), 'organization_uuid': profile.get('organization_uuid'),
        'subscription_type': profile.get('subscription_type'), 'rate_limit_tier': profile.get('rate_limit_tier'),
        'allow_fast_mode': False,
        'request_backend': 'native293',
        'five_hour_usage_limit_percent': _m()._DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,
        'seven_day_usage_limit_percent': _m()._DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,
        'upstream_session_pool_enabled': True,
        'upstream_session_pool_size': 4, 'upstream_session_refresh_policy': 'owner_only',
        'concurrency': 4, 'rpm_limit': 50}


def _associate_account_to_cc2api(aid: int, action: str, target_id: Optional[int] = None) -> dict:
    """复用创建/关联的所有权保护，由入口显式限定动作。

    :param aid: bench 账号 ID。
    :param action: create、bind 或旧接口 sync。
    :param target_id: 显式关联的目标 ID。
    :return: 绑定结果与脱敏账号摘要。
    """
    conn = _m().get_db()
    try:
        row = _m()._get_available_account(conn, aid)
        if not row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(row)
    finally:
        conn.close()
    with _m()._oauth_owner_lock(str(account["name"])):
        with _m()._cc2api_binding_lock:
            conn = _m().get_db()
            try:
                current_row = _m()._get_available_account(conn, aid)
                if not current_row:
                    raise HTTPException(404, "账号不存在或已停用")
                account = dict(current_row)
            finally:
                conn.close()
            if _m().credential_ownership:
                try:
                    result = _m().credential_ownership.associate(account, action, target_id)
                    result['cc2api_account'] = _m()._cc2api_account_summary(result['cc2api_account'])
                    return result
                except ConnectionError:
                    raise HTTPException(503, '凭据交接结果尚未确认，请重试原操作或在环境页对账') from None
                except (ValueError, RuntimeError) as error:
                    raise HTTPException(409, _m()._redact_cc2api_error(error)) from None
            existing_binding = account.get("cc2api_account_id")
            if existing_binding is not None and action != "sync":
                raise HTTPException(409, "账号已经关联 cc2api，无需再次创建或关联")
            if existing_binding is None:
                _m()._require_oauth_owner_transition_idle(account)
            try:
                profile = _m()._read_bench_profile_identity(account["name"])
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            try:
                cc2api_accounts = _m().cc2api_client.list_accounts()
                if existing_binding is not None:
                    matched = next(
                        (
                            item
                            for item in cc2api_accounts
                            if int(item.get("id") or 0) == int(existing_binding)
                        ),
                        None,
                    )
                    if not matched:
                        raise ValueError("当前绑定的 cc2api 账号不存在")
                    created = False
                else:
                    if action == "bind":
                        matched = next((item for item in cc2api_accounts if int(item.get("id") or 0) == target_id), None)
                        if matched is None:
                            raise ValueError("所选 cc2api 账号不存在，未创建或关联任何账号")
                    else:
                        matched = _m()._find_cc2api_account_for_profile(profile, cc2api_accounts)
                        if action == "create" and matched is not None:
                            raise ValueError("已有匹配的 cc2api 账号，请使用“关联已有账号”")
                    created = matched is None
                    if matched is None:
                        observed = _m()._v3_cli_identity(account) if _m().account_runtime else None
                        matched = _m().cc2api_client.create_account(_m()._cc2api_creation_payload(account, profile, observed))
                if not _m()._cc2api_account_is_active_oauth(matched):
                    raise ValueError("匹配到的 cc2api 账号不是 active OAuth 账号")
                _m()._validate_cc2api_identity(profile, matched)
                if _m().account_runtime and existing_binding is None and not created:
                    observed = _m()._v3_cli_identity(account)
                    if matched.get("device_id") != observed["device_id"]:
                        raise ValueError("已有 cc2api 设备身份与 CLI 观测不一致，保留已有身份并阻止绑定")
                cc2api_account_id = int(matched.get("id") or 0)
                if cc2api_account_id <= 0:
                    raise ValueError("cc2api 账号 ID 无效")
                _m()._require_cc2api_binding_available(aid, cc2api_account_id)
                metadata = {key: profile[key] for key in ("subscription_type", "rate_limit_tier") if profile.get(key) is not None}
                if not created and metadata:
                    matched = _m().cc2api_client.update_subscription_metadata(cc2api_account_id, metadata)
                _m()._resolve_and_sync_cc2api_credentials(
                    account["name"],
                    cc2api_account_id,
                    2400,
                )
            except ConnectionError as exc:
                raise HTTPException(502, _m()._redact_cc2api_error(exc))
            except ValueError as exc:
                raise HTTPException(409, _m()._redact_cc2api_error(exc))

            with _m()._runtime_owner_transition(account, cc2api_account_id, existing_binding is None):
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            current = _m()._get_available_account(conn, aid)
                            if not current:
                                raise HTTPException(404, "账号不存在或已停用")
                            current_binding = current["cc2api_account_id"]
                            if current_binding is not None and int(current_binding) != cc2api_account_id:
                                raise HTTPException(409, "bench 账号已绑定其他 cc2api 账号")
                            if current_binding is None:
                                if action == "sync":
                                    conn.execute(
                                        "UPDATE accounts SET cc2api_account_id=?, warmup_enabled=0, "
                                        "warmup_next_run_at=NULL, warmup_last_status='off', warmup_last_error=NULL "
                                        "WHERE id=?", (cc2api_account_id, aid))
                                else:
                                    conn.execute("UPDATE accounts SET cc2api_account_id=? WHERE id=?", (cc2api_account_id, aid))
                    except sqlite3.IntegrityError:
                        raise HTTPException(409, "该 cc2api 账号已绑定其他 bench 账号")
                    finally:
                        conn.close()
    if _m().account_runtime:
        current_account = dict(account, cc2api_account_id=cc2api_account_id)
        row = _m().account_runtime._row(account["name"], aid)
        _m().account_runtime.sync_credentials(row, current_account)
    return {
        "ok": True,
        "created": created,
        "cc2api_account": _m()._cc2api_account_summary(matched),
    }


def update_account_warmup(aid: int, body: WarmupConfigIn):
    """
    工程模式只保存账号额度；旧环境保留绑定和小时计划兼容。

    :param aid: bench accounts.id
    :param body: 可选 cc2api 账号 ID、开关、小时区间和阈值
    :return: 保存后的调度状态
    """
    low = int(body.interval_min_hours)
    high = int(body.interval_max_hours)
    if low < 1 or high < 1 or low > 720 or high > 720:
        raise HTTPException(400, "养号间隔必须为 1-720 小时")
    if high < low:
        raise HTTPException(400, "最大养号间隔不能小于最小间隔")
    threshold_fields = ("warmup_quota_5h_limit_percent", "warmup_quota_7d_limit_percent")
    for field in threshold_fields:
        value = getattr(body, field)
        if value is not None and not 1 <= value <= 100:
            raise HTTPException(400, "任务与养号额度阈值必须为 1-100 的已用百分比整数")
    conn = _m().get_db()
    try:
        row = _m()._get_available_account(conn, aid)
        if not row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(row)
    finally:
        conn.close()
    if isinstance(_m().warmup_pi_service, ProjectsService):
        if any(field in body.model_fields_set for field in ('enabled', 'interval_min_hours', 'interval_max_hours')):
            raise HTTPException(409, '工程养号使用独立的养号迭代计划，请在养号迭代页面设置定时；此接口只保存额度阈值')
        if body.cc2api_account_id is not None and body.cc2api_account_id != account.get('cc2api_account_id'):
            raise HTTPException(409, '请使用账号关联入口修改绑定，额度保存不会改写凭据')
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    current = _m()._get_available_account(conn, aid)
                    if not current:
                        raise HTTPException(404, '账号不存在或已停用')
                    for field in threshold_fields:
                        if field in body.model_fields_set:
                            conn.execute(f'UPDATE accounts SET {field}=? WHERE id=?', (getattr(body, field), aid))
            finally:
                conn.close()
        if _m().quota_guard:
            _m().quota_guard._publish(_m()._projects_account(aid))
        if any(field in body.model_fields_set for field in threshold_fields):
            for service in (_m().projects_service, _m().warmup_pi_service):
                if isinstance(service, ProjectsService):
                    service.recheck_waiting(aid)
        return {'ok': True, 'engine': 'projects'}
    with _m()._oauth_owner_lock(str(account["name"])):
        with _m()._cc2api_binding_lock:
            conn = _m().get_db()
            try:
                current_row = _m()._get_available_account(conn, aid)
                if not current_row:
                    raise HTTPException(404, "账号不存在或已停用")
                account = dict(current_row)
            finally:
                conn.close()
            current_binding = account.get("cc2api_account_id")
            target_binding = int(body.cc2api_account_id) if body.cc2api_account_id is not None else current_binding
            binding_changes = body.cc2api_account_id is not None and current_binding != target_binding
            if _m().credential_ownership and binding_changes:
                if current_binding is not None:
                    raise HTTPException(409, '切换凭据所有者请先显式解绑，再关联已有账号')
                try:
                    _m().credential_ownership.associate(account, 'bind', target_binding)
                    account = _m().credential_ownership._account(aid)
                    current_binding = account.get('cc2api_account_id')
                    binding_changes = False
                except ConnectionError:
                    raise HTTPException(503, '凭据交接结果尚未确认，请重试或对账') from None
                except (ValueError, RuntimeError) as error:
                    raise HTTPException(409, _m()._redact_cc2api_error(error)) from None
            if binding_changes:
                _m()._require_oauth_owner_transition_idle(account)

            enabled = bool(body.enabled)
            if enabled and target_binding is None and not _m().account_runtime:
                raise HTTPException(409, "启用定时养号前请先同步并绑定 cc2api OAuth 账号")
            if enabled and target_binding is None:
                try:
                    _m()._read_bench_profile_identity(account["name"])
                except ValueError:
                    raise HTTPException(409, "本地 OAuth 凭据不完整，请先完成该账号 CLI 登录") from None
            if binding_changes or (enabled and target_binding is not None):
                try:
                    profile = _m()._read_bench_profile_identity(account["name"])
                    cc2api_accounts = _m().cc2api_client.list_accounts()
                    selected = next(
                        (
                            item
                            for item in cc2api_accounts
                            if int(item.get("id") or 0) == int(target_binding)
                        ),
                        None,
                    )
                    if not selected or not _m()._cc2api_account_is_active_oauth(selected):
                        raise ValueError("选择的 cc2api 账号不可用")
                    _m()._validate_cc2api_identity(profile, selected)
                    if _m().account_runtime and binding_changes:
                        observed = _m()._v3_cli_identity(account)
                        if selected.get("device_id") != observed["device_id"]:
                            raise ValueError("已有 cc2api 设备身份与 CLI 观测不一致，保留已有身份并阻止绑定")
                    _m()._require_cc2api_binding_available(aid, int(target_binding))
                    # 仅调整计划时不在 Pi 思考或原生执行期间重写该账号凭据。
                    if binding_changes or not (_m().pi_owners and _m().pi_owners.owner(aid)):
                        _m()._resolve_and_sync_cc2api_credentials(
                            account["name"],
                            int(target_binding),
                            2400,
                        )
                except ConnectionError as exc:
                    raise HTTPException(502, _m()._redact_cc2api_error(exc))
                except ValueError as exc:
                    raise HTTPException(409, _m()._redact_cc2api_error(exc))

            next_run_at = _m().time.time() + random.uniform(low * 3600, high * 3600) if enabled else None
            with _m()._runtime_owner_transition(account, target_binding, binding_changes):
                with _m()._db_lock:
                    conn = _m().get_db()
                    try:
                        with conn:
                            current = _m()._get_available_account(conn, aid)
                            if not current:
                                raise HTTPException(404, "账号不存在或已停用")
                            active = conn.execute(
                                "SELECT id, status FROM runs WHERE account_id=? AND run_kind='warmup' "
                                "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1",
                                (aid,),
                            ).fetchone()
                            # 此分支仅保留非 v3 的旧 worker 兼容，工程养号在上方已明确分流。
                            saved_next = (None if active else next_run_at) if enabled else None
                            saved_status = active['status'] if active and enabled else 'scheduled' if enabled else 'off'
                            conn.execute(
                                "UPDATE accounts SET warmup_enabled=?, "
                                "warmup_interval_min_hours=?, warmup_interval_max_hours=?, "
                                "warmup_next_run_at=?, warmup_last_status=?, warmup_last_error=?, "
                                "warmup_auth_failures=0 WHERE id=?",
                                (
                                    int(enabled),
                                    low,
                                    high,
                                    saved_next,
                                    saved_status,
                                    None,
                                    aid,
                                ),
                            )
                            if binding_changes:
                                conn.execute("UPDATE accounts SET cc2api_account_id=? WHERE id=?", (target_binding, aid))
                            # 旧客户端省略新字段时保留策略，null 才明确关闭某个窗口。
                            for field in threshold_fields:
                                if field in body.model_fields_set:
                                    conn.execute(f"UPDATE accounts SET {field}=? WHERE id=?", (getattr(body, field), aid))
                            if not enabled and active and active["status"] == "quota_wait":
                                conn.execute("UPDATE runs SET status='stopped',stop_requested_at=?,ended_at=? WHERE id=? AND status='quota_wait'",
                                             (_m().time.time(), _m().time.time(), active["id"]))
                    except sqlite3.IntegrityError:
                        raise HTTPException(409, "该 cc2api 账号已绑定其他 bench 账号")
                    finally:
                        conn.close()
            if _m().quota_guard:
                connection = _m().get_db()
                try:
                    current = connection.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
                finally:
                    connection.close()
                _m().quota_guard._publish(dict(current))
    return {"ok": True, "enabled": enabled, "next_run_at": saved_next}


def run_account_warmup_now(aid: int):
    """
    显式启动独立养号工程，不隐式开启任何定时计划。

    :param aid: bench accounts.id
    :return: 是否启动、真实工作 ID 和当前工程状态。
    """
    if not _m().warmup_scheduler:
        raise HTTPException(500, "养号调度器尚未就绪")
    connection = _m().get_db()
    try:
        account = _m()._get_available_account(connection, aid)
    finally:
        connection.close()
    if account:
        policy = _m()._account_run_window(dict(account))
        if not policy["allowed"]:
            raise HTTPException(409, _m()._window_message(policy))
    try:
        result = _m().warmup_scheduler.trigger_account(aid)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if result.get("started") or result.get('engine') == 'projects':
        return result
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT warmup_last_status, warmup_last_error, warmup_last_run_id "
            "FROM accounts WHERE id=? AND deleted_at IS NULL",
            (aid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        return {**result, **dict(row)}
    finally:
        conn.close()


def resume_account_warmup(aid: int, body: WarmupProjectsResumeIn | None = None):
    """
    恢复原未完成工程，保留工作与会话，不自行解除硬门禁。

    :param aid: bench accounts.id
    :param body: 可选计划开关，省略时不改变原计划。
    :return: 原工作和当前计划；旧环境返回兼容计划状态。
    """
    if isinstance(_m().warmup_pi_service, ProjectsService):
        if not _m()._projects_account(aid):
            raise HTTPException(404, '账号不存在或已停用')
        try:
            with _m().warmup_pi_service.lock:
                agents = _m().warmup_pi_service.state(aid)['agents']
                agent = agents[0] if agents else None
                work = agent.get('work') if agent else None
                if not agent or not agent['controller_active'] and (not work or work['status'] in ('passed', 'stopped')):
                    raise ValueError('没有可恢复的未完成工程，请在养号迭代中启动新目标')
                enabled = body.enable_schedule if body else None
                if enabled is not None and enabled != agent['schedule']['enabled']:
                    _m().warmup_pi_service.configure_schedule(aid, enabled, agent['schedule']['interval_minutes'],
                        agent['schedule']['interval_max_minutes'])
                view = _m().warmup_pi_service.start(aid)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        current = view['agents'][0]
        return {'ok': True, 'engine': 'projects', 'work_id': (current.get('work') or {}).get('id'),
            'next_run_at': current['schedule']['next_run_at'], 'state': view}
    if _m().V3_ENABLED:
        raise HTTPException(503, '工程养号服务尚未就绪，不会回退到题库执行')
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL",
                    (aid,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "已绑定账号不存在或已停用")
                account = dict(row)
                active = conn.execute(
                    "SELECT id, status FROM runs WHERE account_id=? AND run_kind='warmup' "
                    "AND status IN ('queued','running','stopping','quota_wait') LIMIT 1",
                    (aid,),
                ).fetchone()
                next_run_at = None if active else _m().warmup_scheduler._next_run_at(account) if _m().warmup_scheduler else None
                conn.execute(
                    "UPDATE accounts SET warmup_enabled=1, warmup_next_run_at=?, "
                    "warmup_last_status=?, warmup_last_error=NULL, warmup_auth_failures=0 WHERE id=?",
                    (next_run_at, active["status"] if active else "scheduled", aid),
                )
        finally:
            conn.close()
    return {"ok": True, "next_run_at": next_run_at}


def delete_account_cc2api_binding(aid: int):
    """
    解除 bench 与 cc2api 绑定并停止未来养号调度。

    :param aid: bench accounts.id
    :return: 解绑成功标记
    """
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
            (aid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        account = dict(row)
    finally:
        conn.close()
    with _m()._oauth_owner_lock(str(account["name"])):
        conn = _m().get_db()
        try:
            current = conn.execute(
                "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                (aid,),
            ).fetchone()
            if not current:
                raise HTTPException(404, "账号不存在")
            account = dict(current)
        finally:
            conn.close()
        _m()._require_oauth_owner_transition_idle(account)
        if _m().credential_ownership:
            try:
                return _m().credential_ownership.detach(account)
            except ConnectionError:
                raise HTTPException(503, '解绑交接结果尚未确认，请重试解绑或在环境页对账') from None
            except (ValueError, RuntimeError) as error:
                raise HTTPException(409, _m()._redact_cc2api_error(error)) from None
        with _m()._runtime_owner_transition(account, None):
            with _m()._db_lock:
                conn = _m().get_db()
                try:
                    with conn:
                        cur = conn.execute(
                            "UPDATE accounts SET cc2api_account_id=NULL, warmup_enabled=0, "
                            "warmup_next_run_at=NULL, warmup_last_status='off', warmup_last_error=NULL, "
                            "warmup_auth_failures=0 WHERE id=? AND deleted_at IS NULL",
                            (aid,),
                        )
                        if cur.rowcount == 0:
                            raise HTTPException(404, "账号不存在")
                finally:
                    conn.close()
    return {"ok": True}


def delete_account(aid: int, environment_id: str | None = None):
    """
    删除账号；已有历史引用时软删除并退出可用集合。

    :param aid: bench accounts.id
    :param environment_id: 列表中看到的环境标识，用于区分同名重建后的账号。
    :return: 删除方式和历史引用计数
    """
    return _m()._delete_account(aid, expected_environment=environment_id)


def _delete_account(aid: int, expected=None, expected_environment=None):
    """在原所有者锁内删除，巡检只能接续持久化的原环境。"""
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
            (aid,),
        ).fetchone()
        if _m().account_runtime and expected_environment is not None:
            if not re.fullmatch('[a-f0-9]{32}', expected_environment):
                raise HTTPException(400, '原环境标识无效')
            archived = conn.execute("SELECT 1 FROM account_environments WHERE state='retired' AND environment_id=? "
                "AND json_extract(fingerprint_json,'$.account_deletion.account_id')=?", (expected_environment,aid)).fetchone()
            if archived:
                return {"ok": True, "deleted": True}
        if not row:
            if _m().account_runtime and expected_environment is None and conn.execute(
                    "SELECT 1 FROM account_environments WHERE state='retired' "
                    "AND json_extract(fingerprint_json,'$.account_deletion.account_id')=?",(aid,)).fetchone():
                return {"ok": True, "deleted": True}
            raise HTTPException(404, "账号不存在")
        account = dict(row)
    finally:
        conn.close()
    with _m()._oauth_owner_lock(str(account["name"])):
        conn = _m().get_db()
        try:
            current = conn.execute(
                "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                (aid,),
            ).fetchone()
            if not current:
                raise HTTPException(404, "账号不存在")
            account = dict(current)
        finally:
            conn.close()
        _m()._require_oauth_owner_transition_idle(account)
        scope = None
        if _m().account_runtime:
            original_id = expected['environment_id'] if expected is not None else expected_environment
            if original_id is not None:
                # 旧后台任务或迟到的页面请求只能使用原运行环境。
                connection = _m().get_db()
                try:
                    current = connection.execute("SELECT * FROM account_environments WHERE account_id=? AND environment_id=?",
                        (aid, original_id)).fetchone()
                    if current is None:
                        raise HTTPException(409, '原删除操作的环境已经变化')
                    row = dict(current)
                finally:
                    connection.close()
            else:
                row = _m().account_runtime._row(account['name'], aid)
            assignment = _m().cluster_service.store.assignment(aid) if _m().cluster_service else {'node_key':'local', 'revision':1}
            with _m().account_runtime.environment_lock(row['environment_id']), _m()._db_lock:
                connection = _m().get_db()
                try:
                    with connection:
                        scope = remember_deletion(connection, account, row, assignment, expected)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from None
                finally:
                    connection.close()
        if _m().credential_ownership:
            try:
                _m().credential_ownership.retire(account)
                account = _m().credential_ownership._account(aid)
            except ConnectionError:
                raise HTTPException(503, '删除前的凭据暂停结果尚未确认，请重试原操作或对账') from None
            except ValueError as error:
                raise HTTPException(409, _m()._redact_cc2api_error(error)) from None
        with _m()._runtime_owner_transition(account, None, handoff_credentials=False):
            with _m()._db_lock:
                conn = _m().get_db()
                try:
                    with conn:
                        current = conn.execute(
                            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                            (aid,),
                        ).fetchone()
                        if not current:
                            raise HTTPException(404, "账号不存在")
                        if scope is not None:
                            if _m().cluster_service:
                                assignment = conn.execute("SELECT n.node_key,b.revision,b.phase FROM account_node_assignments b "
                                    "JOIN cluster_nodes n ON n.id=b.node_id WHERE b.account_id=?", (aid,)).fetchone()
                                if not assignment or tuple(assignment) != (scope['node_key'],scope['revision'],'ready'):
                                    raise ValueError('原删除作业的节点归属已变化')
                            archive_environment(conn, scope)
                        counts = _m()._account_reference_counts(conn, aid)
                        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='node_login_drafts'").fetchone():
                            drafts = conn.execute("SELECT count(*) FROM node_login_drafts WHERE saved_account_id=?", (aid,)).fetchone()[0]
                            if drafts:
                                counts['saved_login_drafts'] = drafts
                        if sum(counts.values()) > 0:
                            # 任务、批次和 run 都按 account_id 保存历史引用；软删除能保留
                            # 历史语义，同时让后台刷新器和新运行入口都不再选中该账号。
                            conn.execute(
                                "UPDATE accounts SET enabled=0, deleted_at=?, cc2api_account_id=NULL, "
                                "warmup_enabled=0, warmup_next_run_at=NULL, warmup_last_status='off' "
                                "WHERE id=?",
                                (_m().time.time(), aid),
                            )
                            return {
                                "ok": True,
                                "deleted": True,
                                "soft_deleted": True,
                                "references": counts,
                            }
                        conn.execute("DELETE FROM warmup_quota_admissions WHERE account_id=?", (aid,))
                        conn.execute("DELETE FROM accounts WHERE id=?", (aid,))
                finally:
                    conn.close()
    return {"ok": True, "deleted": True, "soft_deleted": False}


def query_account_quota(aid: int):
    """
    按账号代理或 cc2api 绑定链路查询 Claude Code 额度。

    :param aid: bench accounts.id
    :return: 前端可展示的标准化额度结果
    """
    if not _m().runner:
        raise HTTPException(500, "runner not ready")
    conn = _m().get_db()
    try:
        row = _m()._get_available_account(conn, aid)
        if not row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(row)
    finally:
        conn.close()
    with _m()._oauth_owner_lock(str(account["name"])):
        conn = _m().get_db()
        try:
            current_row = _m()._get_available_account(conn, aid)
            if not current_row:
                raise HTTPException(404, "账号不存在或已停用")
            current = dict(current_row)
        finally:
            conn.close()
        current_binding = current.get("cc2api_account_id")
        if _m().account_runtime:
            try:
                result = _m().runner.query_quota(current)
                if _m().quota_guard:
                    account_error = _m()._quota_account_error(result)
                    if account_error:
                        _m().quota_guard.record_auth_failure(current, account_error)
                    else:
                        _m().quota_guard.record_manual_usage(current, result)
                return result
            except (ValueError, ConnectionError) as exc:
                raise HTTPException(409, _m()._redact_cc2api_error(exc))
        if current_binding is not None:
            try:
                _m()._sync_bound_account_credentials_locked(current, _m().OAUTH_REFRESH_BUFFER_SEC)
                raw = _m().cc2api_client.refresh_usage(int(current_binding))
                _m()._sync_bound_account_credentials_locked(current, _m().OAUTH_REFRESH_BUFFER_SEC)
                result = _m()._format_quota_result(raw)
                if _m().quota_guard:
                    _m().quota_guard.record_manual_usage(current, result)
                return result
            except ConnectionError as exc:
                raise HTTPException(502, _m()._redact_cc2api_error(exc))
            except ValueError as exc:
                raise HTTPException(400, _m()._redact_cc2api_error(exc))
        try:
            result = _m().runner.query_quota(current)
            if _m().quota_guard:
                _m().quota_guard.record_manual_usage(current, result)
            return result
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:
            raise HTTPException(500, f"额度查询失败：{exc}")


def register_routes(app: FastAPI) -> None:
    """将本模块全部 FastAPI 路由按原声明顺序注册到共享 ``app`` 实例。

    :param app: 共享 FastAPI 应用实例。
    :return: None。
    """
    app.get("/api/accounts/{aid}/cli-settings")(get_account_cli_settings)
    app.put("/api/accounts/{aid}/cli-settings")(update_account_cli_settings)
    app.get("/api/accounts/{aid}/run-window")(get_account_run_window)
    app.put("/api/accounts/{aid}/run-window")(update_account_run_window)
    app.post("/api/accounts")(create_account)
    app.get("/api/accounts/{aid}/proxy-selection")(get_task_proxy_selection)
    app.put("/api/accounts/{aid}/proxy-selection")(put_task_proxy_selection)
    app.get('/api/accounts/{aid}/node')(account_node_assignment)
    app.get('/api/agy-accounts/nodes')(agy_node_assignments)
    app.get('/api/agy-accounts/{account_id}/node')(agy_node_assignment)
    app.put('/api/accounts/{aid}/node')(set_initial_account_node)
    app.get('/api/accounts/{aid}/work-control')(account_work_status)
    app.put('/api/accounts/{aid}/work-control')(change_account_work)
    app.put('/api/gateway-accounts/{gateway_id}/work-control')(gateway_account_work)
    app.get('/api/gateway-accounts/{gateway_id}/work-control')(gateway_account_work)
    app.post('/api/gateway-accounts/{gateway_id}/oauth-credentials/recover-refresh')(gateway_account_recover_refresh)
    app.get("/api/accounts")(list_accounts)
    app.get("/api/cc2api/accounts")(list_cc2api_accounts)
    app.post("/api/accounts/{aid}/cc2api/sync")(sync_account_to_cc2api)
    app.post("/api/accounts/{aid}/cc2api/create")(create_account_in_cc2api)
    app.post("/api/accounts/{aid}/cc2api/bind")(bind_account_to_cc2api)
    app.post("/api/accounts/{aid}/cc2api/process")(update_account_process)
    app.put("/api/accounts/{aid}/warmup")(update_account_warmup)
    app.post("/api/accounts/{aid}/warmup/run")(run_account_warmup_now)
    app.post("/api/accounts/{aid}/warmup/resume")(resume_account_warmup)
    app.delete("/api/accounts/{aid}/cc2api-binding")(delete_account_cc2api_binding)
    app.delete("/api/accounts/{aid}")(delete_account)
    app.post("/api/accounts/{aid}/quota")(query_account_quota)
