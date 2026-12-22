"""登录草稿与 OAuth 登录（HTTP / WebSocket）路由模块。"""
from __future__ import annotations

from cluster_store import ClusterStore
from datetime import timezone
from docker.errors import NotFound
from fastapi import HTTPException
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi.responses import Response
from login_drafts import LoginDraftStore
from login_terminal import authorization_url
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import StrictInt
from pydantic import StrictStr
from pydantic import ValidationError
from starlette.websockets import WebSocketState
from typing import Optional
import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
from main_sessions import LoginSession
from fastapi import FastAPI
from main_runtime_bridge import main_module as _m


# ---------- accounts: 内嵌 OAuth 登录（WebUI 用） ----------
class LoginStartIn(BaseModel):
    """添加账号第一步：起 login 会话，配置代理走 OAuth。"""

    name: str
    timezone: Optional[str] = None
    upstream_proxy_scheme: Optional[str] = None
    upstream_socks5_host: Optional[str] = None
    upstream_socks5_port: Optional[int] = None
    upstream_socks5_user: Optional[str] = None
    upstream_socks5_pass: Optional[str] = None
    force_reauth: bool = False
    node_id: Optional[StrictInt] = None


class LoginDraftActionIn(BaseModel):
    """草稿操作必须携带页面看到的代次，防止旧页面操作新登录。

    :param generation: 页面最后读取的草稿代次
    """

    model_config = ConfigDict(extra="forbid")
    generation: str


class LoginCodeIn(BaseModel):
    """授权码投递输入；手动校验避免默认 422 回显秘密。

    :param request_id: 本次投递的幂等标识
    :param code: 完整授权码
    """

    model_config = ConfigDict(extra="forbid")
    request_id: StrictStr
    code: StrictStr


def _login_drafts() -> LoginDraftStore:
    if not _m().account_runtime or not _m().login_manager:
        raise HTTPException(409, "登录草稿管理仅在 v3 固定环境中可用")
    return LoginDraftStore(_m().account_runtime, _m().get_db, _m()._db_lock)


def _draft_session(row: dict) -> Optional[LoginSession]:
    with _m().login_manager._lock:
        return next((session for session in _m().login_manager.sessions.values() if session.name == row["name"]), None)


def _login_response(session: LoginSession) -> dict:
    value={"session_id": session.sid, "ws_path": f"/api/accounts/login/ws/{session.sid}",
        "has_sidecar": session.sidecar_id is not None, "name": session.name,
        "reconnectable": bool(_m().account_runtime) and session.phase == "authorizing",
        "cc2api_account_id": session.binding_id, "environment_id": session.environment_id,
        "draft_generation": session.draft_generation}
    if session.remote_operation and session.draft_generation is not None:
        row=_m().cluster_draft_logins.ledger.get(session.remote_operation)
        node=_m().cluster_draft_logins.service.store.get(row['node_id'])
        value.update(node_id=node['id'],node_name=node['name'])
    return value


def _unverified_login_draft(row: dict) -> dict:
    return {"draft_id": row["environment_id"], "environment_id": row["environment_id"],
        "name": row["name"], "generation": "unverified", "state": "reconcile",
        "session_id": None, "reconnectable": False, "credentials_ready": False,
        "credentials_present": False, "container_status": "unknown",
        "message": "草稿记录损坏或归属不一致，请检查环境；自动操作已禁用",
        "can_resume": False, "can_restart": False, "can_delete": False,
        "can_reconcile": False, "proxy_known": False, "proxy_summary": None}


def _remote_login_draft_summary(current: dict, operation: dict, acquired: bool) -> dict:
    """按冻结节点投影草稿，所有产物与容器状态均读取原Node。"""
    work=operation['record']['work']
    node=_m().cluster_draft_logins.service.store.history_identity(operation['node_id'])
    value={**_m()._unverified_login_draft(current),'generation':work['draft_generation'],
        'node_id':node['id'],'node_name':node['name'],'state':operation['phase']}
    if node['deleted_at'] is not None:
        value.update(state='ended', container_status='missing', message='原节点已移除，远程草稿资料已清理')
        return value
    if not acquired:
        value['message']='登录操作进行中，请稍候刷新'
        return value
    if operation['phase']=='deleting':
        value.update(can_delete=True,message='节点草稿完整清理尚未收口，请重试删除')
        return value
    try:
        preparation=_m().cluster_draft_logins.preparation(operation)
    except Exception:
        value.update(state='reconcile',can_delete=operation['saved_account_id'] is None and
            (operation['record'].get('node_receipt') or {}).get('commit') is None,
            message='原草稿私有准备记录需要核对，可检查原资料或完整删除')
        return value
    try:
        settings=preparation.settings
        host=settings.upstream_socks5_host
        address='['+host+']' if ':' in host else host
        value.update(proxy_known=True,proxy_summary=(settings.upstream_proxy_scheme+'://'+address+':'+
            str(settings.upstream_socks5_port) if host else None))
        status=_m().cluster_draft_logins.status(operation['operation_id'])
        pending=(operation['record'].get('node_receipt') or {}).get('commit') is not None
        # 半保存或已激活的账号仍沿原提交收口，NULL摘要不用于正式账号。
        if pending or operation['saved_account_id'] is not None:
            value.update(state='submitting',session_id=work['sid'],can_resume=True,
                credentials_ready=True,can_reconcile=operation['phase']=='reconcile',
                message='账号保存尚未完成，请继续登录并重试原提交')
            return value
        summary=_m().cluster_draft_logins.summary(operation['operation_id'])
        phase=('reconcile' if operation['phase']=='reconcile' else
            'cancelled' if operation['phase']=='closed' else status['phase'])
        active=operation['phase'] in ('preparing','active') and status['phase'] in ('preparing','authorizing','ready_to_submit')
        value.update(state=phase,session_id=work['sid'] if active else None,
            reconnectable=active and status.get('reconnectable') is True,
            credentials_ready=active and status.get('credentials_ready') is True,
            credentials_present=summary['credentials_present'],container_status=summary['container_status'],
            can_resume=(active or operation['phase']=='closed' and summary['credentials_present']),
            can_restart=operation['phase'] in ('active','closed'),
            can_delete=operation['phase'] in ('active','closed'),
            can_reconcile=operation['phase']=='reconcile',message='原节点草稿已保留' if not active else '节点登录进行中')
    except Exception:
        value.update(state='reconcile',can_reconcile=True,can_delete=operation['record']['scope'] is None,
            message='原节点草稿状态待核对，请恢复检查或检查节点')
    return value


