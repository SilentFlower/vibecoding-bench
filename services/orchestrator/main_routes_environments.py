"""V3 内部控制接口 `/internal/v3/*` 与 `/api/environments*` 路由模块。"""
from __future__ import annotations

from account_runtime import RuntimeBusy
from account_runtime import RuntimeCapacityUnavailable
from account_update_identity import role_release
from agy_auth import ALLOWED_ACTIONS as AGY_AUTH_ACTIONS
from agy_auth import safe_error_summary as safe_agy_auth_error_summary
from agy_kernel_release import KernelPreset
from agy_runtime.capture import read_snapshot as read_agy_snapshot
from agy_runtime.capture import save_ingress as save_agy_ingress
from cluster_environment_control import RemoteEnvironmentControl
from concurrent.futures import ThreadPoolExecutor
from content_capture_settings import read_settings as read_content_capture
from content_capture_settings import set_settings as set_content_capture
from contextlib import ExitStack
from contextlib import nullcontext
from contextvars import copy_context
from cpu_resources import read_resources as read_cpu_resources
from cpu_resources import set_resources as set_cpu_resources
from docker.errors import DockerException
from docker.errors import NotFound
from fastapi import Header
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi.responses import JSONResponse
from native_capture import CaptureExpired
from native_capture import read_capture
from native_capture_policy import capture_enabled as native_capture_enabled
from native_criu_settings import read_settings as read_criu
from native_criu_settings import set_settings as set_criu
from native_sender import NativePreparationBlocked
from physical_features import physical_features_summary
from proxy_references import collect_references
from proxy_sync import synchronize_proxy
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import StrictBool
from pydantic import StrictFloat
from pydantic import StrictInt
from pydantic import StrictStr
from requests.exceptions import RequestException
from system_update_rollout import tui_install_node
from system_update_rollout import tui_install_record
from typing import Annotated
from typing import Literal
import base64
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
from fastapi import FastAPI
from main_runtime_bridge import main_module as _m


_agy_auth_manager = None
_agy_auth_manager_lock = threading.Lock()


def _resume_account_deletions() -> None:
    """重新进入原账号的删除流程，已归档和已经换代的环境保持独立。@return 无。"""
    connection = _m().get_db()
    try:
        pending = connection.execute("SELECT json_extract(e.fingerprint_json,'$.account_deletion') FROM "
            "account_environments e JOIN accounts a ON a.id=e.account_id WHERE a.deleted_at IS NULL "
            "AND json_type(e.fingerprint_json,'$.account_deletion')='object'").fetchall()
    finally:
        connection.close()
    for item in pending:
        scope = json.loads(item[0])
        try:
            _m()._delete_account(scope['account_id'], scope)
        except (HTTPException, RuntimeError, OSError, ValueError, DockerException):
            continue


def _agy_account_hostname(target_account_id: int) -> str | None:
    """读取 AGY 账号环境持久主机名。@param target_account_id 网关账号 ID。@return 主机名或 None。"""
    from agy_environment import lookup as lookup_agy_environment
    if not _m().account_runtime:
        return None
    row = lookup_agy_environment(_m().account_runtime, target_account_id)
    if not row:
        return None
    fingerprint = json.loads(row.get('fingerprint_json') or '{}')
    return fingerprint.get('hostname') if isinstance(fingerprint, dict) else None


def _get_agy_auth_manager(*, require_existing_dir: bool = False):
    """按统一配置懒加载 AgyAuthManager，确保清理循环与管理路由共用一致的主机名查询回调。
    @param require_existing_dir 为 True 时仅当 agy-auth 目录已存在才初始化。
    @return AgyAuthManager 实例或 None。
    """
    from agy_auth import AgyAuthManager
    with _m()._agy_auth_manager_lock:
        if (_m()._agy_auth_manager is None and _m().account_runtime
                and (not require_existing_dir or (_m().BENCH_DATA / 'agy-auth').exists())):
            _m()._agy_auth_manager = AgyAuthManager(
                _m().account_runtime.client,
                _m().BENCH_DATA,
                _m().HOST_BENCH_DATA,
                _m().account_runtime.image,
                _m().account_runtime.network,
                hostname_lookup=_m()._agy_account_hostname,
            )
        return _m()._agy_auth_manager


async def _agy_auth_cleanup_loop():
    """回收到期原生授权并收口容量操作，失败保留原操作等待重试。@return 无。"""
    while True:
        try:
            def cleanup():
                """在现有部署门禁内读取同操作资源。"""
                with _m().UPDATE_GATE.admission('agy-auth:cleanup'):
                    manager = _m()._get_agy_auth_manager(require_existing_dir=True)
                    try:
                        if manager:
                            manager.cleanup()
                    finally:
                        if _m().account_runtime:
                            from agy_capacity import reconcile_pending
                            _m()._resume_account_deletions()
                            reconcile_pending(_m().account_runtime)
                            if _m().agy_placement:
                                _m().agy_placement.reconcile_capacities()
                                _m().agy_placement.reconcile_retired()
            await _m().asyncio.to_thread(cleanup)
        except Exception:
            # 失败保留私有材料，下一周期按原归属重试。
            pass
        await _m().asyncio.sleep(30)


_AGY_AUTH_ROUTE_SAFE_ERRORS = frozenset({
    "输入超限",
    "平台正在维护，等待本次更新完成",
})


def _log_agy_auth_warning(action: str, account_id: int | None, error_type: str, reason: str | None = None) -> None:
    """记录脱敏后的 AGY 原生管理操作告警日志，严禁输出凭据、授权码或代理信息。

    @param action 路由动作名。
    @param account_id 请求中的正整数账号 ID；未提供或非法时为 None。
    @param error_type 异常类名或固定错误分类。
    @param reason 仅限白名单内的安全错误摘要；未命中时省略。
    @return 无。
    """
    safe_action = action if action in AGY_AUTH_ACTIONS else "invalid"
    # 未命中白名单时仅输出异常类名，防止下游异常正文透出 token、授权码或代理账密。
    if reason:
        logging.getLogger(_m().__name__).warning(
            "AGY 原生操作失败 action=%s account_id=%s error_type=%s reason=%s",
            safe_action, account_id, error_type, reason)
    else:
        logging.getLogger(_m().__name__).warning(
            "AGY 原生操作失败 action=%s account_id=%s error_type=%s",
            safe_action, account_id, error_type)


async def v3_agy_auth(action: str, request: Request):
    """在受信管理通道执行 AGY 原生账号操作。@param action 操作。@param request 私有输入。@return 有界原生结果。"""
    from agy_auth import EXCHANGE_CLIENT_ERRORS, AgyEligibilityError

    if not _m().V3_ENABLED or not _m().account_runtime:
        _m()._log_agy_auth_warning(action, None, "HTTPException", "AGY 管理能力尚未就绪")
        raise HTTPException(503, "AGY 管理能力尚未就绪")
    account_id: int | None = None
    try:
        payload = await request.body()
        if len(payload) > 65536:
            raise ValueError("输入超限")
        value = json.loads(payload)
        if isinstance(value, dict):
            raw_account_id = value.get("account_id")
            # 仅提取合法正整数账号 ID，避免恶意或异常类型载荷进入日志。
            if type(raw_account_id) is int and raw_account_id >= 1:
                account_id = raw_account_id
        def execute():
            """复用部署门禁，私有参数只在本操作内传递。"""
            with _m().UPDATE_GATE.admission('agy-auth:' + action):
                return _m()._get_agy_auth_manager().handle(action, value)
        return await _m().asyncio.to_thread(execute)
    except AgyEligibilityError as error:
        # 资格验证失败时日志仅输出固定安全摘要，verify 路由额外透传白名单验证链接供网关持久化展示。
        _m()._log_agy_auth_warning(
            action,
            account_id,
            type(error).__name__,
            safe_agy_auth_error_summary(error, extra_messages=_m()._AGY_AUTH_ROUTE_SAFE_ERRORS),
        )
        if action == "verify":
            return JSONResponse(
                status_code=502,
                content={
                    "detail": str(error),
                    "error_code": "eligibility_check_failed",
                    "validation_url": error.validation_url,
                },
            )
        raise HTTPException(503, "AGY 原生操作未完成，请核对原会话或凭据操作") from None
    except Exception as error:
        # 解析及下游错误正文可能含授权码或代理账密，日志仅保留白名单摘要或异常类名，公开响应只给固定状态。
        summary = safe_agy_auth_error_summary(error, extra_messages=_m()._AGY_AUTH_ROUTE_SAFE_ERRORS)
        _m()._log_agy_auth_warning(
            action,
            account_id,
            type(error).__name__,
            summary,
        )
        if action == "exchange" and summary in EXCHANGE_CLIENT_ERRORS:
            raise HTTPException(400, summary) from None
        if action == "verify" and summary in ("AGY 平台额度读取失败", "AGY 访问凭据有效期不足"):
            raise HTTPException(503, summary) from None
        raise HTTPException(503, "AGY 原生操作未完成，请核对原会话或凭据操作") from None


