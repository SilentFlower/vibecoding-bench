"""将统一网关的受限发送器协议流式转接至 SSH Unix 隧道。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from ssl import SSLContext
from subprocess import SubprocessError
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from httpx import (AsyncClient, AsyncHTTPTransport, ConnectError, ReadTimeout,
    RequestError, Timeout, create_ssl_context)
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from cluster_store import ClusterStore
from system_update_gate import UPDATE_GATE
from system_update_rollout import remote_node_environment_rollout, tui_install_node, tui_install_record


_TUI_METHODS = {
    'internal/tui-v2/prepare': 'POST',
    'internal/tui-v2/send': 'POST',
    'internal/tui-v2/repair': 'POST',
    'internal/tui-v2/cancel': 'POST',
}
_METHODS = {'internal/send': 'POST', 'internal/native/status': 'GET', 'internal/native/prepare': 'POST',
    'internal/native/readiness': 'POST', 'internal/native/idle-policy': 'POST',
    'internal/native/prepare-switch': 'POST', 'internal/native/prepare/cancel': 'POST',
    'internal/native/messages': 'POST', 'internal/status': 'GET', **_TUI_METHODS}
_AGY_METHODS = {'internal/agy/prepare': 'POST', 'internal/agy/generate': 'POST',
    'internal/agy/search': 'POST', 'internal/agy/tools': 'POST', 'internal/agy/cancel': 'POST',
    'internal/agy/warm': 'POST', 'internal/status': 'GET'}
_INSTALL_INFERENCE = frozenset(('internal/send', 'internal/native/messages',
    'internal/tui-v2/prepare', 'internal/tui-v2/send', 'internal/tui-v2/repair'))
_CANCEL_PATHS = frozenset(('internal/agy/cancel', 'internal/tui-v2/cancel', 'internal/native/prepare/cancel'))
# 明确的非流式短控制端点（仅内存/本机控制握手，不承载排队预留、长流式生成或进程冷启动预热），允许施加 15s 有界读超时以快速识破黑洞隧道。
_CONTROL_PATHS = frozenset((
    'internal/status', 'internal/native/status', 'internal/native/readiness',
    'internal/native/idle-policy', *_CANCEL_PATHS,
))
_CONTROL_READ_TIMEOUT = 15
# 仅对 ConnectError 与短控制端点 15s ReadTimeout 按 PID 强杀活隧道；
# 不纳入 WriteTimeout（底层 SSH 10s 保活早于 30s 写超时）与 RemoteProtocolError（远端单连接关闭/复位），
# 避免单流异常连坐掐断同环境并发活流；真死链仍由 SSH 退出（pid=None 自动清理）、ConnectError 及控制面 15s 读超时自愈。
_INVALIDATE_ERRORS = (ConnectError, ReadTimeout)
_HOP_HEADERS = {b'connection', b'keep-alive', b'proxy-authenticate', b'proxy-authorization',
    b'te', b'trailer', b'transfer-encoding', b'upgrade', b'host', b'x-v3-relay-token'}


class _NodeResponse(StreamingResponse):
    """将响应发送失败和流迭代结束统一收口到原资源释放函数。"""

    def __init__(self, content, cleanup, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.cleanup()


_BINDING_IDENTITY_FIELDS = frozenset((
    'account_id', 'environment_id', 'generation', 'release_id', 'secret', 'endpoint',
))


def extract_binding_capabilities(binding: dict[str, Any] | None) -> tuple[tuple[str, Any], ...]:
    """提取发送器绑定中除核心身份与路由字段外的受控标量能力位。

    供 node-control 热换窗与远端跨版本滚动期间复用已有绑定时原样回传，
    避免丢失 ``agy_request_backend`` 等 V2 协议能力声明。

    :param binding: 经远端节点核验返回的发送器绑定字典。
    :return: 按键排序的不可变 ``(key, value)`` 元组。
    """
    if not isinstance(binding, dict):
        return ()
    return tuple(
        (key, value)
        for key, value in sorted(binding.items())
        if key not in _BINDING_IDENTITY_FIELDS
        and isinstance(key, str)
        and isinstance(value, (str, int, bool))
    )


@dataclass(frozen=True)
class NodeTransport:
    """一条中央已核对的账号节点发送通道。

    :param node_id: 中央节点 ID。
    :param node_key: 节点稳定身份。
    :param account_id: 编排账号 ID。
    :param environment_id: 原固定环境身份。
    :param assignment_revision: 人工分配版本。
    :param generation: 实际 sender 代次。
    :param socket_path: 受保护 SSH 隧道 socket。
    :param secret: 仅供网关与 sender 使用的私有认证。
    :param agy: 是否为 AGY 通道。
    :param gateway_account_id: 对应网关账号 ID。
    :param release_id: 已核验的账号运行发行标识。
    :param binding_capabilities: 已核验的协议能力位键值对（如 ``agy_request_backend`` 与 ``agy_*_protocol``）。
    :param reusable: 是否允许热换窗/跨版本快路径复用缓存能力；置 False 时仍保留 ``authorize`` 供在途热续轮使用。
    """

    node_id: int
    node_key: str
    account_id: int
    environment_id: str
    assignment_revision: int
    generation: int
    socket_path: Path
    secret: str = field(repr=False)
    agy: bool = False
    gateway_account_id: int | None = None
    release_id: str | None = None
    binding_capabilities: tuple[tuple[str, Any], ...] = ()
    reusable: bool = True

    def project_binding(self, endpoint: str, *, account_id: int | None = None) -> dict[str, Any]:
        """投影供网关消费的完整发送器绑定，保留已核验能力位且不覆盖权威身份与路由字段。

        :param endpoint: 中央编排中继目标 URL。
        :param account_id: 可选覆盖的网关账号 ID。
        :return: 完整绑定字典。
        """
        resolved_account_id = account_id if account_id is not None else (
            self.gateway_account_id if self.gateway_account_id is not None else self.account_id
        )
        return {
            **dict(self.binding_capabilities),
            'account_id': resolved_account_id,
            'environment_id': self.environment_id,
            'generation': self.generation,
            'release_id': self.release_id,
            'secret': self.secret,
            'endpoint': endpoint,
        }


class NodeTransports:
    """登记和核对私有传输，活动计数覆盖实际响应流。

    :param store: 中央节点与账号归属存储。
    :param connection: 可选的 SSH 节点连接查找回调。
    """

    def __init__(self, store: ClusterStore, *, connection: Callable[[int], Any] | None = None,
                 account_admitted: Callable[..., bool] | None = None) -> None:
        """初始化传输登记。:param store: 中央存储。:param connection: 节点连接查找回调。
        :param account_admitted: 可选单账号准入核验回调（支持节点部分恢复时已恢复账号提前接单）。:return: None。"""
        self.store, self.lock = store, threading.RLock()
        self.connection = connection
        self.account_admitted = account_admitted
        self.entries: dict[tuple[str, str, int], NodeTransport] = {}
        self.active: dict[int, int] = {}
        self.account_active: dict[tuple[bool, int], int] = {}
        self.inference: dict[Callable[[], None], NodeTransport] = {}

    def register(self, entry: NodeTransport) -> None:
        """登记本次已核对通道，拒绝较旧 sender 覆盖。

        :param entry: 内部验证后的发送通道。
        :return: None。
        """
        key = entry.node_key, entry.environment_id, entry.assignment_revision
        if len(entry.secret) < 32:
            raise ValueError('节点发送器认证无效')
        with self.lock:
            existing = self.entries.get(key)
            if existing and existing.generation > entry.generation:
                raise ValueError('节点发送器回执已过期')
            self.entries[key] = entry

    def mark_stale(self, node_key: str, environment_id: str, revision: int) -> None:
        """将单个环境的绑定缓存标记为不可快路径复用，同时保留中继授权供在途热工具轮与取消请求使用。

        用于双监督器免排空换核或远端变更回执丢失场景：下一次前台准备会重新经远端刷新能力位，
        而原热工具轮持有的冻结通道调用 `/internal/agy/tools` 或 `/internal/agy/cancel` 仍可正常鉴权。
        :param node_key: 节点稳定身份。
        :param environment_id: 固定环境身份。
        :param revision: 分配版本。
        :return: None。
        """
        key = (node_key, environment_id, revision)
        with self.lock:
            existing = self.entries.get(key)
            if existing is not None and existing.reusable:
                self.entries[key] = replace(existing, reusable=False)

    def drop(self, node_key: str, environment_id: str, revision: int) -> None:
        """定向摘除已确认停机环境的发送器绑定缓存，保留其他环境的活跃流计数与 SSH 隧道。

        :param node_key: 节点稳定身份。
        :param environment_id: 固定环境身份。
        :param revision: 分配版本。
        :return: None。
        """
        with self.lock:
            self.entries.pop((node_key, environment_id, revision), None)

    def authorize(self, node_key: str, environment_id: str, revision: int, authorization: str, *, path: str = '') -> NodeTransport:
        """按当前权威归属与私有认证核对通道。

        :param node_key: URL 中的节点身份。
        :param environment_id: URL 中的环境身份。
        :param revision: 分配版本。
        :param authorization: 原 sender 认证头。
        :param path: 本次经白名单核对的内部操作。
        :return: 可用于本次转发的冻结通道。
        """
        with self.lock:
            entry = self.entries.get((node_key, environment_id, revision))
        if entry is None or not secrets.compare_digest(authorization, 'Bearer ' + entry.secret):
            raise ValueError('节点传输认证或运行绑定无效')
        assignment = self.store.agy_assignment(entry.account_id) if entry.agy else self.store.assignment(entry.account_id)
        if entry.agy:
            draining = assignment['phase'] != 'ready' and self.store.agy_draining(entry.account_id, revision)
        else:
            draining = (assignment['phase'] in ('maintenance', 'reconcile')
                and (path in _TUI_METHODS or path == 'internal/status')
                and self.store.cc_draining(entry.account_id, revision))
        if (assignment['node_id'] != entry.node_id or assignment['node_key'] != node_key
                or assignment['revision'] != revision
                or not draining and (assignment['phase'] != 'ready' or not assignment['enabled'])):
            raise ValueError('账号节点归属已变化或正在维护')
        connection = self.store.database()
        try:
            if entry.agy:
                row = connection.execute('SELECT p.gateway_account_id AS account_id,e.generation FROM account_environments e '
                    'JOIN platform_api_environments p ON p.environment_id=e.environment_id '
                    'WHERE e.environment_id=? AND e.account_id IS NULL', (environment_id,)).fetchone()
            else:
                row = connection.execute('SELECT account_id,generation FROM account_environments WHERE environment_id=?',
                    (environment_id,)).fetchone()
            if row is None or row['account_id'] != entry.account_id or row['generation'] != entry.generation:
                raise ValueError('账号环境代次已变化')
        finally:
            connection.close()
        return entry

    def existing_cc(self, node_key: str, environment_id: str, revision: int, generation: int, gateway_id: int) -> NodeTransport | None:
        """查找当前受信 CC 绑定，启用 SSH 检查时要求隧道存活。

        :param node_key: 节点身份。
        :param environment_id: 固定环境身份。
        :param revision: 分配版本。
        :param generation: 环境代次。
        :param gateway_id: 固定网关账号。
        :return: 已登记 sender 或 None。
        """
        with self.store.lock:
            with self.lock:
                entry = self.entries.get((node_key, environment_id, revision))
            if (entry is None or entry.agy or not entry.reusable or entry.gateway_account_id != gateway_id
                    or entry.generation != generation or not entry.release_id):
                return None
            entry = self.authorize(node_key, environment_id, revision, 'Bearer ' + entry.secret, path='internal/status')
        if self.connection is not None and not self.connection(entry.node_id).tunnel_alive(entry.environment_id):
            return None
        return entry

    def existing_agy(self, node_key: str, environment_id: str, revision: int, generation: int,
                     gateway_id: int) -> NodeTransport | None:
        """读取仍有效的远端 AGY 传输登记，供 node-control 热换窗直接复用运行中隧道。
        @param node_key 节点键。@param environment_id 环境 ID。@param revision 分配版本。
        @param generation 环境代次。@param gateway_id 网关账号 ID。@return 存活绑定或 None。
        """
        with self.store.lock:
            with self.lock:
                entry = self.entries.get((node_key, environment_id, revision))
            if (entry is None or not entry.agy or not entry.reusable or entry.account_id != gateway_id
                    or entry.generation != generation or not entry.release_id):
                return None
            entry = self.authorize(node_key, environment_id, revision, 'Bearer ' + entry.secret, path='internal/status')
        if self.connection is not None and not self.connection(entry.node_id).tunnel_alive(entry.environment_id):
            return None
        return entry

    def acquire(self, node_key: str, environment_id: str, revision: int, authorization: str, *,
                path: str = '', cancel: Callable[[], None] | None = None) -> NodeTransport:
        """与迁移关闭准入共用短锁，原子核对绑定并计入实际流。

        :param node_key: 冻结节点。
        :param environment_id: 固定环境。
        :param revision: 分配版本。
        :param authorization: 原发送器认证。
        :param path: 本次经白名单核对的内部操作。
        :param cancel: 受管推理的原任务取消回调。
        :return: 已登记活动的冻结通道，调用方必须用 end 释放。
        """
        with self.store.lock:
            entry = self.authorize(node_key, environment_id, revision, authorization, path=path)
            inference = not entry.agy and path in _INSTALL_INFERENCE
            if inference and os.environ.get('V3_UPDATE_GATE_DIR'):
                control = os.environ.get('V3_RELEASE')
                account = os.environ.get('V3_ACCOUNT_RELEASE') or control
                node = self.store.get(entry.node_id)
                prepared = json.loads(node.get('preparation_json') or '{}')
                # 复用账号镜像时，节点也会实际停止旧角色并核对后启动；部分恢复与跨版本预热/滚动放行账号允许接单。
                node_ready = prepared.get('state') == 'prepared' and prepared.get('release') == control
                account_ready = (
                    not node_ready
                    and self.account_admitted is not None
                    and self.account_admitted(
                        node,
                        kind='claude',
                        account_id=entry.account_id,
                        environment_id=entry.environment_id,
                        target_release=control,
                        account_release=account,
                        check_tui_install=True,
                    )
                )
                remote_env = remote_node_environment_rollout(None, node['node_key'], entry.environment_id)
                allowed_prev = (
                    remote_env.get('release_id')
                    if isinstance(remote_env, dict)
                    and remote_env.get('generation') == entry.generation
                    and remote_env.get('gateway_account_id') == entry.gateway_account_id
                    else None
                )
                release_ok = entry.release_id == account or (
                    allowed_prev is not None and entry.release_id == allowed_prev
                )
                if not release_ok or not (node_ready or account_ready):
                    record = tui_install_record()
                    if record and tui_install_node(record, node):
                        raise ValueError('原节点正在安装系统更新')
            with self.lock:
                if inference and cancel is not None:
                    self.inference[cancel] = entry
                self.active[entry.node_id] = self.active.get(entry.node_id, 0) + 1
                key = entry.agy, entry.account_id
                self.account_active[key] = self.account_active.get(key, 0) + 1
        return entry

    def end(self, entry: NodeTransport, cancel: Callable[[], None] | None = None) -> None:
        """释放实际流及账号计数。@param entry 原通道。@param cancel 同一次流的回调。@return 无。"""
        with self.lock:
            if cancel is not None:
                self.inference.pop(cancel, None)
            for counts, key in ((self.active, entry.node_id), (self.account_active, (entry.agy, entry.account_id))):
                remaining = counts.get(key, 0) - 1
                if remaining > 0:
                    counts[key] = remaining
                else:
                    counts.pop(key, None)

    def cancel_install_inference(self, node_id: int, release: str) -> None:
        """取消经原安装核对的旧节点推理。@param node_id 原节点。@param release 原账号批次。@return 无。"""
        with self.lock:
            callbacks = [cancel for cancel, entry in self.inference.items()
                if entry.node_id == node_id and entry.release_id == release]
            for cancel in callbacks:
                del self.inference[cancel]
        for cancel in callbacks:
            cancel()

    def account_streams(self, account_id: int, *, agy: bool = False) -> int:
        """读取账号仍在传输的实际流数。@param account_id 中央账号。@param agy 网关账号域。@return 实际活动计数。"""
        with self.lock:
            return self.account_active.get((agy, account_id), 0)


def _forward_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    excluded = set(_HOP_HEADERS)
    for name, value in headers:
        if name.lower() == b'connection':
            excluded.update(token.strip().lower() for token in value.split(b','))
    return [(name, value) for name, value in headers if name.lower() not in excluded]


def node_transport_router(registry) -> APIRouter:
    """提供仅接受网关内部认证的流式账号转接。

    :param registry: 当前节点传输登记的回调。
    :return: 受限内部路由。
    """
    router = APIRouter()
    ssl_context: SSLContext | None = None

    @router.api_route('/cluster-transports/v2/{deployment_key}/{node_key}/{environment_id}/{revision}/{path:path}', methods=['GET', 'POST'])
    async def forward(deployment_key: str, node_key: str, environment_id: str, revision: int, path: str, request: Request):
        """核对当前绑定后原样传递发送器请求与响应字节。

        :param deployment_key: 当前部署的固定摘要。
        :param node_key: 节点身份。
        :param environment_id: 环境身份。
        :param revision: 人工分配版本。
        :param path: 精确 sender 路由。
        :param request: 网关内部请求。
        :return: 保留响应状态和原始压缩内容的流式响应。
        """
        nonlocal ssl_context
        deployment = os.environ.get('V3_DEPLOYMENT_ID', '')
        if (not deployment or deployment_key != hashlib.sha256(deployment.encode()).hexdigest()[:12]
                or request.method not in (_METHODS.get(path), _AGY_METHODS.get(path)) or request.url.query):
            raise HTTPException(404, '节点转发路径无效', headers={'x-v3-transport-error': 'before-send'})
        transports = registry()
        if transports is None:
            raise HTTPException(503, '节点传输尚未就绪', headers={'x-v3-transport-error': 'before-send'})
        activity = None
        acquisition = None
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()

        def cancel():
            loop.call_soon_threadsafe(task.cancel)

        try:
            # 取消类控制端点仅终止已在途的上游推理或准备；离线维护排空期间放行透传以避免拖慢收口。
            # 蓝绿槽位排空期（slot-drain 且 phase == 'idle'）仅静止控制面调度，允许只读数据面中继（node-stream:*）
            # 继续服务同槽网关切前与排空中的在途请求（standby 与离线维护 phase != 'idle' 仍严格拦截）。
            if path in _CANCEL_PATHS:
                try:
                    activity = UPDATE_GATE.reserve('node-stream:' + environment_id, allow_slot_drain=True)
                except RuntimeError:
                    activity = None
            else:
                activity = UPDATE_GATE.reserve('node-stream:' + environment_id, allow_slot_drain=True)
            acquisition = asyncio.create_task(asyncio.to_thread(transports.acquire, node_key, environment_id,
                revision, request.headers.get('authorization', ''), path=path, cancel=cancel))
            entry = await asyncio.shield(acquisition)
        except asyncio.CancelledError:
            # 线程内的短事务不会随协程取消；等待其结果后收口，防止留下永久活动计数。
            if acquisition is not None:
                try:
                    acquired = await acquisition
                except Exception:
                    pass
                else:
                    transports.end(acquired, cancel)
            if activity is not None:
                UPDATE_GATE.release_reserved(activity)
            raise
        except Exception:
            if activity is not None:
                UPDATE_GATE.release_reserved(activity)
            raise HTTPException(503, '节点传输绑定已失效或正在维护', headers={'x-v3-transport-error': 'before-send'}) from None
        if (_AGY_METHODS if entry.agy else _METHODS).get(path) != request.method:
            transports.end(entry, cancel)
            UPDATE_GATE.release_reserved(activity)
            raise HTTPException(404, '节点转发路径无效', headers={'x-v3-transport-error': 'before-send'})
        client = None
        upstream = None
        cleanup_task = None
        uploaded = asyncio.Event()

        async def cleanup_resources() -> None:
            try:
                if upstream is not None:
                    await upstream.aclose()
            finally:
                try:
                    if client is not None:
                        await client.aclose()
                finally:
                    transports.end(entry, cancel)
                    UPDATE_GATE.release_reserved(activity)

        async def cleanup() -> None:
            nonlocal cleanup_task
            if cleanup_task is None:
                cleanup_task = asyncio.create_task(cleanup_resources())
            await asyncio.shield(cleanup_task)

        async def body():
            length = 0
            try:
                async for chunk in request.stream():
                    length += len(chunk)
                    if length > 128 * 1024 * 1024:
                        raise HTTPException(413, '节点转发输入超出发送器上限')
                    yield chunk
            finally:
                uploaded.set()

        async def disconnected() -> None:
            # 请求体由唯一读取者消费完之后，才可以监听断连，避免竞争 ASGI receive 丢失正文。
            await uploaded.wait()
            while True:
                message = await request.receive()
                if message['type'] == 'http.disconnect':
                    return

        connection = transports.connection

        def ensure_tunnel_pid(connection: Callable[[int], Any]) -> int | None:
            node = connection(entry.node_id)
            if not node.tunnel_alive(entry.environment_id) and node.ensure_tunnel(entry.environment_id) is None:
                return None
            return node.tunnel_pid(entry.environment_id)

        async def invalidate_tunnel(**kwargs: int | None) -> None:
            if connection is None:
                return
            try:
                await asyncio.to_thread(
                    lambda: connection(entry.node_id).invalidate_tunnel(entry.environment_id, **kwargs))
            except (ValueError, OSError, SubprocessError):
                # 清理失败时保留本次转发的原始结果。
                pass

        sending = watcher = None
        tunnel_pid = None
        try:
            if connection is not None:
                try:
                    tunnel_pid = await asyncio.to_thread(ensure_tunnel_pid, connection)
                except (ValueError, OSError):
                    tunnel_pid = None
                if tunnel_pid is None:
                    raise HTTPException(502, '节点传输通道不可用，请重试',
                        headers={'x-v3-transport-error': 'before-send'})
            # 通过校验后再初始化证书上下文。每条流的连接仍随自己的响应释放。
            if ssl_context is None:
                ssl_context = create_ssl_context()
            # 仅对非流式短控制端点设置 15s 有界读超时；长流式生成/SSE 及长耗时准备端点保持 read=None，避免误断正常请求。
            read_timeout = _CONTROL_READ_TIMEOUT if path in _CONTROL_PATHS else None
            client = AsyncClient(transport=AsyncHTTPTransport(
                uds=str(entry.socket_path), retries=0, verify=ssl_context),
                trust_env=False, follow_redirects=False,
                timeout=Timeout(connect=8, read=read_timeout, write=30, pool=8))
            operation = client.build_request(request.method, 'http://node-sender/' + path,
                headers=_forward_headers(request.scope['headers']), content=body())
            sending = asyncio.create_task(client.send(operation, stream=True))
            watcher = asyncio.create_task(disconnected())
            completed, _ = await asyncio.wait((sending, watcher), return_when=asyncio.FIRST_COMPLETED)
            if sending not in completed:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
                raise HTTPException(499, '调用方已断开')
            upstream = sending.result()
        except RequestError as error:
            logging.getLogger(__name__).warning(
                '节点传输发送中断 node_key=%s environment_id=%s path=%s error_type=%s tunnel_pid=%s',
                node_key, environment_id, path, type(error).__name__, tunnel_pid)
            await cleanup()
            # 仅在本地连 UDS 失败（ConnectError）或短控制端点 15s 读超时（ReadTimeout）时按本次 pid 强杀旧隧道；
            # 单流 RemoteProtocolError / WriteTimeout 传 pid=None，仅在 SSH 进程已退出时清理，避免连坐并发活流。
            await invalidate_tunnel(pid=tunnel_pid if isinstance(error, _INVALIDATE_ERRORS) else None)
            raise HTTPException(502, '节点传输中断，提交结果需要核对',
                headers={'x-v3-transport-error': 'submitted'}) from None
        except ClientDisconnect:
            # 消费请求体流期间调用方先断开并非节点隧道故障，仅收口当前发送任务与资源并返回 499，不失效隧道。
            if sending is not None and not sending.done():
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
            await cleanup()
            raise HTTPException(499, '调用方已断开') from None
        except BaseException:
            if sending is not None:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
            await cleanup()
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        async def response_body():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            except RequestError as error:
                logging.getLogger(__name__).warning(
                    '节点传输响应流中断 node_key=%s environment_id=%s path=%s error_type=%s',
                    node_key, environment_id, path, type(error).__name__)
                if isinstance(error, ReadTimeout):
                    await invalidate_tunnel(pid=tunnel_pid)
                else:
                    await invalidate_tunnel()
            finally:
                await cleanup()

        response = _NodeResponse(response_body(), cleanup, status_code=upstream.status_code)
        response.raw_headers = _forward_headers(upstream.headers.raw)
        return response

    return router