def _sync_remote_draft_marker(operation: dict) -> None:
    """以当前账本和明确前代Scope修复原标记写入中断，禁止接管其它代次。"""
    work=operation['record']['work']
    drafts=_m()._login_drafts()
    with _m()._profile_lock(work['name']):
        row=drafts.row(work['environment_id'])
        if row is None:
            raise ValueError('原节点草稿环境需要核对')
        marker=drafts.record(row)
        if marker.get('node_id')!=operation['node_id']:
            raise ValueError('原草稿节点标记已经变化')
        if marker['generation']!=work['draft_generation']:
            previous=operation['record']['previous']
            if (previous is None or previous['draft_generation']!=marker['generation']
                    or previous['source']!='login:'+str(marker.get('sid')) or marker['phase'] in ('submitting','deleting')):
                raise ValueError('原草稿代次标记需要核对')
            phase='submitting' if (operation['record'].get('node_receipt') or {}).get('commit') else 'authorizing'
            drafts.save(row,sid=work['sid'],generation=work['draft_generation'],version=work['version'],
                home=work['home'],phase=phase,created_at=operation['updated_at'])
        elif marker.get('sid')!=work['sid'] or marker.get('home')!=work['home'] or marker.get('version')!=work['version']:
            raise ValueError('原节点草稿冻结标记需要核对')
    previous=operation['record']['previous']
    if previous is not None:
        with _m().login_manager._lock:
            old=_m().login_manager.sessions.get(previous['source'].removeprefix('login:'))
            if old is not None and old.remote_operation==previous['operation_id'] and old.environment_id==work['environment_id']:
                _m().login_manager.sessions.pop(old.sid)
                if _m().login_manager._name_locks.get(old.name)==old.sid:
                    _m().login_manager._name_locks.pop(old.name)


def _mark_remote_draft_node_prepare(operation: dict) -> None:
    """在实际节点准备前持久意图，跨代次保持已进入准备的事实。

    :param operation: owner锁内冻结的当前节点草稿账本。
    :return: None；标记失败时停止本次节点RPC。
    """
    _m()._sync_remote_draft_marker(operation)
    work=operation['record']['work']
    drafts=_m()._login_drafts()
    with _m()._profile_lock(work['name']):
        row=drafts.row(work['environment_id'])
        marker=drafts.record(row)
        if (marker.get('node_id')!=operation['node_id'] or marker['generation']!=work['draft_generation']
                or marker.get('sid')!=work['sid'] or marker.get('node_key') not in (None,operation['record']['node_key'])):
            raise ValueError('原节点草稿准备意图归属已经变化')
        drafts.save(row,node_prepare_intent=True,node_key=operation['record']['node_key'])


def _remote_login_draft_action(row: dict, generation: str, action: str) -> Optional[dict]:
    """在原名称锁内分流节点草稿操作，节点记录始终先于本机运行时。"""
    with _m()._oauth_owner_lock(row['name']):
        try:
            deletion=_m().cluster_draft_logins.deletion(row['environment_id']) if _m().cluster_draft_logins else None
            if action=='delete' and deletion is not None:
                if deletion.scope.name!=row['name'] or deletion.scope.draft_generation!=generation:
                    raise ValueError('原草稿删除归属已经变化')
                operation=_m().cluster_draft_logins.ledger.find(row['environment_id'])
            else:
                drafts=_m()._login_drafts()
                if drafts.unregistered(row):
                    if action!='delete':
                        raise ValueError('草稿准备登记尚未完成，请删除后重新配置')
                    with _m()._profile_lock(row['name']):
                        marker=drafts.record(row)
                        drafts.delete_unregistered(row,generation)
                    with _m().login_manager._lock:
                        _m().login_manager.sessions.pop(marker['sid'],None)
                        if _m().login_manager._name_locks.get(row['name'])==marker['sid']:
                            _m().login_manager._name_locks.pop(row['name'])
                    return {'ok':True}
                operation=_m()._remote_draft_record(row)
            if operation is None and deletion is None:
                return None
            work=operation['record']['work'] if operation else {'id':deletion.scope.operation_id,
                'sid':deletion.scope.source.removeprefix('login:'),'draft_generation':deletion.scope.draft_generation}
            if work['draft_generation']!=generation:
                raise ValueError('草稿已换代，请刷新账号列表')
            if operation is not None:
                _m()._sync_remote_draft_marker(operation)
            if action=='delete':
                if operation is not None and (operation['saved_account_id'] is not None
                        or (operation['record'].get('node_receipt') or {}).get('commit') is not None):
                    raise ValueError('草稿已进入保存，请继续原提交')
                drafts=_m()._login_drafts()
                with _m()._profile_lock(row['name']):
                    drafts.save(row,phase='deleting')
                _m().cluster_draft_logins.delete(row['environment_id'],generation,owner_locked=True)
                with _m()._profile_lock(row['name']):
                    drafts._path(row['environment_id']).unlink(missing_ok=True)
                with _m().login_manager._lock:
                    _m().login_manager.sessions.pop(work['sid'],None)
                    if _m().login_manager._name_locks.get(row['name'])==work['sid']:
                        _m().login_manager._name_locks.pop(row['name'])
                return {'ok':True}
            if action=='reconcile':
                completed=_m().cluster_draft_logins.reconcile(work['id'],owner_locked=True)
                if completed['saved_account_id'] is not None:
                    session=_m().login_manager._remote_draft_session(completed)
                    _m()._login_commit_locked(session.sid,LoginStartIn(name=row['name']))
                return {'ok':True}
            if action=='resume':
                status=_m().cluster_draft_logins.status(work['id'])
                if status['phase'] in ('preparing','authorizing','ready_to_submit','submitting','committed'):
                    session=_m().login_manager._remote_draft_session(operation)
                    session.phase=status['phase']
                    return _m()._login_response(session)
            # 恢复和重登只从原私有配置派生，页面不能改变代理、版本或执行节点。
            try:
                updated=_m().cluster_draft_logins.retry(work['id'],'recover' if action=='resume' else 'authorize',
                    int(_m().time.time())+int(os.environ.get('V3_LOGIN_TTL_SECONDS','1800')),owner_locked=True)
            finally:
                latest=_m().cluster_draft_logins.ledger.find(row['environment_id'])
                if latest and latest['operation_id']!=work['id']:
                    _m()._sync_remote_draft_marker(latest)
                    with _m().login_manager._lock:
                        _m().login_manager.sessions.pop(work['sid'],None)
                        if _m().login_manager._name_locks.get(row['name'])==work['sid']:
                            _m().login_manager._name_locks.pop(row['name'])
            return _m()._login_response(_m().login_manager._remote_draft_session(updated))
        except ValueError:
            raise HTTPException(409,'草稿代次、阶段或归属需要核对，请刷新列表并继续原操作') from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503,'原节点草稿操作尚未完成，资料已保留，请重试或检查节点') from None