def v3_session_grant():
    """受控管理桥交换独立 HttpOnly 会话，不返回管理密码。"""
    if not _m().V3_ENABLED:
        raise HTTPException(404)
    response = JSONResponse({"ok": True})
    response.set_cookie(_m()._SESSION_COOKIE, _m()._make_session_token(_m().WEBUI_USER), httponly=True,
        samesite="strict", path="/runtime", max_age=_m()._SESSION_TTL)
    return response


def v3_session_verify(request: Request):
    """验证浏览器会话；仅内部桥可调用。"""
    if not _m().V3_ENABLED or not _m()._verify_session_token(request.cookies.get(_m()._SESSION_COOKIE, "")):
        raise HTTPException(401)
    return {"ok": True}


def v3_terminal_ticket(request: Request, body: dict):
    """签发一分钟且绑定会话及具体 WS 路径的票据。"""
    cookie = request.cookies.get(_m()._SESSION_COOKIE, "")
    if not _m().V3_ENABLED or not _m()._verify_session_token(cookie):
        raise HTTPException(401)
    path = body.get("path", "")
    if not re.fullmatch(r"/api/(?:accounts/login/ws|run-continue/ws)/[a-f0-9]{12}", path):
        raise HTTPException(400, "终端路径不合法")
    payload = f"{path}|{int(_m().time.time()) + 60}|{hashlib.sha256(cookie.encode()).hexdigest()}"
    signature = hmac.new(_m()._SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return {"ticket": base64.urlsafe_b64encode(f"{payload}|{signature}".encode()).decode().rstrip("=")}


def v3_proxy_references():
    """提供内部目录引用，沿用服务鉴权且禁止公开代理认证。

    :return: 任务账号、草稿及 SSH 节点的内部摘要引用
    """
    if not _m().V3_ENABLED:
        raise HTTPException(404)
    # 读取期间完成的切线也使旧引用快照失效，不能仅检查读取结束时是否忙碌。
    result = _m().task_proxy_activity.references(lambda: collect_references(
        _m().get_db, _m()._login_drafts() if _m().account_runtime else None, _m().cluster_service))
    if not _m().account_runtime or _m().cluster_service is None:
        result["complete"] = False
    return result


def v3_node_proxies():
    """提供内部 SSH 节点代理只读投影，供网关桥匹配代理目录并输出脱敏展示字段。

    :return: SSH 节点代理列表及完整性标志
    """
    if not _m().V3_ENABLED:
        raise HTTPException(404)
    if _m().cluster_service is None:
        return {"items": [], "complete": False}
    def read():
        items, complete = _m().cluster_service.list_node_proxies()
        return {"items": items, "complete": complete}
    return _m().task_proxy_activity.references(read)


def v3_proxy_sync(body: dict):
    """使用内部服务证明同步空闲任务、草稿或 SSH 节点代理，保持原维护门禁。

    :param body: 私有同步目标与连接
    :return: 可重试的同步状态，禁止公开私有配置
    """
    if not _m().V3_ENABLED or not _m().account_runtime or not _m().login_manager:
        raise HTTPException(503, "线路同步运行时尚未就绪")
    try:
        with _m().UPDATE_GATE.admission('proxy-linked-sync'):
            return synchronize_proxy(body, _m().get_db, _m()._db_lock, _m().account_runtime, _m()._login_drafts(),
                _m()._oauth_owner_lock, _m()._profile_lock, _m().login_manager.has_active_name, cluster_service=_m().cluster_service)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, DockerException):
        raise HTTPException(409, "关联环境正在使用或等待对账，稍后重试同步") from None


