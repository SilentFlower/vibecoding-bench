"""协调账号整体启停，持久保留最新意图并等待实际工作收尾。"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import ExitStack, nullcontext
from urllib.error import HTTPError

from account_runtime import RuntimeBusy
from system_update_gate import UPDATE_GATE


# 与平台维护的 Retry-After 和账号页刷新周期一致，仅未完成的操作需要唤醒。
_RETRY_SECONDS = 5
_PENDING = ('pending', 'draining', 'reconcile')


def _retryable(error: Exception) -> bool:
    """只重试临时故障，认证拒绝和归属冲突保留人工处理入口。@param error 失败原因。@return 是否自动接续。"""
    if isinstance(error.__cause__, HTTPError):
        return error.__cause__.code in (408, 429) or error.__cause__.code >= 500
    return isinstance(error, (OSError, RuntimeBusy)) or (
        isinstance(error, sqlite3.OperationalError) and getattr(error, 'sqlite_errorcode', None) in (
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


class AccountWorkCoordinator:
    """按账号串行协调网关准入、任务收尾和已有环境的启停。"""

    def __init__(self, database, db_lock, owner_lock, gateway, stop, activity, *, environment=None, gateway_only=False):
        """保存原服务依赖并建立控制锁。

        :param database: 数据库连接工厂。
        :param db_lock: 原写锁。
        :param owner_lock: 身份锁工厂。
        :param gateway: 管理客户端。
        :param stop: 实际停止任务的回调。
        :param activity: 读取实际占用的回调。
        :param environment: 在原请求排空后停机或在放行前准备环境的回调。
        :param gateway_only: 当前入口只控制没有工程绑定的网关账号。
        :return: None。
        """
        self.database, self.db_lock, self.owner_lock = database, db_lock, owner_lock
        self.gateway, self.stop, self.activity = gateway, stop, activity
        self.environment, self.gateway_only = environment, gateway_only
        self._prefix = 'gateway_work_control:' if gateway_only else 'account_work_control:'
        self._locks = {}
        self._locks_guard = threading.Lock()
        self._timers = {}
        self._running = False

    def _lock(self, account_id):
        with self._locks_guard:
            return self._locks.setdefault(account_id, threading.Lock())

    def _read(self, account_id):
        connection = self.database()
        try:
            saved = connection.execute('SELECT value FROM app_settings WHERE key=?', (self._prefix + str(account_id),)).fetchone()
            operation = json.loads(saved['value']) if saved else None
            if self.gateway_only:
                if connection.execute('SELECT 1 FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL',
                        (account_id,)).fetchone():
                    raise ValueError('网关账号已关联工程账号，请刷新状态')
                return {'id': None, 'cc2api_account_id': account_id}, operation
            account = connection.execute('SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL', (account_id,)).fetchone()
            if account is None:
                raise ValueError('账号不存在')
            return dict(account), operation
        finally:
            connection.close()

    def _save(self, account_id, operation, *, enabled=None):
        with self.db_lock:
            connection = self.database()
            try:
                with connection:
                    if enabled is not None and not self.gateway_only:
                        changed = connection.execute('UPDATE accounts SET enabled=? WHERE id=? AND deleted_at IS NULL '
                            'AND cc2api_account_id IS ?', (int(enabled), account_id, operation['gateway_account_id']))
                        if changed.rowcount != 1:
                            raise ValueError('账号关联已变化，请核对原整体控制操作')
                    connection.execute("INSERT INTO app_settings(key,value,updated_at) VALUES(?,?,julianday('now')) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                        (self._prefix + str(account_id), json.dumps(operation)))
            finally:
                connection.close()

    def snapshot(self, account_id: int) -> dict:
        """只读观察控制与真实进度。:param account_id: 账号。:return: 整体状态和占用摘要。"""
        account, operation = self._read(account_id)
        active, gateway, message = None, None, None
        try:
            active = 0 if self.gateway_only else self.activity(account_id)
        except Exception:
            message = '账号执行占用待核对'
        if account.get('cc2api_account_id'):
            try:
                gateway = self.gateway._request('GET', f"/admin/accounts/{account['cc2api_account_id']}/work-control")
            except (ConnectionError, ValueError):
                message = '账号执行占用及网关状态待核对' if message else '网关工作状态待核对'
        enabled = (bool(account['enabled']) if not self.gateway_only
            else bool(gateway['work_enabled']) if gateway else None)
        phase = ('reconcile' if enabled is None else 'enabled' if enabled
            else 'draining' if active or gateway and gateway['admitted_requests'] else 'disabled')
        pending = operation and operation['phase'] in _PENDING
        desired = operation['enabled'] if pending else enabled
        if message or pending:
            phase = 'reconcile'
        if gateway and enabled != gateway['work_enabled']:
            phase, message = 'reconcile', '整体工作状态尚待两端确认'
        if pending and operation['phase'] == 'draining' and not message:
            phase = 'draining'
        if pending and self._running and operation.get('retry', True) and phase != 'draining':
            phase = 'pending'
            message = '环境就绪后自动启用' if desired else '正在自动完成停用'
        return {**(gateway if self.gateway_only and gateway else {}), 'enabled': enabled, 'desired_enabled': desired,
            'phase': phase, 'active_work': active, 'api': gateway, 'operation_id': operation['id'] if operation else None,
            'message': message or ('原工作正在正常收尾' if phase == 'draining' else
                '请核对账号归属、凭据或运行环境' if phase == 'reconcile' else None)}

    def change(self, account_id: int, enabled: bool, *, expected_gateway: int | None = None) -> dict:
        """登记最新目标。@param account_id 账号。@param enabled 目标。
        @param expected_gateway 从网关入口定位时的原绑定。@return 当前进度。
        """
        if type(enabled) is not bool:
            raise ValueError('整体启停必须为布尔值')
        with self._lock(account_id):
            account, _ = self._read(account_id)
            with nullcontext() if self.gateway_only else self.owner_lock(account['name']):
                account, previous = self._read(account_id)
                gateway_id = account.get('cc2api_account_id')
                if expected_gateway is not None and expected_gateway != gateway_id:
                    raise ValueError('账号关联已变化，请刷新状态')
                if previous and previous.get('gateway_account_id', gateway_id) != gateway_id:
                    previous = None
                complete = 'enabled' if enabled else 'disabled'
                same = (self.gateway_only or bool(account['enabled']) == enabled) and (
                    previous['phase'] == complete if previous else enabled)
                if same and gateway_id:
                    same = self.gateway._request('GET', f'/admin/accounts/{gateway_id}/work-control')['work_enabled'] is enabled
                if not same:
                    # 意图和任务门禁在同一事务内落盘。反向操作一定更换编号，旧回调只认原编号。
                    operation = previous if previous and previous['phase'] in _PENDING and previous['enabled'] == enabled else {
                        'id': uuid.uuid4().hex, 'enabled': enabled}
                    if previous and previous['phase'] in _PENDING and previous.get('stop_id'):
                        # 只继承上次已进入环境操作的凭据，反向操作绝不重放尚未开始的停止。
                        operation['stop_id'] = previous['stop_id']
                    operation.update(phase='pending', gateway_account_id=gateway_id, retry=True)
                    self._save(account_id, operation, enabled=False)
            if not same:
                if self._running:
                    # 在返回前先关闭网关准入。重启或丢失响应时仍有同号 pending 可接续。
                    receipt = None
                    if not enabled and gateway_id:
                        try:
                            receipt = self._gateway_change(gateway_id, False)
                        except (OSError, ValueError):
                            # 网关异常也要尽快暂停本地任务，后台用同一目标重读实际结果。
                            pass
                    self._schedule(account_id, operation['id'], 0, receipt)
                else:
                    self._apply(account_id, account, operation)
        return self.snapshot(account_id)

    def _gateway_change(self, gateway_id, enabled, *, observe=False):
        path = f'/admin/accounts/{gateway_id}/work-control'
        gateway = self.gateway._request('GET', path) if observe else self.gateway._request(
            'PUT', path, {'work_enabled': enabled})
        if (gateway.get('work_enabled') is not enabled or type(gateway.get('admitted_requests')) is not int
                or gateway['admitted_requests'] < 0):
            raise ValueError('网关启停回执无效')
        return gateway

    def _apply(self, account_id, account, operation, receipt=None):
        gateway_id = operation['gateway_account_id']
        enabled = operation['enabled']
        try:
            # 先准备已存在的环境，再打开网关。停用沿相反顺序关闭新工作，保留原 API 请求的许可。
            if enabled and self.environment:
                if 'stop_id' not in operation:
                    # 启用若触发部分角色停机重建，会以该编号领用独占许可；先落盘确保反向停用可接续。
                    operation['stop_id'] = operation['id']
                    self._save(account_id, operation)
                self.environment(account, True, operation['stop_id'])
            gateway_error, gateway = None, receipt
            if gateway_id and gateway is None:
                try:
                    # 原门禁已成功关闭后只读收尾数量，避免每次轮询都触发 AGY 的运行配置同步。
                    gateway = self._gateway_change(gateway_id, enabled,
                        observe=not enabled and operation.get('gate_closed', False))
                except (OSError, ValueError) as error:
                    gateway_error = error
            if not enabled and gateway:
                operation['gate_closed'] = True
            if not enabled and not self.gateway_only and not operation.get('tasks_stopped'):
                # 停止任务会获取项目锁，必须在身份锁外执行。等待请求收尾时不重复取消已停止的任务。
                self.stop(account_id)
                operation['tasks_stopped'] = True
            if gateway_error:
                raise gateway_error
            current, _ = self._read(account_id)
            if current.get('cc2api_account_id') != gateway_id:
                raise ValueError('账号关联已变化，请核对原整体控制操作')
            if not enabled and self.environment:
                if gateway and gateway['admitted_requests'] or not self.gateway_only and self.activity(account_id):
                    operation['phase'] = 'draining'
                    self._save(account_id, operation)
                    self._schedule(account_id, operation['id'], _RETRY_SECONDS)
                    return
                if 'stop_id' not in operation:
                    operation['stop_id'] = operation['id']
                    self._save(account_id, operation)
                self.environment(current, False, operation['stop_id'])
            operation['phase'] = 'enabled' if enabled else 'disabled'
            self._save(account_id, operation, enabled=enabled)
        except Exception as error:
            operation.update(phase='reconcile', retry=_retryable(error))
            self._save(account_id, operation)
            raise

    def _schedule(self, account_id, operation_id, delay, receipt=None):
        with self._locks_guard:
            if not self._running:
                return
            previous = self._timers.pop(account_id, None)
            if previous:
                previous.cancel()
            timer = threading.Timer(delay, self._resume, (account_id, operation_id, receipt, delay))
            timer.name = 'account-work-recovery'
            timer.daemon = True
            self._timers[account_id] = timer
            timer.start()

    def _resume(self, account_id, operation_id, receipt=None, delay=None):
        with self._lock(account_id):
            if delay is not None:
                with self._locks_guard:
                    if not self._running or self._timers.get(account_id) is not threading.current_thread():
                        return
            try:
                account, operation = self._read(account_id)
                if not operation or operation['id'] != operation_id or operation['phase'] not in _PENDING:
                    return
                # 扫描和取锁之间可能刚好切换账号或网关。旧操作不能重新登记为新请求。
                if operation.setdefault('gateway_account_id', account.get('cc2api_account_id')) != account.get('cc2api_account_id'):
                    operation.update(phase='reconcile', retry=False)
                    self._save(account_id, operation)
                    return
                with ExitStack() as activity:
                    try:
                        activity.enter_context(UPDATE_GATE.admission('account-work-recovery'))
                    except RuntimeError:
                        self._schedule(account_id, operation_id, _RETRY_SECONDS)
                        return
                    self._apply(account_id, account, operation, receipt)
            except Exception as error:
                if _retryable(error):
                    # 故障时沿节点同步的退避上限避开高频空转；新选择立即替换等待中的重试。
                    wait = _RETRY_SECONDS if isinstance(error, RuntimeBusy) else min(300, max(_RETRY_SECONDS, (delay or 0) * 2))
                    self._schedule(account_id, operation_id, wait)
            finally:
                with self._locks_guard:
                    if self._timers.get(account_id) is threading.current_thread():
                        del self._timers[account_id]

    def recover(self) -> None:
        """仅接续仍属原账号的未完成操作。:return: None。"""
        connection = self.database()
        try:
            rows = connection.execute("SELECT key,value FROM app_settings WHERE key GLOB ?", (self._prefix + '*',)).fetchall()
        finally:
            connection.close()
        for row in rows:
            try:
                operation = json.loads(row['value'])
                account_id = int(row['key'].split(':')[1])
            except (ValueError, TypeError):
                continue
            if (isinstance(operation, dict) and operation.get('phase') in _PENDING
                    and isinstance(operation.get('id'), str) and type(operation.get('enabled')) is bool):
                if self._running:
                    if operation.get('retry', True):
                        self._schedule(account_id, operation['id'], 0)
                else:
                    self._resume(account_id, operation['id'])

    def start(self) -> None:
        """启动持久操作接续，空闲时保持零定时任务。@return 无。"""
        self._running = True
        self.recover()

    def close(self) -> None:
        """取消尚未开始的重试，后续进程按持久进度接续。@return 无。"""
        with self._locks_guard:
            self._running = False
            timers = list(self._timers.values())
            for timer in timers:
                timer.cancel()
            self._timers.clear()
        # 已领取维护许可的动作先交还真实占用，再关闭共享运行时。
        for timer in timers:
            if timer is not threading.current_thread():
                timer.join()