def list_login_drafts() -> list[dict]:
    """仅为账号页展示未提交环境，不提供正式账号 ID 或凭据。

    :return: 草稿状态和受控操作许可
    """
    if not _m().account_runtime:
        return []
    drafts = _m()._login_drafts()
    result = []
    for row in drafts.rows():
        owner_lock = _m()._oauth_owner_lock(row["name"])
        acquired = owner_lock.acquire(blocking=False)
        try:
            try:
                current = drafts.row(row["environment_id"])
                if not current:
                    continue
                initial_record = drafts.record(current)
            except (ValueError, KeyError, TypeError, OSError):
                # 单条私有记录损坏不能遮住其它账号；未知归属只展示，不开放清理。
                result.append(_m()._unverified_login_draft(row))
                continue
            try:
                operation=_m()._remote_draft_record(current)
            except Exception:
                value=_m()._unverified_login_draft(current)
                try:
                    deleted=_m().cluster_draft_logins.deletion(current['environment_id']) if _m().cluster_draft_logins else None
                    if (deleted and deleted.scope.name==current['name'] and initial_record['phase']=='deleting'
                            and deleted.scope.draft_generation==initial_record['generation']):
                        value.update(generation=deleted.scope.draft_generation,state='deleting',can_delete=acquired,
                            node_id=initial_record.get('node_id'),message='节点清理已完成，请重试删除以收口中央记录')
                    elif drafts.unregistered(current):
                        value.update(generation=initial_record['generation'],state=initial_record['phase'],can_delete=acquired,
                            node_id=initial_record['node_id'],node_name=initial_record.get('node_name'),
                            message='准备登记尚未完成，可以删除草稿后重新配置')
                except Exception:
                    pass
                result.append(value)
                continue
            if operation is not None:
                if operation['phase']=='closed' and operation['saved_account_id'] is not None and initial_record['phase']!='submitting':
                    continue
                result.append(_m()._remote_login_draft_summary(current,operation,acquired))
                continue
            pending = initial_record["phase"] == "submitting"
            if current["account_id"] is not None and not pending:
                continue
            message, allowed = "", True
            try:
                record = drafts.guard(current, allow_submitting=pending)
            except ValueError as error:
                record = initial_record
                message, allowed = str(error), False
            session = _m()._draft_session(current)
            if session and allowed and record["phase"] != "deleting" and acquired:
                try:
                    _m()._login_status_snapshot(session)
                except HTTPException as error:
                    if error.status_code == 410:
                        message = "原登录已过期，请重新登录"
                        session.phase = "ended"
                    else:
                        message, allowed = "暂时无法确认登录状态，请稍后重试", False
            phase = record["phase"]
            if pending:
                phase, message = "submitting", "账号保存尚未完成，请继续登录并重试提交"
            elif not allowed:
                phase = "reconcile"
            elif phase != "deleting":
                phase = session.phase if session else ("preparing" if _m().login_manager.has_active_name(current["name"]) else
                    (phase if phase in ("cancelled", "ended") else "interrupted"))
            profile, _ = drafts.profile(current, record)
            container_status = "missing"
            if current["container_id"]:
                try:
                    container = _m().account_runtime._container(current)
                    container.reload()
                    container_status = container.status
                except NotFound:
                    pass
                except Exception:
                    message, allowed, phase = "无法确认专属容器归属，请检查环境", False, "reconcile"
                    container_status = "unknown"
            if not acquired:
                # 初始化/提交可持续较久；列表只读快照，不等待操作锁或改写会话状态。
                message, allowed = "登录操作进行中，请稍候刷新", False
            can_reconcile = False
            if acquired and not pending and phase == "reconcile":
                try:
                    drafts.recovery_record(current, record["generation"])
                    can_reconcile = True
                except Exception:
                    # 网络状态未知只禁用该草稿恢复，不能遮住其它账号列表。
                    pass
            result.append({"draft_id": current["environment_id"], "environment_id": current["environment_id"],
                "name": current["name"], "generation": record["generation"], "state": phase,
                "session_id": session.sid if session else None,
                "reconnectable": bool(session and session.phase == "authorizing"),
                "credentials_ready": bool(session and session.phase == "ready_to_submit"),
                "credentials_present": (profile / ".credentials.json").is_file(),
                "container_status": container_status, "message": message,
                "can_resume": allowed and phase not in ("preparing", "deleting") and bool(session or (profile / ".credentials.json").is_file()),
                "can_restart": allowed and phase not in ("preparing", "deleting", "submitting"),
                "can_delete": allowed and phase not in ("preparing", "submitting"),
                "can_reconcile": can_reconcile, **drafts.proxy_summary(current)})
        finally:
            if acquired:
                owner_lock.release()
    return result


def _require_login_draft(environment_id: str, generation: str) -> tuple[LoginDraftStore, dict, dict]:
    drafts = _m()._login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "登录草稿已不存在")
    record = drafts.guard(row, generation)
    if record["phase"] == "deleting":
        raise ValueError("草稿正在清理，请先完成删除")
    return drafts, row, record


def reconcile_login_draft(environment_id: str, body: LoginDraftActionIn) -> dict:
    """受控恢复未绑定草稿，保留 HOME 和未提交授权产物。

    :param environment_id: 原草稿环境 ID
    :param body: 页面读取的草稿代次
    :return: 对账完成；冲突或未知结果保持保护
    """
    drafts = _m()._login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "草稿已不存在")
    remote=_m()._remote_login_draft_action(row,body.generation,'reconcile')
    if remote is not None:
        return remote
    try:
        with _m()._oauth_owner_lock(row["name"]), _m()._profile_lock(row["name"]), _m().account_runtime.environment_lock(environment_id):
            row = drafts.row(environment_id)
            if not row:
                raise ValueError("草稿已不存在")
            drafts.recovery_record(row, body.generation)
            _m().account_runtime.maintenance(environment_id, "reconcile")
        # 收口方法自行取得非重入 owner 锁，代次在内部再次核对。
        _m().login_manager.cleanup_reconciled(environment_id)
        return {"ok": True}
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "草稿有活动工作、保存意图或归属冲突，请刷新或查看环境") from None
    except Exception:
        raise HTTPException(503, "恢复检查尚未完成，草稿与产物已保留，请重试") from None