def v3_quiesce(account_id: int, body: dict):
    """凭配置事务的门禁证明收口固定实例，避免配置修改后仍发送旧请求。

    :param account_id: cc2api 账号 ID
    :param body: 当前 owner 与 generation
    :return: 已确认空闲并停止的结果
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    from agy_environment import lookup as agy_lookup, quiesce as agy_quiesce
    agy=agy_lookup(_m().account_runtime,account_id)
    if agy:
        try:
            with _m().account_runtime.environment_lock(agy['environment_id']):
                handled, _ = _m().agy_placement.control(agy, 'quiesce', body) if _m().agy_placement else (False, None)
                if not handled:
                    agy_quiesce(_m().account_runtime,agy,body)
        except (ValueError,RuntimeError,OSError):
            raise HTTPException(409,'AGY环境仍有原生工作或配置许可已变化') from None
        return {'ok':True}
    connection = _m().get_db()
    try:
        account = connection.execute("SELECT * FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL", (account_id,)).fetchone()
    finally:
        connection.close()
    if not account:
        return {"ok": True}
    account = dict(account)
    with _m().account_runtime._account_lock(account):
        snapshot = _m().cc2api_client._request("GET", f"/admin/runtime/accounts/{account_id}/lease")
        lease = snapshot.get("lease")
        if not lease or not lease.get("exclusive", True) or lease["owner"] != body.get("owner") or lease["generation"] != body.get("generation") or snapshot["active"]:
            raise HTTPException(409, "配置门禁证明无效")
        if _m().cluster_service and _m().cluster_service.store.assignment(account['id'])['kind']=='ssh':
            if _m().login_manager and _m().login_manager.has_active_name(account['name']):
                raise HTTPException(409,'原节点登录已预留账号，配置事务继续等待')
            try:
                _m().quiesce_remote(_m().cluster_service,_m().account_runtime,account,lease)
            except (ValueError,RuntimeError,KeyError):
                raise HTTPException(409,'所属节点仍有工作或配置收口需要核对') from None
            except Exception:
                raise HTTPException(503,'所属节点实际停止暂未确认，请稍后核对') from None
            return {"ok": True}
        row = _m().account_runtime._row(account["name"], account["id"])
        with _m().account_runtime.lock:
            busy = bool(_m().account_runtime.environment_jobs(row["environment_id"]))
        if busy or _m().account_runtime._running_sender_active(row):
            raise HTTPException(409, "账号环境仍有工作或发送连接")
        if row["container_id"]:
            try:
                _m().account_runtime._stop_environment(row)
            except NotFound:
                pass
        _m().account_runtime._update(row, state="stopped")
    return {"ok": True}


class AgyCapacityIn(BaseModel):
    """受信网关冻结的 AGY 容量操作。"""

    model_config = ConfigDict(extra='forbid')
    operation_id: StrictStr
    before: StrictInt
    target: StrictInt
    phase: Literal['prepare', 'settle', 'reconcile']


def v3_agy_capacity(account_id: int, body: AgyCapacityIn) -> dict:
    """在所属环境应用或收口容量变更。@param account_id 网关账号。@param body 原操作。@return 同操作回执。"""
    from agy_capacity import CapacityError, change_capacity
    if not _m().account_runtime:
        raise HTTPException(503, 'capacity_pending')
    if (account_id < 1 or not re.fullmatch(r'[a-f0-9]{32}', body.operation_id)
            or not 1 <= body.before <= 64 or not 1 <= body.target <= 64):
        raise HTTPException(400, 'capacity_changed')
    try:
        with _m().UPDATE_GATE.admission('agy-capacity'):
            if _m().agy_placement:
                _m().agy_placement.capacity(account_id, body.operation_id, body.before, body.target, body.phase)
            else:
                change_capacity(_m().account_runtime, account_id, body.operation_id, body.before, body.target, body.phase)
    except CapacityError as error:
        raise HTTPException(409, str(error)) from None
    except (ValueError, KeyError, OSError, RuntimeError, DockerException):
        raise HTTPException(503, 'capacity_pending') from None
    return {'ok': True, 'operation_id': body.operation_id}


def v3_native_capture(account_id: int, attempt_id: str, platform: str = 'claude_code'):
    """按唯一账号绑定读取私有组装快照，保持环境休眠状态。

    :param account_id: 网关账号 ID。
    :param attempt_id: 当前诊断尝试 UUID。
    :param platform: 已保存诊断所属账号平台。
    :return: 已脱敏快照；缺失 404，损坏或读取失败 503。
    """
    if not _m().V3_ENABLED or not _m().account_runtime:
        raise HTTPException(404)
    if platform not in {'claude_code','antigravity'}:
        raise HTTPException(400,'采集平台无效')
    if platform=='antigravity':
        try:
            row=_m().lookup_agy_environment(_m().account_runtime,account_id)
            if not row:raise HTTPException(404,'AGY账号环境未登记')
            if _m().agy_placement:
                with _m().agy_placement.current(account_id) as (current, assignment):
                    if assignment['kind'] == 'ssh':
                        result = _m().agy_placement.exact(current, assignment, 'agy-capture-read', attempt_id=attempt_id)
                        if result.get('attempt_id') != attempt_id:
                            raise ValueError('AGY 节点采集尝试已变化')
                        if result.get('state') == 'missing':
                            raise FileNotFoundError
                        if result.get('state') == 'expired':
                            raise TimeoutError
                        if result.get('state') != 'available' or not isinstance(result.get('snapshot'), dict):
                            raise ValueError('AGY 节点采集回执待核对')
                        return result['snapshot']
                    return read_agy_snapshot(_m().account_runtime._root(current),account_id,attempt_id)
            return read_agy_snapshot(_m().account_runtime._root(row),account_id,attempt_id)
        except TimeoutError:raise HTTPException(410,'采集文件已超过七天保留期')
        except FileNotFoundError:raise HTTPException(404,'采集文件缺失、尚未生成或已清理')
        except (ValueError,RuntimeError,OSError):raise HTTPException(503,'采集文件读取失败')
    connection = _m().get_db()
    try:
        rows = connection.execute("SELECT e.* FROM account_environments e JOIN accounts a ON a.id=e.account_id "
            "WHERE a.cc2api_account_id=? AND a.deleted_at IS NULL", (account_id,)).fetchall()
    finally:
        connection.close()
    if len(rows) != 1:
        raise HTTPException(409, "账号没有唯一的 v3 环境绑定")
    try:
        remote=_m()._remote_environment_result(dict(rows[0]),'environment-capture-read',{'attempt_id':attempt_id})
        if remote is not None:
            if remote.get('state')=='expired':
                raise CaptureExpired('原Node采集已过保留期')
            if remote.get('state')=='missing':
                raise FileNotFoundError('原Node采集尚未生成或已清理')
            if remote.get('state')!='available' or not isinstance(remote.get('snapshot'),dict):
                raise ValueError('原Node采集回执需要核对')
            return remote['snapshot']
        return read_capture(_m().account_runtime._root(dict(rows[0])), account_id, attempt_id)
    except (CaptureExpired,TimeoutError):
        raise HTTPException(410, "采集文件已超过七天保留期")
    except FileNotFoundError:
        raise HTTPException(404, "采集文件缺失、尚未生成或已清理")
    except (ValueError, OSError):
        raise HTTPException(503, "采集文件读取失败")


class AgyIngressIn(BaseModel):
    """受信网关独立入站旁路，代次与内容均在写入前核对。"""
    model_config=ConfigDict(extra='forbid')
    environment_generation: StrictInt
    ingress: dict


def v3_agy_ingress(account_id: int, attempt_id: str, body: AgyIngressIn):
    """只发布已绑定账号的有界脱敏入口，不启动环境。@param account_id 网关账号。@param attempt_id 原尝试。@param body 冻结代次及预览。@return 保存状态。"""
    if not _m().V3_ENABLED or not _m().account_runtime:raise HTTPException(404)
    try:
        row=_m().lookup_agy_environment(_m().account_runtime,account_id)
        if not row:raise HTTPException(404,'AGY账号环境未登记')
        with _m().account_runtime.environment_lock(row['environment_id']):
            row=_m().lookup_agy_environment(_m().account_runtime,account_id)
            if row['generation']!=body.environment_generation:raise HTTPException(409,'采集环境代次已改变')
            fingerprint=json.loads(row['fingerprint_json'])
            if not native_capture_enabled(fingerprint):raise HTTPException(409,'账号内容采集已关闭')
            if _m().agy_placement:
                assignment = _m().agy_placement.store.agy_assignment(account_id)
                if assignment['phase'] != 'ready' and not _m().agy_placement.store.agy_draining(account_id, assignment['revision']):
                    raise HTTPException(409,'采集环境正在迁移收口')
                if assignment['kind'] == 'ssh':
                    result = _m().agy_placement.exact(row, assignment, 'agy-ingress', attempt_id=attempt_id, ingress=body.ingress)
                    if result.get('attempt_id') != attempt_id or result.get('state') != 'saved':
                        raise ValueError('AGY 节点入站采集未确认')
                    return {'state':'saved'}
            save_agy_ingress(_m().account_runtime._root(row)/'flows/api/agy-prepared',account_id,attempt_id,body.ingress)
    except (ValueError,RuntimeError,OSError,TypeError):raise HTTPException(503,'AGY入口快照保存失败')
    return {'state':'saved'}


def prepare_agy_environment_deletion(account_id: int, body: dict) -> dict:
    """在网关删除前持久登记并静默专属环境。@param account_id 网关账号。@param body 网关租约及重试来源。@return 准备回执。"""
    if not _m().agy_placement:
        raise HTTPException(503, 'AGY 运行环境管理暂不可用')
    try:
        with _m().UPDATE_GATE.admission('agy-environment-retirement'):
            _m().agy_placement.prepare_deletion(account_id, body)
            return {'ok': True}
    except (ValueError, RuntimeError, OSError, DockerException):
        raise HTTPException(409, 'AGY 原环境仍有活动或清理待重试') from None


def finish_agy_environment_deletion(account_id: int) -> dict:
    """凭网关删除事实确认专属环境清理。@param account_id 网关账号。@return 原环境清理回执。"""
    if not _m().agy_placement:
        raise HTTPException(503, 'AGY 运行环境管理暂不可用')
    try:
        with _m().UPDATE_GATE.admission('agy-environment-retirement'):
            return {'retired': _m().agy_placement.finish_deletion(account_id)}
    except (ValueError, RuntimeError, OSError, DockerException):
        raise HTTPException(503, 'AGY 环境清理待重试') from None


def v3_agy_environment(account_id: int, prepare: bool = False) -> dict:
    """登记环境并按需申请后台绑定。@param account_id 网关账号。@param prepare 是否申请预热绑定。@return 当前归属与准备状态。"""
    if not _m().account_runtime:
        raise HTTPException(404, 'AGY 运行环境未启用')
    from agy_environment import BackgroundPreparationDeferred, background_wake, lookup, register_ready, transport
    try:
        with _m().UPDATE_GATE.admission('agy-environment-preparation'):
            try:
                row = register_ready(_m().account_runtime, account_id)
            except ValueError:
                raise HTTPException(409, 'AGY 账号尚未完成凭据登记') from None
            result = {'environment_id': row['environment_id'], 'generation': row['generation']}
            if not prepare:
                return {**result, 'state': 'registered'}
            try:
                if _m().agy_placement:
                    binding = _m().agy_placement.transport(account_id, wake=False, background=True)
                else:
                    with _m().account_runtime.environment_lock(row['environment_id']):
                        current = lookup(_m().account_runtime, account_id)
                        if current is None or current['environment_id'] != row['environment_id']:
                            raise ValueError('AGY 环境归属已变化')
                        config = _m().account_runtime.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config')
                        wake = background_wake(current, config)
                        binding = transport(_m().account_runtime, account_id, wake=wake, allow_eviction=False)
            except RuntimeCapacityUnavailable:
                return {**result, 'state': 'unprepared', 'reason': 'waiting_capacity'}
            except BackgroundPreparationDeferred as error:
                return {**result, 'state': 'unprepared', 'reason': str(error)}
            except (ValueError, RuntimeError, OSError, DockerException):
                # 创建角色可能已经推进代次，失败必须和当前卡片归属一致。
                current = lookup(_m().account_runtime, account_id)
                if current and current['environment_id'] == result['environment_id']:
                    result['generation'] = current['generation']
                return {**result, 'state': 'failed', 'reason': 'environment_prepare_failed'}
            if binding is None:
                return {**result, 'state': 'unprepared', 'reason': 'environment_unavailable'}
            return {'environment_id': binding['environment_id'], 'generation': binding['generation'],
                'state': 'bound', 'binding': binding}
    except (RuntimeError, OSError, sqlite3.Error):
        raise HTTPException(503, 'AGY 环境登记暂不可用') from None


def _transport_install_blocked(account: dict) -> bool:
    # 中央开放后各环境仍处于原安装范围。旧调度请求和迟到回执都等候新绑定就绪。
    record = tui_install_record(_m().account_runtime)
    if not record:
        return False
    if _m().cluster_service:
        assignment = _m().cluster_service.store.assignment(account['id'])
        if assignment['kind'] == 'ssh':
            node = _m().cluster_service.store.get(assignment['node_id'])
            if not tui_install_node(record, node):
                return False
            env_id = None
            connection = _m().account_runtime.database()
            try:
                env_row = connection.execute(
                    'SELECT environment_id FROM account_environments WHERE account_id=?',
                    (account['id'],),
                ).fetchone()
                if env_row is not None:
                    env_id = env_row['environment_id']
            finally:
                connection.close()
            return not _m().cluster_service.node_account_admitted(
                node,
                kind='claude',
                account_id=account['id'],
                environment_id=env_id,
                target_release=record['control_release'],
                account_release=record.get('account_release'),
                check_tui_install=True,
            )
    entry = next((identifier for identifier, origin in record['environments'].items()
        if origin['account_id'] == account['id'] and origin['gateway_account_id'] == account['cc2api_account_id']), None)
    if entry is None:
        return False
    from system_update_contract import safe_read, strict_json
    connection = _m().account_runtime.database()
    try:
        row = connection.execute('SELECT * FROM account_environments WHERE environment_id=? AND account_id=?',
            (entry, account['id'])).fetchone()
    finally:
        connection.close()
    if row is None:
        return True
    try:
        done = strict_json(safe_read(_m().account_runtime._root(dict(row)) / 'runtime/account-rollout.json', private=True))
    except FileNotFoundError:
        return True
    if (done.get('operation_id') != record['operation_id'] or done.get('environment_id') != entry
            or done.get('original_generation') != record['environments'][entry]['generation']
            or done.get('completed') is not True):
        return True
    if (done.get('stopped') is True and row['state'] == 'stopped' and row['generation'] == done.get('generation')
            and not any(row[key] for key in ('container_id', 'sender_container_id', 'network_container_id'))):
        return False
    generation = done.get('next_generation')
    return (type(generation) is not int or generation <= done['original_generation']
        or generation > row['generation'])


def v3_transport(account_id: int, wake: bool = True, tui_previous_release: bool = False,
                 tui_oauth_profile: bool = False, prepare_tui: bool = False,
                 tui_rollback_generation: Annotated[int | None, Query(ge=0)] = None,
                 recovery_lease: Annotated[str | None, Header(alias='x-v3-recovery-lease')] = None):
    """解析唯一绑定账号并返回受限发送实例。
    :param account_id: Gateway 账号。:param wake: 是否唤醒环境。
    :param tui_previous_release: 是否接受原版回执绑定。:param tui_oauth_profile: 是否读取 V2 OAuth 画像。
    :param prepare_tui: 从 V2 保存或准备入口准备当前账号的交互 CLI。
    :param tui_rollback_generation: 仅回切时使用的旧登记代次，零表示历史无代次格式。
    :param recovery_lease: 仅人工刷新恢复期间有效的一次性内存租约请求头。
    :return: 私有传输绑定、回切核验或空值。
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    configuration = _m().account_runtime.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/config')
    if prepare_tui and (not wake or configuration.get('platform') != 'claude_code'
                        or configuration.get('auth_type') != 'oauth' or configuration.get('status') != 'active'):
        raise HTTPException(409, '直发准备需要当前活跃的受管 Claude 账号')
    if tui_rollback_generation is not None and (wake or not _m().V3_ENABLED or not _m().cluster_service
            or configuration.get('request_backend') != 'tui_v2'):
        raise HTTPException(409, '回切核验需要原 V2 账号与只读绑定')
    if configuration.get('platform') == 'antigravity':
        from agy_environment import transport as agy_transport
        from agy_tool_continuation import configured_binding
        try:
            binding = _m().agy_placement.transport(account_id, wake=wake) if _m().agy_placement else agy_transport(_m().account_runtime, account_id, wake=wake)
            return configured_binding(_m().account_runtime.data, binding)
        except (ValueError, RuntimeError, OSError, DockerException):
            raise HTTPException(503, 'AGY账号环境未就绪或需要维护') from None
    connection = _m().get_db()
    try:
        rows = connection.execute("SELECT * FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL",
            (account_id,)).fetchall()
    finally:
        connection.close()
    if len(rows) != 1:
        raise HTTPException(409, "账号没有唯一的 v3 环境绑定")
    account = dict(rows[0])
    preparation = {'prepare_tui': True} if prepare_tui else {}
    # 仅当请求头携带与当前活跃恢复调用匹配的一次性内存租约时，才放行单账号静态对账态传输准备。
    ownership_source = (
        _m().credential_ownership.active_refresh_recovery_source(
            int(account['id']), account.get('cc2api_account_id'), recovery_lease
        )
        if _m().credential_ownership and recovery_lease
        else None
    )
    try:
        if tui_rollback_generation is None and _m()._transport_install_blocked(account):
            raise HTTPException(503, '账号环境正在安装系统更新')
        if _m().cluster_service and _m().cluster_service.store.assignment(account['id'])['kind'] == 'ssh':
            if not wake:
                binding = _m().cluster_service.existing_remote_transport(account, _m().account_runtime,
                    allow_previous_release=(tui_previous_release and configuration.get('request_backend') == 'tui_v2'))
            else:
                if _m().credential_ownership:
                    _m().credential_ownership.guard(account, ownership_source)
                binding = _m().cluster_service.prepare_remote(account, _m().account_runtime, _m().cc2api_client, _m()._quota_identity(account),
                                                         **preparation)
        elif not wake:
            placement = (lambda current: _m().cluster_service.admit_local(current, allow_node_drain=True)) if _m().cluster_service else None
            binding = _m().account_runtime.existing_transport(
                account, placement_check=placement, ownership_source=ownership_source
            )
        else:
            binding = _m().account_runtime.transport(
                account, _m().effective_claude_code_version(), ownership_source=ownership_source, **preparation
            )
        if tui_rollback_generation is not None:
            return _m().cluster_service.tui_rollback_status(account, _m().account_runtime, binding, tui_rollback_generation)
        if binding and configuration.get('request_backend') == 'tui_v2':
            if tui_oauth_profile and configuration.get('auth_type') == 'oauth':
                profile = _m().account_runtime.tui_oauth_profile(account)
                if profile is not None:
                    binding = {**binding, 'tui_oauth_profile': profile}
            if _m().cluster_service:
                proofs = _m().cluster_service.tui_transport_predecessors(account, _m().account_runtime, binding)
                if proofs:
                    binding = {**binding, 'tui_predecessors': proofs}
        return binding
    except NativePreparationBlocked as error:
        raise HTTPException(503, "原生运行时资源预算不满足，请调整后重试",
            headers={'x-v3-runtime-reason': error.reason}) from None
    except (ValueError, RuntimeError, OSError, DockerException):
        raise HTTPException(503, "账号环境未就绪或需要维护")