def resume_login_draft(environment_id: str, body: LoginDraftActionIn) -> dict:
    """继续活跃原会话，或验证重启后保留的凭据后提供提交入口。

    :param environment_id: 固定草稿环境
    :param body: 页面草稿代次
    :return: 可恢复的会话信息；不返回代理密码
    """
    drafts = _m()._login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "登录草稿已不存在")
    remote=_m()._remote_login_draft_action(row,body.generation,'resume')
    if remote is not None:
        return remote
    with _m()._oauth_owner_lock(row["name"]), _m()._profile_lock(row["name"]):
        try:
            row = drafts.row(environment_id)
            if not row:
                raise HTTPException(404, "登录草稿已不存在")
            record = drafts.guard(row, body.generation, allow_submitting=True)
            if record["phase"] == "deleting":
                raise ValueError("草稿正在清理，请先完成删除")
            pending = record["phase"] == "submitting"
            session = _m()._draft_session(row)
            if session:
                if record.get("sid") != session.sid:
                    # 兼容升级前只有内存会话的环境，继续时补齐当前登录的持久归属。
                    record = drafts.save(row, sid=session.sid, generation=uuid.uuid4().hex, phase=session.phase,
                        version=session.version, home=session.home, created_at=session.created_at)
                session.environment_id, session.draft_generation = environment_id, record["generation"]
                _m()._login_status_snapshot(session)
                return _m()._login_response(session)
            profile, home = drafts.profile(row, record)
            if not (profile / ".credentials.json").is_file():
                raise ValueError("原登录已中断且没有凭据，请选择重新登录")
            account = drafts.account(row)
            version, source = _m()._resolve_account_cli_version(account, record.get("version"))
            if not _m()._CLAUDE_CODE_VERSION_RE.fullmatch(version):
                raise ValueError("草稿 CLI 版本无效")
            if not record.get("version"):
                # 先持久化旧草稿的兼容回填，即使恢复失败也不能随下次默认值漂移。
                record = drafts.save(row, version=version, version_source="legacy-" + source)
            sid = uuid.uuid4().hex[:12]
            _, container = _m().account_runtime.recover_login(sid, account, version, home)
            session = _m().LoginSession(sid, row["name"], container.id, container.id, {}, profile, home != "/home/node", version)
            session.home, session.version = home, version
            session.environment_id, session.draft_generation = environment_id, uuid.uuid4().hex
            session.phase = "submitting" if pending else "ready_to_submit"
            with _m().login_manager._lock:
                _m().login_manager.sessions[sid] = session
                _m().login_manager._name_locks[session.name] = sid
            drafts.save(row, sid=sid, generation=session.draft_generation, phase=session.phase,
                version=version, home=home, created_at=session.created_at)
            if not _m().login_manager.auth_status(sid).get("loggedIn"):
                if not pending:
                    _m().login_manager.cleanup(sid)
                raise ValueError("保留产物未通过 CLI 认证检查，请重新登录")
            return _m()._login_response(session)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "暂时无法继续登录，草稿和产物已保留，请重试或检查环境") from None


def restart_login_draft(environment_id: str, body: LoginDraftActionIn) -> dict:
    """在原固定环境重新授权，明确创建新 SID 和草稿代次。

    :param environment_id: 原草稿环境
    :param body: 页面草稿代次
    :return: 新登录终端信息
    """
    drafts = _m()._login_drafts()
    row = drafts.row(environment_id)
    if not row:
        raise HTTPException(404, "登录草稿已不存在")
    remote=_m()._remote_login_draft_action(row,body.generation,'restart')
    if remote is not None:
        return remote
    with _m()._oauth_owner_lock(row["name"]), _m()._profile_lock(row["name"]):
        try:
            drafts, row, record = _m()._require_login_draft(environment_id, body.generation)
            account = drafts.account(row)
            session = _m()._draft_session(row)
            if session:
                _m().login_manager.cleanup(session.sid)
            proxy = {"scheme": account["upstream_proxy_scheme"], "host": account["upstream_socks5_host"],
                "port": account["upstream_socks5_port"], "user": account["upstream_socks5_user"], "pass": account["upstream_socks5_pass"]}
            session = _m().login_manager.start(row["name"], proxy, True, account["timezone"], record.get("version"))
            return _m()._login_response(session)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "重新登录尚未完成，草稿仍保留，请重试或检查环境") from None


def delete_login_draft(environment_id: str, generation: str) -> dict:
    """完整删除未提交草稿，失败保留可重试状态。

    :param environment_id: 专属固定环境 ID
    :param generation: 页面看到的草稿代次
    :return: 仅完整清理或已经不存在时返回 ok
    """
    drafts = _m()._login_drafts()
    try:
        row = drafts.row(environment_id)
        if row:
            remote=_m()._remote_login_draft_action(row,generation,'delete')
            if remote is not None:
                return remote
            with _m()._oauth_owner_lock(row["name"]), _m()._profile_lock(row["name"]):
                drafts.delete(row, generation, _m().login_manager)
        return {"ok": True}
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "清理未完成，草稿已保留，请刷新列表后重试删除") from None


def login_start(body: LoginStartIn):
    """启动一个 OAuth 引导会话；前端拿到 session_id 后开 WS 拿 PTY"""
    if not _m().login_manager:
        raise HTTPException(500, "登录管理器尚未就绪")
    with _m()._oauth_owner_lock(body.name):
        conn = _m().get_db()
        try:
            bound = conn.execute(
                "SELECT * FROM accounts WHERE name=? AND deleted_at IS NULL",
                (body.name,),
            ).fetchone()
        finally:
            conn.close()
        remote=bool(bound and _m()._remote_account_logins(dict(bound)) is not None)
        if bound and body.node_id is not None:
            raise HTTPException(409,'已有账号请使用原节点登录或节点迁移入口')
        if remote and not body.force_reauth:
            raise HTTPException(409,'已有节点账号需要使用明确重授权入口')
        if bound and (bound["cc2api_account_id"] is not None or remote):
            if not _m().account_runtime or not body.force_reauth:
                raise HTTPException(409, "已绑定账号须使用 v3 的显式重授权入口")
            # 关联重授权不接受顺便改代理/时区，继续沿用权威关联配置。
            body = LoginStartIn(name=body.name, force_reauth=True, timezone=bound["timezone"],
                **{key: bound[key] for key in ("upstream_proxy_scheme", "upstream_socks5_host", "upstream_socks5_port", "upstream_socks5_user", "upstream_socks5_pass")})
        if bound and not remote:
            _m()._require_oauth_owner_transition_idle(dict(bound))
        try:
            proxy_scheme = _m()._normalize_upstream_proxy_scheme(body.upstream_proxy_scheme)
            timezone = _m()._normalize_account_timezone(body.timezone)
            session = _m().login_manager.start(
                body.name,
                {
                    "scheme": proxy_scheme,
                    "host": body.upstream_socks5_host,
                    "port": body.upstream_socks5_port,
                    "user": body.upstream_socks5_user,
                    "pass": body.upstream_socks5_pass,
                },
                body.force_reauth,
                timezone,
                **({'node_id':body.node_id} if body.node_id is not None else {}),
            )
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            if body.node_id is not None:
                raise HTTPException(503,'节点登录准备尚未确认，草稿已保留，请刷新列表并恢复检查') from None
            raise HTTPException(500, f"启动登录会话失败：{e}")
    return _m()._login_response(session)