def _v3_environment_summary(row: dict, ownerships: dict, native_preparations: dict,
                            native_preparation_error: str | None) -> dict:
    """汇总单个环境的只读状态，数据库连接和维护锁保持独立。

    :param row: 本轮环境行。
    :param ownerships: 本轮凭据归属摘要。
    :param native_preparations: 本轮原生准备快照。
    :param native_preparation_error: 快照读取错误。
    :return: 原合同的公开环境投影。
    """
    from agy_environment import lookup_environment, summary as agy_summary
    from agy_kernel_selection import state as agy_kernel_state
    agy = lookup_environment(_m().account_runtime, row['environment_id'])
    if agy:
        result = _m().agy_placement.summary(agy) if _m().agy_placement else agy_summary(_m().account_runtime, agy)
        result['agy_kernel'] = agy_kernel_state(_m().account_runtime, agy, result.pop('agy_effective_kernel', None))
        gateway_id = agy['gateway_account_id']
        observation = native_preparations.get(gateway_id, {})
        runtime = result.setdefault('agy_runtime', {})
        same_environment = (observation.get('environment_id') == result['environment_id']
                            and observation.get('generation') == result['generation'])
        if not result['busy'] and not runtime.get('active'):
            if same_environment and observation.get('state') == 'disabled':
                runtime.update(state='disabled', preparation_reason='account_disabled')
            elif (runtime.get('state') in ('unprepared', 'ready', 'unknown')
                    and observation.get('state') in ('unprepared', 'failed')):
                if same_environment and runtime.get('idle_workers', 0) == 0:
                    runtime.update(state=observation['state'], preparation_reason=observation.get('reason'))
                elif observation.get('scope') == 'account' and observation.get('account_id') == gateway_id:
                    # 账号层只能说明凭据或编排为何暂不可用，进程状态继续以原环境观测为准。
                    runtime['preparation_reason'] = observation.get('reason')
        return result
    account = None
    row['credential_ownership'] = ownerships.get(row['account_id'])
    if _m().cluster_service and row['account_id'] is None:
        try:
            placement=_m().cluster_service.draft_node(environment_id=row['environment_id'])
        except Exception:
            placement={'phase':'reconcile'}
        if placement is not None:
            row.update(login_draft=True,node_observed=False,node_message='登录草稿由原节点管理，请在任务账号页继续登录或完整清理',
                role_status={'cli':'unknown','sender':'unknown','network':'unknown'},busy=False,
                can_reprofile=False,reprofile_message='请通过原登录草稿入口操作',identity_status='原节点登录草稿',
                cli_versions=[],run_window=None,gateway_account_id=None,request_backend=None,native_preparation=None,
                native_kernel=None,criu=None,content_capture=None)
            if placement.get('node_id') is not None:
                row['node']={key:placement[key] for key in ('node_id','node_key','node_name','kind','enabled')}
            try:
                operation=_m()._remote_draft_record(row)
                if operation is None or operation['record']['scope'] is None:
                    raise ValueError('原草稿资源准备结果需要核对')
                observed=_m().cluster_draft_logins.summary(operation['operation_id'])
                row.update(state=observed['state'],node_observed=True)
                row['role_status']['cli']=observed['container_status']
            except Exception:
                row['state']='reconcile'
            row['fingerprint']=json.loads(row.pop('fingerprint_json'))
            return row
    if row['account_id'] is not None:
        connection = _m().get_db()
        try:
            account = connection.execute('SELECT * FROM accounts WHERE id=?', (row['account_id'],)).fetchone()
        finally:
            connection.close()
    row['gateway_account_id'] = account['cc2api_account_id'] if account else None
    observation = native_preparations.get(row['gateway_account_id'])
    backend = observation.get('request_backend') if observation else None
    row['request_backend'] = backend if backend in ('legacy', 'native293', 'tui_v2') else None
    if _m().cluster_service and row['account_id'] is not None:
        row['node'] = _m().cluster_service.store.assignment(row['account_id'])
        if row['node']['kind'] == 'ssh':
            row.update(_m().cluster_service.remote_summary(row, _m().account_runtime, _m().effective_claude_code_version(), observation))
            row['fingerprint'] = json.loads(row.pop('fingerprint_json'))
            row['run_window'] = _m()._account_run_window(dict(account), public=True, zone=row['fingerprint']['tz']) if account else None
            row['native_preparation'] = None
            return row
    row["role_status"] = _m().account_runtime.role_status(row)
    if row['request_backend'] == 'tui_v2':
        row['tui_runtime'] = _m().account_runtime.tui_runtime_summary(row)
    blocker = _m().account_runtime.reprofile_blocker(row)
    row["fingerprint"] = json.loads(row.pop("fingerprint_json"))
    row["run_window"] = _m()._account_run_window(dict(account), public=True, zone=row["fingerprint"]["tz"]) if account else None
    row['native_preparation'] = _m().account_runtime.native_preparation_summary(row, dict(account) if account else None, native_preparations, native_preparation_error)
    row["physical_features"] = physical_features_summary(row,
        _m().account_runtime._root(row) / "runtime/physical-features.json", _m().time.time())
    with _m().account_runtime.lock:
        row["busy"] = bool(_m().account_runtime.environment_jobs(row["environment_id"]))
    try:
        with ExitStack() as locks:
            # 列表只取可立即获得的一致快照，不能等待登录或同步持有的维护锁。
            for guard in (_m()._oauth_owner_lock(row["name"]), _m()._profile_lock(row["name"]),
                    _m().account_runtime.environment_lock(row["environment_id"])):
                if not guard.acquire(blocking=False):
                    raise RuntimeBusy("账号正在维护，设备身份待核对")
                locks.callback(guard.release)
            identity = _m().account_runtime.read_cli_identity(row, _m().effective_claude_code_version())
        row["identity_status"] = ("已确认 CLI 本地设备身份" if ":config.userID" in identity["source"]
            else "已观测 CLI 设备身份")
    except ValueError as error:
        row["identity_status"] = str(error)
    row["can_reprofile"] = blocker is None
    row["reprofile_message"] = blocker
    try:
        row["native_kernel"] = _m().native_kernel_status(_m().account_runtime, row)
    except (OSError, ValueError, TypeError):
        row["native_kernel"] = None
    row['native_kernels'] = {'2.1.293': row['native_kernel']}
    row["platform_release"] = _m().account_runtime.release_id
    row['content_capture'] = None
    row['criu'] = None
    if account and account['cc2api_account_id'] is not None:
        guard = _m().account_runtime.environment_lock(row['environment_id'])
        if guard.acquire(blocking=False):
            try:
                current, _ = _m()._content_capture_account(row['environment_id'])
                row['content_capture'] = read_content_capture(_m().account_runtime, current,
                    native_preparations.get(current.get('gateway_account_id')))
                try:
                    row['criu'] = read_criu(_m().account_runtime, current,
                        native_preparations.get(current.get('gateway_account_id')))
                except (DockerException, OSError, ValueError, RuntimeError, TypeError):
                    row['criu'] = {'schema_version': 1, 'state': 'unknown', 'reason': 'read_failed'}
            except (HTTPException, OSError, ValueError, RuntimeError):
                pass
            finally:
                guard.release()
    try:
        row["runtime_release"] = role_release(_m().account_runtime, row)
        row["runtime_release_error"] = None
    except (OSError, ValueError):
        row["runtime_release"] = None
        row["runtime_release_error"] = "账号镜像来源待对账"
    row["cli_versions"] = sorted(path.name for path in (_m().account_runtime._root(row) / "cli").glob("*/.ready") for path in [path.parent])
    return row