def _send_login_code(sid: str, body: LoginCodeIn) -> dict:
    session = _m().login_manager.get(sid) if _m().login_manager else None
    if not _m().account_runtime or not session:
        raise HTTPException(404, "原登录会话不可用，发送结果不能确认")
    with _m()._oauth_owner_lock(session.name):
        if _m().login_manager.get(sid) is not session:
            raise HTTPException(404, "原登录会话已结束，发送结果不能确认")
        if session.remote_operation:
            try:
                return _m()._remote_session_logins(session).code(session.remote_operation,body.request_id,body.code)
            except Exception:
                try:
                    return _m()._remote_session_logins(session).code_receipt(session.remote_operation,body.request_id)
                except Exception:
                    return {'request_id':body.request_id,'status':'uncertain','message':'发送结果未知，请查询原回执并检查CLI'}
        if body.request_id in session.code_receipts:
            return dict(session.code_receipts[body.request_id])
        if session.phase != "authorizing" or _m().time.time() >= session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800")):
            raise HTTPException(409, "原登录已结束或过期，授权码未发送")
        if len(session.code_receipts) >= 32:
            raise HTTPException(409, "本会话发送次数已达上限，请检查登录状态")
        if session.environment_id:
            drafts = _m()._login_drafts()
            row = drafts.row(session.environment_id)
            if not row:
                raise HTTPException(409, "草稿已不存在，授权码未发送")
            try:
                drafts.guard(row, session.draft_generation)
            except ValueError:
                raise HTTPException(409, "草稿正在保存、清理或已换代，授权码未发送") from None
        receipt = {"request_id": body.request_id, "status": "sending", "message": "正在发送授权码"}
        session.code_receipts[body.request_id] = receipt
        try:
            _m().account_runtime.send_login_code(session, body.request_id, body.code.strip())
            receipt.update(status="delivered", message="已送到 CLI，等待认证检查；这不代表登录成功")
        except ValueError:
            receipt.update(status="rejected", message="原登录终端或环境不可用，授权码未发送，请刷新状态")
        except Exception:
            receipt.update(status="uncertain", message="发送结果未知，请查询本次回执并检查 CLI，勿重复发送")
        return dict(receipt)


async def login_code(sid: str, request: Request, response: Response) -> dict:
    """有界接收授权码，返回不包含秘密的投递回执。

    :param sid: 原登录会话
    :param request: 含请求标识与授权码的正文
    :param response: 禁止缓存回执
    :return: 本次投递状态；验证失败只返回固定说明
    """
    response.headers["Cache-Control"] = "no-store"
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > 65536:
            raise HTTPException(413, "授权码请求过长，未发送")
        payload.extend(chunk)
    try:
        body = LoginCodeIn.model_validate(json.loads(payload))
        if (not re.fullmatch(r"[a-f0-9]{32}", body.request_id) or not 1 <= len(body.code.strip()) <= 8192
            or any(ord(character) < 32 or ord(character) == 127 for character in body.code)):
            raise ValueError
    except (ValueError, TypeError, ValidationError):
        raise HTTPException(422, "请输入完整授权码；不允许空码、控制字符或超长内容") from None
    finally:
        payload.clear()
    return await _m().asyncio.to_thread(_m()._send_login_code, sid, body)


def login_code_receipt(sid: str, request_id: str, response: Response) -> dict:
    """查询已有回执，绝不重新注入授权码。

    :param sid: 原登录会话
    :param request_id: 原投递请求标识
    :param response: 禁止缓存回执
    :return: 已有投递状态；无回执时不能推断未发送
    """
    response.headers["Cache-Control"] = "no-store"
    session = _m().login_manager.get(sid) if _m().login_manager else None
    if not session or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise HTTPException(404, "原回执不可查，发送结果未知，请检查 CLI 状态")
    with _m()._oauth_owner_lock(session.name):
        if session.remote_operation:
            try:
                return _m()._remote_session_logins(session).code_receipt(session.remote_operation,request_id)
            except Exception:
                raise HTTPException(503,'原回执暂不可查，发送结果未知，请检查CLI状态') from None
        receipt = session.code_receipts.get(request_id) if _m().login_manager.get(sid) is session else None
        if receipt is None:
            raise HTTPException(404, "原回执不可查，发送结果未知，请检查 CLI 状态")
        return dict(receipt)


def login_status(sid: str, response: Response) -> dict:
    """提供不含凭据的登录状态与实际授权链接。

    :param sid: 当前登录会话
    :param response: 设置禁止缓存的响应
    :return: 登录阶段、可重连性与已验证链接
    """
    response.headers["Cache-Control"] = "no-store"
    session = _m().login_manager.get(sid) if _m().login_manager else None
    if not session:
        completed = _m().login_manager.completed.get(sid) if _m().login_manager else None
        if completed and completed["expires_at"] > _m().time.time():
            return {"phase": "committed", "reconnectable": False, "authorization_url": None}
        raise HTTPException(404, "登录会话已结束或过期，请重新授权")
    with _m()._oauth_owner_lock(session.name):
        if _m().login_manager.get(sid) is not session:
            raise HTTPException(404, "登录会话已结束，请刷新账号列表")
        return _m()._login_status_snapshot(session)


def _login_status_snapshot(session: LoginSession) -> dict:
    if session.remote_operation:
        try:
            value=_m()._remote_session_logins(session).status(session.remote_operation)
        except Exception:
            raise HTTPException(503,'暂时无法读取原节点登录状态，请稍后重试') from None
        if session.draft_generation is not None and value['phase']=='committed':
            drafts=_m()._login_drafts()
            if drafts._path(session.environment_id).exists():
                row=drafts.row(session.environment_id)
                marker=drafts.record(row)
                if marker.get('sid')!=session.sid or marker['generation']!=session.draft_generation or marker['phase']!='submitting':
                    raise HTTPException(409,'原草稿保存标记需要核对，请保留原资料')
                # Node和中央首次事务已完成；尾段标记清理仍由同一提交重试，页面继续保留保存入口。
                value={**value,'phase':'submitting','credentials_ready':True,'reconnectable':False}
        session.phase=value['phase']
        session.authorization_url=value.get('authorization_url')
        value['restartable']=value['phase']=='ended'
        value['message']={'preparing':'节点正在准备原登录','authorizing':'终端正在等待授权',
            'ready_to_submit':'CLI认证检查通过，可以提交保存','submitting':'新授权保存待确认，请重试原提交',
            'committed':'登录已完成','ended':'原登录已结束，请重新登录'}.get(value['phase'],'原登录需要核对')
        return value
    expires_at = session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800"))
    if session.phase in ("authorizing", "ended", "ready_to_submit") and _m().time.time() >= expires_at:
        raise HTTPException(410, "登录会话已过期，请从账号列表继续或重新授权")
    ready = not _m().account_runtime and (session.profile_dir / ".credentials.json").is_file()
    if _m().account_runtime and session.phase in ("authorizing", "ended", "ready_to_submit"):
        try:
            if (session.profile_dir / ".credentials.json").is_file():
                ready = bool(_m().login_manager.auth_status(session.sid).get("loggedIn"))
            if ready:
                session.phase = "ready_to_submit"
            elif session.phase == "ready_to_submit":
                session.phase = "ended"
            elif session.phase == "authorizing":
                session.authorization_url = authorization_url(_m().account_runtime.capture_login_pane(session)) or session.authorization_url
                if not _m().account_runtime.login_terminal_alive(session):
                    session.phase = "ended"
        except ValueError:
            session.phase = "ended"
        except Exception:
            raise HTTPException(503, "暂时无法读取登录终端，请稍后重试") from None
    if session.phase != "authorizing":
        session.authorization_url = None
    if session.environment_id:
        drafts = _m()._login_drafts()
        row = drafts.row(session.environment_id)
        if row:
            record = drafts.guard(row, session.draft_generation, allow_submitting=session.phase == "submitting")
            if record["phase"] == "deleting":
                raise HTTPException(409, "草稿正在清理")
            drafts.save(row, phase=session.phase)
    message = {"authorizing": "终端正在等待授权", "ended": "登录终端已结束，请重新登录",
        "ready_to_submit": "CLI 认证检查通过，可以提交保存", "submitting": "凭据同步待确认，可重试提交或在环境页对账",
        "committed": "登录已完成"}.get(session.phase, "登录会话已结束")
    return {"phase": session.phase, "credentials_ready": ready, "expires_at": expires_at,
        "reconnectable": bool(_m().account_runtime) and session.phase == "authorizing",
        "authorization_url": session.authorization_url, "message": message,
        "restartable": session.phase == "ended"}