def v3_environments(agy_accounts: Annotated[list[int] | None, Query()] = None) -> list[dict]:
    """列出未删除账号和登录草稿的环境，排除服务秘密和凭据。

    :param agy_accounts: 账号页本批需要读取的反重力网关账号。
    :return: 按名称排序的环境状态及固化基础参数。
    """
    if not _m().account_runtime:
        return []
    connection = _m().get_db()
    try:
        # AGY 和未提交的登录草稿都没有工程账号 ID，按平台映射排除已退役环境。
        active_agy = ("AND NOT EXISTS (SELECT 1 FROM platform_api_environments p JOIN agy_node_assignments b "
            "ON b.account_id=p.gateway_account_id WHERE p.environment_id=e.environment_id AND b.phase='retired') "
            if _m().agy_placement is not None else "")
        scope = ''
        if agy_accounts:
            scope = (" AND EXISTS (SELECT 1 FROM platform_api_environments p WHERE p.environment_id=e.environment_id"
                " AND p.platform='antigravity' AND p.gateway_account_id IN ("
                + ','.join('?' for _ in agy_accounts) + ')) ')
        rows = [dict(row) for row in connection.execute(
            "SELECT e.* FROM account_environments e WHERE e.state<>'retired' AND (e.account_id IS NULL OR EXISTS ("
            "SELECT 1 FROM accounts a WHERE a.id=e.account_id AND a.deleted_at IS NULL)) " + active_agy + scope
            + "ORDER BY e.name", tuple(agy_accounts or ())
        )]
    finally:
        connection.close()
    ownerships = _m().credential_ownership.summaries() if _m().credential_ownership else {}
    native_preparations, native_preparation_error = _m().account_runtime.native_preparation_snapshots()
    if not rows:
        return []
    # Docker读取可跨环境并行；按输入顺序收集结果，保持列表顺序和错误合同。
    with ThreadPoolExecutor(max_workers=min(3, len(rows)), thread_name_prefix='environment-summary') as pool:
        futures = [pool.submit(copy_context().run, _m()._v3_environment_summary, row, ownerships,
            native_preparations, native_preparation_error) for row in rows]
        environments = [future.result() for future in futures]
    agy_environments = [row for row in environments if row.get('platform') == 'antigravity']
    if agy_environments and _m().cc2api_client:
        try:
            names = {account['id']: account['name'] for account in _m().cc2api_client.list_accounts(platform='antigravity')
                if account.get('platform') == 'antigravity' and type(account.get('id')) is int
                and isinstance(account.get('name'), str) and account['name']}
        except (ConnectionError, ValueError):
            names = {}
        for row in agy_environments:
            row['gateway_account_name'] = names.get(row['gateway_account_id'])
    return environments


def refresh_v3_physical_features(environment_id: str) -> dict:
    """显式采集空闲环境特征，失败不覆盖已有观察或创建容器。

    :param environment_id: 持久环境标识。
    :return: 成功结果；停止/占用/归属冲突返回 409。
    """
    if not _m().account_runtime:
        raise HTTPException(404, "v3 环境未启用")
    connection = _m().get_db()
    try:
        environment = connection.execute("SELECT e.* FROM account_environments e WHERE e.environment_id=? "
            "AND (e.account_id IS NULL OR EXISTS(SELECT 1 FROM accounts a "
            "WHERE a.id=e.account_id AND a.deleted_at IS NULL))", (environment_id,)).fetchone()
    finally:
        connection.close()
    if environment is None:
        raise HTTPException(404, "环境不存在")
    row = dict(environment)
    try:
        with ExitStack() as locks:
            for guard in (_m()._oauth_owner_lock(row["name"]), _m()._profile_lock(row["name"]),
                    _m().account_runtime.environment_lock(environment_id)):
                if not guard.acquire(blocking=False):
                    raise RuntimeBusy("账号正在维护，请稍后刷新实测")
                locks.callback(guard.release)
            # 锁前的列表快照可能已被重建替换，采集必须使用锁内当前代次。
            connection = _m().get_db()
            try:
                current = connection.execute("SELECT e.* FROM account_environments e WHERE e.environment_id=? "
                    "AND (e.account_id IS NULL OR EXISTS(SELECT 1 FROM accounts a "
                    "WHERE a.id=e.account_id AND a.deleted_at IS NULL))", (environment_id,)).fetchone()
            finally:
                connection.close()
            if current is None:
                raise HTTPException(404, "环境不存在")
            remote=_m()._remote_environment_result(dict(current),'environment-physical-refresh')
            if remote is None:
                _m().account_runtime.refresh_physical_features(dict(current))
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, "容器暂时不可读取，已保留上次观察") from None
    return {"ok": True}


class ContentCaptureOperation(BaseModel):
    """管理员冻结的账号采集选择与环境版本。"""

    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool
    expected_generation: StrictInt
    expected_revision: StrictStr


def _content_capture_account(environment_id: str) -> tuple[dict, dict]:
    connection = _m().get_db()
    try:
        row = connection.execute('SELECT e.*, a.cc2api_account_id AS gateway_account_id FROM account_environments e JOIN accounts a ON a.id=e.account_id '
            'WHERE e.environment_id=? AND a.deleted_at IS NULL AND a.cc2api_account_id IS NOT NULL '
            'AND (SELECT COUNT(*) FROM accounts b WHERE b.cc2api_account_id=a.cc2api_account_id '
            'AND b.deleted_at IS NULL)=1', (environment_id,)).fetchone()
        account = connection.execute('SELECT * FROM accounts WHERE id=?', (row['account_id'],)).fetchone() if row else None
    finally:
        connection.close()
    if row is None or account is None:
        raise HTTPException(404, '账号没有唯一的 V3 环境绑定')
    return dict(row), dict(account)


def v3_request_native_preparation(environment_id: str) -> dict:
    """显式重试当前环境的原生准备，仅入队。

    :param environment_id: 当前可见环境。
    :return: 后台入队及当前安全准备摘要。
    """
    row, account = _m()._content_capture_account(environment_id)
    if row['state'] not in ('ready', 'stopped'):
        raise HTTPException(409, '环境正在维护，请完成后重试')
    try:
        configuration = _m().cc2api_client._request('GET', f"/admin/runtime/accounts/{account['cc2api_account_id']}/config")
        if configuration.get('request_backend') != 'native293':
            raise HTTPException(409, '请先选择原生运行时')
        return _m().cc2api_client._request('POST', f"/admin/accounts/{account['cc2api_account_id']}/native-preparation?wake=true", {})
    except (ValueError, RuntimeError, RequestException, OSError):
        raise HTTPException(503, '原生准备暂不可用，请稍后重试') from None


def v3_content_capture(environment_id: str) -> dict:
    """只读采集开关及实际配置版本。

    :param environment_id: 唯一环境标识。
    :return: 后续请求的配置与当前生效状态。
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    from agy_environment import capture as agy_capture, lookup_environment
    with _m().account_runtime.environment_lock(environment_id):
        agy = lookup_environment(_m().account_runtime, environment_id)
        if agy:
            try:
                handled, value = _m().agy_placement.control(agy, 'capture-read') if _m().agy_placement else (False, None)
                return value if handled else agy_capture(_m().account_runtime, agy)
            except (ValueError, RuntimeError, OSError):
                raise HTTPException(409, 'AGY 采集配置暂不可读取') from None
    snapshots, _ = _m().account_runtime.native_preparation_snapshots()
    try:
        with _m().account_runtime.environment_lock(environment_id):
            row, _ = _m()._content_capture_account(environment_id)
            remote=_m()._remote_environment_result(row,'environment-capture-settings',{'observation':snapshots.get(row.get('gateway_account_id'))})
            if remote is not None:
                return remote
            return read_content_capture(_m().account_runtime, row, snapshots.get(row.get('gateway_account_id')))
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, '采集配置暂时不可读取，请刷新核对') from None


def v3_set_content_capture(environment_id: str, body: ContentCaptureOperation) -> dict:
    """按原账号锁顺序在空闲维护中应用采集选择。

    :param environment_id: 唯一环境标识。
    :param body: 目标选择及页面冻结版本。
    :return: 实际配置；占用、过期及恢复状态分别说明。
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    from agy_environment import capture as agy_capture, lookup_environment
    with _m().account_runtime.environment_lock(environment_id):
        agy = lookup_environment(_m().account_runtime, environment_id)
        if agy:
            try:
                with _m().UPDATE_GATE.admission('agy-content-capture'):
                    handled, value = _m().agy_placement.control(agy, 'capture-set', body.model_dump()) if _m().agy_placement else (False, None)
                    return value if handled else agy_capture(_m().account_runtime, agy, body.model_dump())
            except (ValueError, RuntimeError) as error:
                raise HTTPException(409, str(error)) from None
    _, original = _m()._content_capture_account(environment_id)
    try:
        with _m().UPDATE_GATE.admission('environment-content-capture'):
            with _m()._oauth_owner_lock(original['name']), _m()._profile_lock(original['name']):
                with _m().account_runtime.environment_lock(environment_id):
                    row, account = _m()._content_capture_account(environment_id)
                    if account['id'] != original['id'] or account['name'] != original['name']:
                        raise ValueError('账号环境归属已变化，请重新读取')
                    remote=_m()._remote_environment_result(row,'environment-capture-set',body.model_dump())
                    if remote is not None:
                        return remote
                    return set_content_capture(_m().account_runtime, row, account, body.enabled,
                        body.expected_generation, body.expected_revision)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, '采集切换尚未完成，请重新读取实际状态') from None


def v3_native_kernel_releases(environment_id: str) -> dict:
    """返回独立内核版本发现入口的退役说明。

    :param environment_id: 历史客户端传入的环境标识。
    :return: HTTP410及平台统一管理说明。
    """
    raise HTTPException(410, '请求内核由平台版本统一管理，请通过系统更新升级或回退平台')


class CriuOperation(ContentCaptureOperation):
    """CRIU账号选择及页面冻结的代次和配置摘要。"""


def v3_criu(environment_id: str) -> dict:
    """只读恢复配置及真实状态。@param environment_id 唯一环境。@return 版本化安全摘要。"""
    if not _m().account_runtime:
        raise HTTPException(404)
    snapshots, _ = _m().account_runtime.native_preparation_snapshots()
    try:
        with _m().account_runtime.environment_lock(environment_id):
            row, _ = _m()._content_capture_account(environment_id)
            remote=_m()._remote_environment_result(row,'environment-criu-settings',{'observation':snapshots.get(row.get('gateway_account_id'))})
            if remote is not None:
                return remote
            return read_criu(_m().account_runtime, row, snapshots.get(row.get('gateway_account_id')))
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, 'CRIU配置暂时不可读取，请刷新核对') from None