async def _remote_login_ws(websocket: WebSocket, session: LoginSession) -> None:
    """经独立SSH连接原登录PTY，输入未知沿原回执核对。

    :param websocket: 已通过原管理鉴权的浏览器连接。
    :param session: 具体持久Node登录会话。
    :return: None；浏览器断线只关闭attach。
    """
    raw=None
    tasks=[]
    loop=_m().asyncio.get_running_loop()
    opening_lock=threading.Lock()
    opening_handles={}
    detached=threading.Event()

    def open_original():
        handle=_m()._remote_session_logins(session).open(session.remote_operation)
        with opening_lock:
            abandoned=detached.is_set()
            if not abandoned:
                opening_handles['handle']=handle
        if abandoned:
            handle.close()
            return None
        return handle

    async def output():
        while session.phase in ('preparing','authorizing') and _m().time.time()<session.remote_expires_at:
            try:
                data=await _m().asyncio.wait_for(loop.sock_recv(raw,4096),timeout=1)
            except _m().asyncio.TimeoutError:
                continue
            if not data:
                return
            await websocket.send_bytes(data)

    async def incoming():
        while _m().time.time()<session.remote_expires_at:
            message=await websocket.receive()
            if message['type']=='websocket.disconnect':
                return
            if session.phase not in ('preparing','authorizing'):
                return
            text=message.get('text')
            if not text:
                continue
            if len(text.encode())>32768:
                raise ValueError('登录终端输入帧超过上限')
            try:
                event=json.loads(text)
            except ValueError:
                continue
            if not isinstance(event,dict):
                continue
            if event.get('type')=='ping':
                await websocket.send_json({'type':'pong'})
            elif event.get('type')=='resize':
                await _m().asyncio.to_thread(raw.resize,int(event.get('rows') or 36),int(event.get('cols') or 120))
            elif event.get('type')=='input':
                data=event.get('data')
                if isinstance(data,str) and data:
                    encoded=data.encode()
                    if len(encoded)>16384:
                        raise ValueError('登录终端单次输入超过上限')
                    await _m().asyncio.to_thread(raw.send,encoded)

    try:
        raw=await _m().asyncio.to_thread(open_original)
        if raw is None:
            return
        session.phase='authorizing'
        tasks=[_m().asyncio.create_task(output()),_m().asyncio.create_task(incoming())]
        done,_=await _m().asyncio.wait(tasks,return_when=_m().asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    except Exception:
        if websocket.client_state==WebSocketState.CONNECTED:
            try:
                await websocket.send_json({'type':'error','msg':'原节点登录终端连接已结束，请查询状态后重连'})
            except Exception:
                pass
    finally:
        for task in tasks:
            task.cancel()
        try:
            await _m().asyncio.gather(*tasks,return_exceptions=True)
        finally:
            # ASGI取消可能发生在等待开连接或等待pump收口时，持久保存清理责任。
            with opening_lock:
                detached.set()
                handle=opening_handles.pop('handle',None)
            if handle is not None:
                handle.close()
        if websocket.client_state==WebSocketState.CONNECTED:
            try:
                await websocket.close()
            except Exception:
                pass


async def login_ws(websocket: WebSocket, sid: str):
    """PTY 桥：把 worker 里 `claude auth login` 的 PTY 双向接到浏览器 xterm"""
    if _m().V3_ENABLED and not _m()._v3_websocket_authorized(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    if not _m().login_manager:
        await websocket.close(code=4500)
        return
    session = _m().login_manager.get(sid)
    if not session:
        await websocket.send_text(json.dumps(
            {"type": "error", "msg": "session not found"}))
        await websocket.close(code=4004)
        return
    if session.remote_operation:
        await _m()._remote_login_ws(websocket,session)
        return
    if session.phase != "authorizing" or _m().time.time() >= session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800")):
        await websocket.close(code=4404)
        return

    api = _m().login_manager.client.api
    try:
        execution = await _m().asyncio.to_thread(api.exec_create,
            session.worker_id,
            (["tmux", "-S", f"/tmp/v3-login-{sid}.sock", "attach-session", "-d", "-t", sid]
             if _m().account_runtime else ["claude", "auth", "login"]),
            stdin=True,
            tty=True,
            user="1000" if _m().account_runtime else _m().WORKER_USER,
            environment=_m()._claude_exec_env(session.sidecar_id is not None, {
                "TERM": "xterm-256color",
                "COLUMNS": "120",
                "LINES": "36",
            }),
            workdir=session.home,
        )
        exec_id = execution["Id"]
        sock = await _m().asyncio.to_thread(api.exec_start,
            exec_id, detach=False, tty=True,
            stream=False, socket=True, demux=False,
        )
    except Exception:
        await websocket.send_text(json.dumps(
            {"type": "error", "msg": "暂时无法连接登录终端，请重连或检查环境状态"}))
        await websocket.close(code=4500)
        return

    raw = getattr(sock, "_sock", None) or sock
    try:
        raw.setblocking(False)
    except Exception:
        pass

    loop = _m().asyncio.get_event_loop()
    closed = _m().asyncio.Event()

    async def pump_container_to_ws():
        """worker PTY → ws (binary)"""
        try:
            while not closed.is_set() and session.phase == "authorizing":
                try:
                    data = await _m().asyncio.wait_for(
                        loop.sock_recv(raw, 4096), timeout=1.0
                    )
                except _m().asyncio.TimeoutError:
                    continue
                if not data:
                    break
                if websocket.client_state != WebSocketState.CONNECTED:
                    break
                await websocket.send_bytes(data)
        except Exception:
            pass
        finally:
            closed.set()

    async def pump_ws_to_container():
        """ws → worker PTY (text json msg or binary)"""
        try:
            while not closed.is_set():
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if session.phase != "authorizing":
                    break
                if msg.get("bytes"):
                    if not _m().account_runtime:
                        await loop.sock_sendall(raw, msg["bytes"])
                    continue
                txt = msg.get("text")
                if not txt:
                    continue
                # text 消息约定 JSON：{type:input|resize, ...}
                try:
                    ev = json.loads(txt)
                except json.JSONDecodeError:
                    if not _m().account_runtime:
                        await loop.sock_sendall(raw, txt.encode())
                    continue
                if not isinstance(ev, dict) or session.phase != "authorizing":
                    continue
                if ev.get("type") == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
                elif ev.get("type") == "resize":
                    try:
                        await _m().asyncio.to_thread(api.exec_resize,
                            exec_id,
                            height=int(ev.get("rows") or 36),
                            width=int(ev.get("cols") or 120),
                        )
                    except Exception:
                        pass
                elif ev.get("type") == "input":
                    data = ev.get("data")
                    if isinstance(data, str) and data:
                        # 独立授权码输入框负责可见回执；终端仍需透传其它 CLI 确认和选择。
                        await loop.sock_sendall(raw, data.encode())
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            closed.set()

    pumps = [_m().asyncio.create_task(pump_container_to_ws()), _m().asyncio.create_task(pump_ws_to_container())]
    try:
        # 任一方向结束即关闭 attach；gather 两条永久等待会遗留半开连接。
        await _m().asyncio.wait(pumps, return_when=_m().asyncio.FIRST_COMPLETED)
    finally:
        for pump in pumps:
            pump.cancel()
        await _m().asyncio.gather(*pumps, return_exceptions=True)
        try:
            raw.close()
        except Exception:
            pass
        if websocket.client_state == WebSocketState.CONNECTED:
            try:
                await websocket.close()
            except Exception:
                pass


def login_commit(sid: str, body: LoginStartIn):
    """与草稿删除、取消和重登互斥地校验并保存登录。

    :param sid: 本次登录会话
    :param body: 账号名及原登录配置
    :return: 已保存账号的结果，不含凭据
    """
    session = _m().login_manager.get(sid) if _m().login_manager else None
    with _m()._oauth_owner_lock(session.name if session else body.name):
        return _m()._login_commit_locked(sid, body)


def _login_commit_locked(sid: str, body: LoginStartIn):
    if not _m().login_manager:
        raise HTTPException(500)
    session = _m().login_manager.get(sid)
    if not session:
        completed = _m().login_manager.completed.get(sid)
        if completed and completed["expires_at"] > _m().time.time() and completed["result"]["name"] == body.name:
            return completed["result"]
        raise HTTPException(404, "session not found")
    if session.name != body.name:
        raise HTTPException(400, "name mismatch with session")
    if session.remote_operation:
        try:
            result=_m()._remote_session_logins(session).commit(session.remote_operation,owner_locked=True)
            if session.draft_generation is not None:
                drafts=_m()._login_drafts()
                path=drafts._path(session.environment_id)
                if path.exists():
                    row=drafts.row(session.environment_id)
                    marker=drafts.record(row)
                    if marker.get('sid')!=session.sid or marker['generation']!=session.draft_generation:
                        raise ValueError('原节点草稿保存标记归属已经变化')
                    path.unlink()
            session.phase,session.committed='committed',True
            with _m().login_manager._lock:
                _m().login_manager.completed[sid]={'result':result,'expires_at':_m().time.time()+1800}
                if _m().login_manager._name_locks.get(session.name)==sid:
                    _m().login_manager._name_locks.pop(session.name)
            return result
        except ValueError:
            raise HTTPException(409,'原节点重授权需要核对，请检查状态后重试原提交') from None
        except Exception:
            raise HTTPException(503,'原节点新授权保存尚未确认，暂存和维护已保留，请重试原提交') from None
    if _m().account_runtime and session.binding_id is not None:
        try:
            return _m().login_manager.commit_bound(session)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except ConnectionError:
            raise HTTPException(503, "凭据同步结果尚未确认，请重试提交；暂存和维护门禁已保留") from None
        except Exception:
            raise HTTPException(500, "重授权未完成，请重试提交或在环境页对账") from None
    if session.environment_id:
        try:
            drafts = _m()._login_drafts()
            row = drafts.row(session.environment_id)
            if not row:
                raise ValueError("原登录草稿已不存在")
            record = drafts.record(row)
            if record.get("sid") != sid or record["generation"] != session.draft_generation:
                raise ValueError("登录草稿已换代")
            drafts.guard(row, session.draft_generation, allow_submitting=record["phase"] == "submitting")
            body = LoginStartIn(**drafts.account(row))
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
    conn = _m().get_db()
    try:
        bound = conn.execute(
            "SELECT id FROM accounts WHERE name=? AND deleted_at IS NULL "
            "AND cc2api_account_id IS NOT NULL",
            (session.name,),
        ).fetchone()
    finally:
        conn.close()
    if bound:
        raise HTTPException(409, "账号已绑定 cc2api，请先解绑后再提交重授权")
    try:
        proxy_scheme = _m()._normalize_upstream_proxy_scheme(body.upstream_proxy_scheme)
        timezone = _m()._normalize_account_timezone(body.timezone)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # 撞 in-flight run 直接拒绝:此时若 commit 继续往下走会清 telemetry/backups,
    # 与正在跑的 run 复制 profile 的窗口发生竞态。让用户主动决定何时重登。
    # 首次登录场景下 account 还没入库,COUNT 必为 0,自然通过。
    name = session.name
    conn = _m().get_db()
    try:
        inflight = conn.execute(
            "SELECT COUNT(*) AS n FROM runs r "
            "JOIN accounts a ON r.account_id = a.id "
            "WHERE a.name = ? AND r.status IN ('queued','running','stopping','quota_wait')",
            (name,),
        ).fetchone()
    finally:
        conn.close()
    if inflight and inflight["n"] > 0:
        raise HTTPException(
            409,
            f"account '{name}' has {inflight['n']} in-flight run(s); "
            f"wait for them to finish or cancel before re-login",
        )
    if _m().continue_manager:
        conn = _m().get_db()
        try:
            account = conn.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
        finally:
            conn.close()
        if account and _m().continue_manager.has_active_account(account["id"]):
            raise HTTPException(409, "账号仍有继续对话会话，请先关闭再重新授权")

    try:
        status = _m().login_manager.auth_status(sid)
    except KeyError:
        raise HTTPException(404, "session not found")
    except Exception as e:
        raise HTTPException(500, f"auth status check failed: {e}")
    if not status.get("loggedIn"):
        # 不清容器：让用户继续 retry。返回错误细节给前端展示。
        raise HTTPException(400, f"not logged in yet: {status}")

    if session.environment_id:
        # 本地保存也可能在 DB/HOME 之间中断；先记意图，取消/删除不得丢掉维护材料。
        drafts.save(row, phase="submitting")
        session.phase = "submitting"

    try:
        _m().login_manager.persist_profile_files(sid)
        _m().login_manager.persist_top_config(sid)
    except Exception as e:
        raise HTTPException(500, f"failed to persist claude profile: {e}")

    _m()._persist_default_claude_settings(_m().BENCH_DATA / "profiles" / name)
    _m()._persist_default_claude_top_config(_m().BENCH_DATA / "profiles" / name)

    # 清理 profile 残留遥测痕迹:OAuth 启动那次 claude 写到 telemetry/ 和
    # backups/ 的内容对后续 task run 无用,反而会被一路重放 → 入库前清掉。
    # 路径只用 session.name(_ACC_NAME_RE 已校验),且必须用 BENCH_DATA
    # (orchestrator 容器内路径),不能用 HOST_BENCH_DATA(那是给 docker daemon
    # 报告挂载点的宿主路径,在 orchestrator 容器里访问不到)。
    profile_dir = _m().BENCH_DATA / "profiles" / name
    if not _m().account_runtime:
        shutil.rmtree(profile_dir / "telemetry", ignore_errors=True)
        shutil.rmtree(profile_dir / "backups", ignore_errors=True)

    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                try:
                    restored_account_id = _m()._infer_deleted_account_id(conn, name)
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
                    values: tuple[object, ...]
                    base_values = (
                        name,
                        f"profiles/{name}",
                        proxy_scheme,
                        body.upstream_socks5_host,
                        body.upstream_socks5_port,
                        body.upstream_socks5_user,
                        body.upstream_socks5_pass,
                        timezone,
                        0 if session.environment_id else 1,
                        _m()._DEFAULT_FIVE_HOUR_USAGE_LIMIT_PERCENT,
                        _m()._DEFAULT_SEVEN_DAY_USAGE_LIMIT_PERCENT,
                    )
                    values = ((restored_account_id,) + base_values) if restored_account_id is not None else base_values
                    cur = conn.execute(
                        f"INSERT INTO accounts({columns}) VALUES{values_sql}",
                        values,
                    )
                    account_id = restored_account_id if restored_account_id is not None else cur.lastrowid
                except sqlite3.IntegrityError:
                    # 同名账号已存在 → 视为"重新登录"：覆盖代理配置，并重新启用账号。
                    if _m().cluster_service:
                        try:
                            ClusterStore.require_account_restore(conn, name)
                        except ValueError as error:
                            raise HTTPException(409, str(error)) from None
                    conn.execute(
                        "UPDATE accounts SET profile_path=?, upstream_proxy_scheme=?, upstream_socks5_host=?, "
                        "upstream_socks5_port=?, upstream_socks5_user=?, "
                        "upstream_socks5_pass=?, timezone=?, enabled=?, deleted_at=NULL WHERE name=?",
                        (
                            f"profiles/{name}",
                            proxy_scheme,
                            body.upstream_socks5_host,
                            body.upstream_socks5_port,
                            body.upstream_socks5_user,
                            body.upstream_socks5_pass,
                            timezone,
                            0 if session.environment_id else 1,
                            name,
                        ),
                    )
                    r = conn.execute(
                        "SELECT id FROM accounts WHERE name=?", (name,)
                    ).fetchone()
                    account_id = r["id"]
                # 已完成显式重授权且没有活跃工作；旧身份的拒绝和游标不能污染新会话。
                conn.execute("DELETE FROM account_quota_states WHERE account_id=?", (account_id,))
                conn.execute("DELETE FROM quota_observation_cursors WHERE account_id=?", (account_id,))
        finally:
            conn.close()

    if _m().account_runtime:
        if session.environment_id:
            drafts.save(row, saved_account_id=account_id)
        _m().account_runtime.commit_login(session, account_id)
        if _m().credential_ownership and session.force_reauth:
            _m().credential_ownership.record_local_authorization(account_id, session.version)
        if session.environment_id:
            cleanup_home = record.get("cleanup_home") or (session.home if session.force_reauth else None)
            # HOME 已原子镜像成功；先更新恢复入口，清理暂存失败也能从主 HOME 重试。
            drafts.save(row, home="/home/node", cleanup_home=cleanup_home)
    _m().login_manager.cleanup(sid)
    result = {
        "id": account_id,
        "name": name,
        "auth_method": status.get("authMethod"),
    }
    if _m().account_runtime:
        result.update(cc2api_account_id=None, credentials_synced=False)
    if session.environment_id:
        if cleanup_home:
            if not re.fullmatch(r"/home/node/\.v3-login/[a-f0-9]{12}", cleanup_home):
                raise ValueError("暂存 HOME 归属无效，账号已保存但清理需检查")
            staged_profile, _ = drafts.profile(row, {"home": cleanup_home})
            drafts._safe_tree(staged_profile.parent, _m().account_runtime._root(row) / "home" / ".v3-login")
            if staged_profile.parent.exists():
                shutil.rmtree(staged_profile.parent)
        with _m()._db_lock:
            connection = _m().get_db()
            try:
                with connection:
                    connection.execute("UPDATE accounts SET enabled=1 WHERE id=? AND name=? AND cc2api_account_id IS NULL AND deleted_at IS NULL", (account_id, name))
            finally:
                connection.close()
        _m()._login_drafts()._path(session.environment_id).unlink(missing_ok=True)
    with _m().login_manager._lock:
        _m().login_manager.completed[sid] = {"result": result, "expires_at": _m().time.time() + 1800}
    return result


def login_cancel(sid: str):
    """放弃登录：停容器 + 清状态。可重复调用幂等。"""
    if _m().login_manager:
        session = _m().login_manager.get(sid)
        if session:
            with _m()._oauth_owner_lock(session.name):
                if session.remote_operation:
                    try:
                        _m().login_manager.cleanup(sid)
                    except Exception:
                        raise HTTPException(503,'原节点登录清理仍需核对，材料和维护门禁已保留') from None
                    return {"ok": True}
                if session.binding_id is not None and session.commit_context["path"].exists():
                    _m().account_runtime.reconcile(session.commit_context["environment_id"])
                    if session.commit_context["path"].exists():
                        raise HTTPException(409, "提交结果仍需对账，暂存凭据和维护门禁已保留")
                if session.environment_id:
                    drafts = _m()._login_drafts()
                    row = drafts.row(session.environment_id)
                    if row and drafts.record(row)["phase"] == "submitting":
                        raise HTTPException(409, "账号保存尚未完成，请先重试提交，不能取消并丢弃产物")
                try:
                    _m().login_manager.cleanup(sid)
                except Exception:
                    raise HTTPException(503, "取消清理未完成，草稿与产物已保留；请刷新账号列表后恢复检查") from None
    return {"ok": True}


def register_routes(app: FastAPI) -> None:
    """将本模块全部 FastAPI 路由按原声明顺序注册到共享 ``app`` 实例。

    :param app: 共享 FastAPI 应用实例。
    :return: None。
    """
    app.get("/api/accounts/login-drafts")(list_login_drafts)
    app.post("/api/accounts/login-drafts/{environment_id}/reconcile")(reconcile_login_draft)
    app.post("/api/accounts/login-drafts/{environment_id}/resume")(resume_login_draft)
    app.post("/api/accounts/login-drafts/{environment_id}/restart")(restart_login_draft)
    app.delete("/api/accounts/login-drafts/{environment_id}")(delete_login_draft)
    app.post("/api/accounts/login/start")(login_start)
    app.post("/api/accounts/login/{sid}/code")(login_code)
    app.get("/api/accounts/login/{sid}/code/{request_id}")(login_code_receipt)
    app.get("/api/accounts/login/{sid}/status")(login_status)
    app.websocket("/api/accounts/login/ws/{sid}")(login_ws)
    app.post("/api/accounts/login/{sid}/commit")(login_commit)
    app.delete("/api/accounts/login/{sid}")(login_cancel)