def v3_set_criu(environment_id: str, body: CriuOperation) -> dict:
    """沿原维护门禁应用账号恢复选择。@param environment_id 唯一环境。@param body 冻结选择及CAS。@return 重建后实际配置。"""
    if not _m().account_runtime:
        raise HTTPException(404)
    _, original = _m()._content_capture_account(environment_id)
    try:
        with _m().UPDATE_GATE.admission('environment-criu'):
            with _m()._oauth_owner_lock(original['name']), _m()._profile_lock(original['name']):
                with _m().account_runtime.environment_lock(environment_id):
                    row, account = _m()._content_capture_account(environment_id)
                    if account['id'] != original['id'] or account['name'] != original['name']:
                        raise ValueError('账号环境归属已变化，请重新读取')
                    remote=_m()._remote_environment_result(row,'environment-criu-set',body.model_dump())
                    if remote is not None:
                        return remote
                    return set_criu(_m().account_runtime, row, account, body.enabled,
                        body.expected_generation, body.expected_revision)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, 'CRIU切换尚未完成，请重新读取实际状态') from None


class CpuResourceOperation(BaseModel):
    """页面冻结的角色CPU设置与并发前置条件。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_revision: StrictStr
    cpus: dict[Literal['cli', 'sender', 'network'], StrictFloat | StrictInt]


def _remote_environment_result(row: dict, operation: str, body: dict | None = None) -> dict | None:
    """按原人工归属路由管理操作，独立账号和暂停节点保持原管理能力。

    :param row: 已解析的正式账号环境。
    :param operation: 固定Node管理操作。
    :param body: 原公共接口的冻结参数。
    :return: 所属Node结果；本机和原NULL草稿返回None。
    """
    if _m().agy_placement and operation in ('environment-cpu-read', 'environment-cpu-set') and row.get('account_id') is None:
        from agy_environment import lookup_environment
        agy = lookup_environment(_m().account_runtime, row['environment_id'])
        if agy:
            handled, result = _m().agy_placement.control(agy, operation.removeprefix('environment-'), body)
            return result if handled else None
    if (_m().cluster_service and _m().account_runtime and row.get('account_id') is not None
            and _m().cluster_service.store.assignment(row['account_id'])['kind']=='ssh'):
        if operation in ('environment-capture-set','environment-criu-set') and _m().credential_ownership:
            _m().credential_ownership.guard(_m().credential_ownership._account(row['account_id']))
        return RemoteEnvironmentControl(_m().cluster_service,_m().account_runtime,_m().cc2api_client,_m()._quota_identity).call(row,operation,body)
    return None


def _managed_environment(environment_id: str) -> dict:
    """查找仍可管理的工程或平台环境。@param environment_id 原环境标识。@return 当前环境行。"""
    connection = _m().get_db()
    try:
        row = connection.execute("SELECT e.* FROM account_environments e WHERE e.environment_id=? AND e.state<>'retired' "
            "AND (e.account_id IS NULL OR EXISTS(SELECT 1 FROM accounts a WHERE a.id=e.account_id "
            "AND a.deleted_at IS NULL))", (environment_id,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "环境不存在")
    return dict(row)


def v3_cpu_resources(environment_id: str) -> dict:
    """读取固定角色CPU额度，不唤醒环境。

    :param environment_id: 环境标识。
    :return: 当前额度与保存操作所需的版本摘要。
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    try:
        with _m().account_runtime.environment_lock(environment_id):
            row=_m()._managed_environment(environment_id)
            remote=_m()._remote_environment_result(row,'environment-cpu-read')
            if remote is not None:
                return remote
            return read_cpu_resources(_m().account_runtime, row)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, OSError):
        raise HTTPException(503, "CPU资源暂时不可读取，请刷新核对") from None


def v3_set_cpu_resources(environment_id: str, body: CpuResourceOperation) -> dict:
    """在线应用角色CPU配置，并保存重建时使用的策略。

    :param environment_id: 环境标识。
    :param body: 角色额度及冻结版本。
    :return: 校验后的实际CPU额度。
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    try:
        with _m().UPDATE_GATE.admission('environment-cpu'):
            with _m().account_runtime.environment_lock(environment_id):
                row=_m()._managed_environment(environment_id)
                remote=_m()._remote_environment_result(row,'environment-cpu-set',body.model_dump())
                if remote is not None:
                    return remote
                return set_cpu_resources(_m().account_runtime, row,
                    body.expected_generation, body.expected_revision, body.cpus)
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, OSError):
        raise HTTPException(503, "CPU调整暂时未完成，请重新读取实际额度") from None


def v3_native_kernel(environment_id: str) -> dict:
    """返回独立内核操作入口的退役说明。

    :param environment_id: 历史客户端传入的环境标识。
    :return: HTTP410及平台统一管理说明。
    """
    raise HTTPException(410, '请求内核由平台版本统一管理，请通过系统更新升级或回退平台')


class AgyKernelSelection(BaseModel):
    """绑定原环境代次、原选择及目标制品摘要。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_kernel: StrictStr | None
    kernel: StrictStr | None


class AgyKernelPresetSelection(BaseModel):
    """冻结账号编辑页的原环境、原选择、待切版本及目标预设。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_kernel: StrictStr | None
    expected_revision: StrictStr | None
    expected_account_id: StrictInt
    preset: KernelPreset


def _agy_kernel_control(row: dict, action: str, body: dict) -> dict:
    from agy_kernel import kernel_control

    if _m().agy_placement:
        try:
            handled, value = _m().agy_placement.control(row, action, body)
        except (DockerException, RequestException, OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            if action != 'kernel-apply':
                raise
            # SSH 可能在写入配置之后才丢失回执。此时原许可留到节点写入期限结束。
            raise ConnectionError('所属节点的内核切换回执待核对') from error
        if handled:
            return value
    return kernel_control(_m().account_runtime, row, action, body)


async def _agy_kernel_reconcile_loop() -> None:
    """按服务生命周期推进已保存的内核切换。@return 无。"""
    from agy_kernel_selection import reconcile

    def settle():
        with _m().UPDATE_GATE.admission('agy-kernel'):
            reconcile(_m().account_runtime, _m().agy_placement, _m()._agy_kernel_control)

    while True:
        if _m().account_runtime:
            try:
                await _m().asyncio.to_thread(settle)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                # 平台维护或暂时失联时保留待切及原配置。
                pass
        await _m().asyncio.sleep(2)


def _agy_kernel_environment(environment_id: str) -> dict:
    from agy_environment import lookup_environment

    if _m().V3_ENABLED and _m().account_runtime and re.fullmatch(r'[0-9a-f]{32}', environment_id):
        row = lookup_environment(_m().account_runtime, environment_id)
        if row:
            return row
    raise HTTPException(404, '反重力环境不存在')


def v3_agy_kernel_catalog(environment_id: str) -> dict:
    """查询目标环境的候选摘要。@param environment_id 固定环境。@return 当前选择及同环境候选。"""
    from agy_kernel import filter_active_catalog
    from agy_kernel_selection import state

    _m()._agy_kernel_environment(environment_id)
    try:
        with _m().account_runtime.environment_lock(environment_id):
            row = _m()._agy_kernel_environment(environment_id)
            catalog = filter_active_catalog(_m()._agy_kernel_control(row, 'kernel-read', {}))
            return {**catalog, 'selection': state(_m().account_runtime, row, catalog.get('current'))}
    except (DockerException, OSError, ValueError, RuntimeError):
        raise HTTPException(409, '当前环境的内核登记需要核对') from None


def v3_select_agy_kernel(environment_id: str, body: AgyKernelSelection | AgyKernelPresetSelection) -> dict:
    """切换指定反重力环境的请求内核。@param environment_id 固定环境。@param body 冻结选择。@return 新选择。"""
    from agy_kernel import filter_active_catalog, select_kernel
    from agy_kernel_selection import request, state

    _m()._agy_kernel_environment(environment_id)
    try:
        with _m().UPDATE_GATE.admission('agy-kernel'), _m().account_runtime.environment_lock(environment_id):
            row = _m()._agy_kernel_environment(environment_id)
            if isinstance(body, AgyKernelPresetSelection):
                result = request(_m().account_runtime, row, _m().agy_placement, _m()._agy_kernel_control, body.model_dump())
                if result['selection']['error']:
                    raise ValueError(result['selection']['error'])
                return filter_active_catalog(result)
            if state(_m().account_runtime, row, None)['pending']:
                raise ValueError('反重力账号已有待切内核，请在账号编辑页核对')
            return select_kernel(_m().account_runtime, row, _m()._agy_kernel_control, body.model_dump())
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from None
    except (DockerException, RequestException, OSError):
        raise HTTPException(503, '内核切换状态待核对，请刷新当前环境') from None


class AgyToolContinuationSelection(BaseModel):
    """绑定已展示环境代次与策略版本的工具续轮设置。"""

    model_config = ConfigDict(extra='forbid')
    expected_generation: StrictInt
    expected_revision: StrictInt
    mode: Literal['claim', 'history', 'claim_with_history']


def v3_agy_tool_continuation(environment_id: str) -> dict:
    """读取环境续轮设置。@param environment_id 固定逻辑环境。@return 当前策略和可用性。"""
    from agy_tool_continuation import read_policy

    _m()._agy_kernel_environment(environment_id)
    with _m().account_runtime.environment_lock(environment_id):
        catalog = _m().v3_agy_kernel_catalog(environment_id)
        try:
            policy = read_policy(_m().account_runtime.data, environment_id)
        except (OSError, ValueError):
            raise HTTPException(409, '工具续轮策略需要核对') from None
        return {**policy, 'generation': catalog['generation'],
            'supported': catalog.get('tool_continuation_supported') is True}


def v3_select_agy_tool_continuation(environment_id: str, body: AgyToolContinuationSelection) -> dict:
    """保存当前逻辑环境续轮策略。@param environment_id 固定逻辑环境。@param body 已展示范围和新策略。@return 保存后的策略。"""
    from agy_tool_continuation import save_policy

    _m()._agy_kernel_environment(environment_id)
    try:
        with _m().UPDATE_GATE.admission('agy-tool-continuation'), _m().account_runtime.environment_lock(environment_id):
            observed = _m().v3_agy_tool_continuation(environment_id)
            if observed['generation'] != body.expected_generation:
                raise ValueError('环境代次已变化，请刷新后重试')
            policy = save_policy(_m().account_runtime.data, environment_id, body.expected_revision, body.mode,
                supported=observed['supported'])
            return {**observed, **policy}
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except OSError:
        raise HTTPException(503, '工具续轮模式保存失败，请刷新当前环境') from None


def v3_environment_maintenance(environment_id: str, body: dict):
    """空闲维护或对账待确认的重授权，不中断正式运行。

    :param environment_id: 不可变环境 ID
    :param body: 维护操作
    :return: 成功结果；占用或归属异常返回冲突
    """
    if not _m().account_runtime:
        raise HTTPException(404)
    from agy_environment import lookup_environment
    agy = lookup_environment(_m().account_runtime, environment_id)
    if agy:
        try:
            if (type(body.get('expected_generation')) is not int or body['expected_generation'] != agy['generation']
                    or body.get('operation') not in ('stop', 'rebuild', 'reconcile')):
                raise ValueError('AGY维护请求缺少冻结环境代次')
            # 已受理的管理请求或后台恢复沿用原准入，避免平台刚切维护时嵌套申请失败。
            with nullcontext() if _m().UPDATE_GATE.continuing() else _m().UPDATE_GATE.admission('agy-environment-maintenance'):
                if _m().agy_placement:
                    with _m().account_runtime.environment_lock(environment_id):
                        handled, _ = _m().agy_placement.control(agy, body['operation'], body)
                        if handled:
                            return {'ok':True}
                _m().account_runtime.maintenance(environment_id, body.get('operation',''), body.get('expected_generation'))
            return {'ok':True}
        except (ValueError,RuntimeError,OSError):
            raise HTTPException(409,'AGY环境有活动请求或需要对账') from None
    connection = _m().get_db()
    try:
        environment = connection.execute("SELECT COALESCE(a.name,e.name) AS name,e.account_id FROM account_environments e "
            "LEFT JOIN accounts a ON a.id=e.account_id WHERE e.environment_id=? AND e.state<>'retired'", (environment_id,)).fetchone()
    finally:
        connection.close()
    if not environment:
        raise HTTPException(404, "环境不存在")
    try:
        # 对账会镜像已提交凭据，必须与提交/绑定共用 owner → profile → environment 锁顺序。
        with _m()._oauth_owner_lock(environment["name"]):
            ownership = _m().credential_ownership.state(environment['account_id']) if _m().credential_ownership and environment['account_id'] else None
            if (body.get('operation') == 'reconcile' and ownership and ownership['phase'] != 'ready'
                    and ownership['input']['direction'] != 'reauth'):
                _m().credential_ownership.resume(_m().credential_ownership._account(environment['account_id']))
                return {'ok': True}
            if body.get('operation') == 'cancel-credential-return' and _m().credential_ownership:
                _m().credential_ownership.cancel_return(_m().credential_ownership._account(environment['account_id']))
                return {'ok': True}
            with _m()._profile_lock(environment["name"]):
                row=_m()._managed_environment(environment_id)
                remote=_m()._remote_environment_result(row,'environment-maintenance',body)
                if remote is None:
                    _m().account_runtime.maintenance(environment_id, body.get("operation", ""), body.get('expected_generation'))
        # 该方法自行领取 owner 锁；不可在上面的非重入锁内调用。
        if body.get("operation") == "reconcile" and _m().login_manager and remote is None:
            _m().login_manager.cleanup_reconciled(environment_id)
        if body.get('operation') == 'reconcile' and _m().credential_ownership and environment['account_id']:
            with _m()._oauth_owner_lock(environment['name']):
                _m().credential_ownership.close_reauth(environment['account_id'])
    except (ValueError, RuntimeError) as exc:
        if body.get("operation") == "reprofile":
            raise HTTPException(409, str(exc)) from None
        raise HTTPException(409, "环境有活动请求、归属冲突或需进一步对账")
    except ConnectionError:
        raise HTTPException(503, "对账结果尚未确认，请稍后重试") from None
    return {"ok": True}


def register_routes(app: FastAPI) -> None:
    """将本模块全部 FastAPI 路由按原声明顺序注册到共享 ``app`` 实例。

    :param app: 共享 FastAPI 应用实例。
    :return: None。
    """
    app.post("/internal/v3/agy-auth/{action}")(v3_agy_auth)
    app.post("/internal/v3/session")(v3_session_grant)
    app.get("/internal/v3/session/verify")(v3_session_verify)
    app.post("/api/terminal-ticket")(v3_terminal_ticket)
    app.get("/internal/v3/proxy-references")(v3_proxy_references)
    app.get("/internal/v3/node-proxies")(v3_node_proxies)
    app.post("/internal/v3/proxy-sync")(v3_proxy_sync)
    app.post("/internal/v3/quiesce/{account_id}")(v3_quiesce)
    app.post('/internal/v3/agy-capacity/{account_id}')(v3_agy_capacity)
    app.get("/internal/v3/native-captures/{account_id}/{attempt_id}")(v3_native_capture)
    app.post('/internal/v3/agy-ingress/{account_id}/{attempt_id}')(v3_agy_ingress)
    app.post('/internal/v3/agy-environments/{account_id}/prepare-deletion')(prepare_agy_environment_deletion)
    app.post('/internal/v3/agy-environments/{account_id}/retirement')(finish_agy_environment_deletion)
    app.post('/internal/v3/agy-environments/{account_id}')(v3_agy_environment)
    app.get("/internal/v3/transport/{account_id}")(v3_transport)
    app.get("/api/environments")(v3_environments)
    app.post("/api/environments/{environment_id}/physical-features/refresh")(refresh_v3_physical_features)
    app.post('/api/environments/{environment_id}/native-preparation')(v3_request_native_preparation)
    app.get('/api/environments/{environment_id}/content-capture')(v3_content_capture)
    app.post('/api/environments/{environment_id}/content-capture')(v3_set_content_capture)
    app.get('/api/environments/{environment_id}/native-kernel/releases')(v3_native_kernel_releases)
    app.get('/api/environments/{environment_id}/criu')(v3_criu)
    app.post('/api/environments/{environment_id}/criu')(v3_set_criu)
    app.get("/api/environments/{environment_id}/cpu-resources")(v3_cpu_resources)
    app.post("/api/environments/{environment_id}/cpu-resources")(v3_set_cpu_resources)
    app.post("/api/environments/{environment_id}/native-kernel")(v3_native_kernel)
    app.get('/api/environments/{environment_id}/agy-kernel')(v3_agy_kernel_catalog)
    app.post('/api/environments/{environment_id}/agy-kernel')(v3_select_agy_kernel)
    app.get('/api/environments/{environment_id}/agy-tool-continuation')(v3_agy_tool_continuation)
    app.post('/api/environments/{environment_id}/agy-tool-continuation')(v3_select_agy_tool_continuation)
    app.post("/api/environments/{environment_id}/maintenance")(v3_environment_maintenance)
