"""部署级持久维护门禁与实际活动计数，独立于单账号租约。"""
from __future__ import annotations

import os
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from stat import S_ISREG

from system_update_contract import DEPLOYMENT_RE, safe_read, strict_json

ADMISSIONS = ContextVar('v3_update_admissions', default=())
STARTUP_DATABASE_RECORD = 'startup-databases.json'
INGRESS_UPSTREAM_FILE = 'ingress-upstream.json'
CONTROL_HEALTH_TIMEOUT_SECONDS = 180
ORCHESTRATOR_GATEWAY_WAIT_LABEL = 'vibebench.orchestrator-gateway-wait'


def current_slot() -> str | None:
    """读取本实例所属蓝绿槽位（`blue` / `green`）；未配置 `V3_SLOT` 时为单槽兼容模式。

    :return: 规范化槽位名或 None。
    """
    value = os.environ.get('V3_SLOT', '').strip().lower()
    return value if value in ('blue', 'green') else None


def validate_ingress_upstream(value: dict) -> dict:
    """校验只读门禁目录中的持久化活跃槽位记录。

    :param value: 从 `ingress-upstream.json` 读取的 JSON 对象。
    :return: 通过校验的槽位路由记录。
    """
    expected_keys = {
        'schema_version', 'active_slot', 'active_gateway_url',
        'draining_slot', 'draining_gateway_url', 'activation_epoch',
    }
    if (not isinstance(value, dict) or set(value) != expected_keys
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or value['active_slot'] not in ('blue', 'green')
            or not isinstance(value['active_gateway_url'], str)
            or not value['active_gateway_url'].startswith('http://')
            or type(value['activation_epoch']) is not int or value['activation_epoch'] < 0):
        raise ValueError('持久化槽位路由记录无效')
    draining_slot = value['draining_slot']
    draining_url = value['draining_gateway_url']
    if draining_slot is not None and (draining_slot not in ('blue', 'green') or draining_slot == value['active_slot']):
        raise ValueError('排空槽位名称与活跃槽位冲突')
    if draining_url is not None and (not isinstance(draining_url, str) or not draining_url.startswith('http://')):
        raise ValueError('排空槽位网关地址无效')
    return value


def read_ingress_upstream(directory: Path) -> dict | None:
    """从只读门禁目录读取 `ingress-upstream.json`；文件不存在时返回 None。

    :param directory: 门禁目录路径。
    :return: 校验后的槽位路由记录或 None。
    """
    path = directory / INGRESS_UPSTREAM_FILE
    if not path.exists():
        return None
    value = strict_json(safe_read(path, 8192, private=True), 8192)
    return validate_ingress_upstream(value)


def initial_slot_stage(directory: Path | None = None) -> str:
    """按 `V3_SLOT` 与持久化 `ingress-upstream.json` 决定启动初始阶段。

    活跃槽重启自动恢复 `active`，非活跃槽进入零写入 `standby`；单槽部署默认 `active`。
    :param directory: 可选测试门禁目录，默认取 `V3_UPDATE_GATE_DIR`。
    :return: `'standby'` 或 `'active'`。
    """
    my_slot = current_slot()
    if my_slot is None:
        return 'active'
    gate_dir = directory or (Path(os.environ['V3_UPDATE_GATE_DIR']) if os.environ.get('V3_UPDATE_GATE_DIR') else None)
    record = None
    if gate_dir is not None:
        try:
            record = read_ingress_upstream(gate_dir)
        except (OSError, ValueError):
            record = None
    if record is not None:
        return 'active' if record['active_slot'] == my_slot else 'standby'
    return 'active' if my_slot == 'blue' else 'standby'


class NodeImageFetchPaused(RuntimeError):
    """中央维护期间，已准备镜像的节点等待下一次同步。"""


def read_gate(directory: Path, deployment: str) -> dict:
    """读取双方共用的维护记录，损坏或缺失一律拒绝准入。

    :param directory: root 管理并只读挂载的目录。
    :param deployment: 固定部署标识。
    :return: 完整门禁。
    """
    value = strict_json(safe_read(directory / 'admission.json', 8192, private=True), 8192)
    return validate_gate(value, deployment)


def validate_gate(value: dict, deployment: str) -> dict:
    """复用同一维护合同核对已固定读取的记录。

    :param value: 完整有界读取的JSON对象。
    :param deployment: 固定部署身份。
    :return: 核对后的原记录，维护阶段保持原值。
    """
    if (set(value) != {'schema_version', 'deployment', 'operation_id', 'epoch', 'phase', 'target_release', 'revision', 'created_at'}
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or value['deployment'] != deployment or not DEPLOYMENT_RE.fullmatch(deployment)
            or value['phase'] not in ('idle', 'blocked')):
        raise ValueError('部署维护记录无效')
    for key in ('epoch', 'revision'):
        if not isinstance(value[key], str) or str(uuid.UUID(value[key])) != value[key]:
            raise ValueError('部署维护代次无效')
    if value['phase'] == 'blocked':
        if not isinstance(value['operation_id'], str) or str(uuid.UUID(value['operation_id'])) != value['operation_id']:
            raise ValueError('部署维护操作身份无效')
    elif value['operation_id'] is not None or value['target_release'] is not None:
        raise ValueError('空闲维护记录仍有操作归属')
    return value


def frozen_database_identity(path: Path) -> dict | None:
    """读出无待合入日志的主库身份，供停写后的单文件快照核对。

    :param path: 实际数据库路径。
    :return: 文件身份和变更时间。存在日志数据或无法确认时为空。
    """
    try:
        for suffix in ('-wal', '-journal'):
            try:
                log = path.with_name(path.name + suffix).lstat()
            except FileNotFoundError:
                continue
            if not S_ISREG(log.st_mode) or log.st_size:
                return None
        info = path.lstat()
    except OSError:
        return None
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    return {'device': info.st_dev, 'inode': info.st_ino, 'size': info.st_size,
        'modified_ns': info.st_mtime_ns, 'changed_ns': info.st_ctime_ns}


def startup_database_verified(path: Path, database: str) -> bool:
    """打开数据库之前匹配本操作对同一个文件完成的完整性校验。

    :param path: 即将打开的数据库。
    :param database: bench 或 gateway。
    :return: 当前维护操作、控制发行和冻结文件身份均相符时为真。
    """
    configured_directory = os.environ.get('V3_UPDATE_GATE_DIR')
    release = os.environ.get('V3_RELEASE')
    if not configured_directory or not release:
        return False
    directory = Path(configured_directory)
    try:
        gate = read_gate(directory, os.environ.get('V3_DEPLOYMENT_ID', ''))
        if gate['phase'] != 'blocked':
            return False
        record = strict_json(safe_read(directory / STARTUP_DATABASE_RECORD, 8192, private=True), 8192)
        identity = frozen_database_identity(path)
        return (
            identity is not None and record.get('databases', {}).get(database) == identity
            and record.get('binding') == {
                'operation_id': gate['operation_id'], 'epoch': gate['epoch'],
                'target_release': gate['target_release'], 'control_release': release,
            }
        )
    except (AttributeError, OSError, ValueError):
        # 缺少当前文件的证明时，调用方按正常启动完整扫描。
        return False


class DeploymentGate:
    """在准入锁内登记控制活动，让外部写入门禁后的 ACK 有确定边界。"""

    def __init__(self, directory: Path | None = None, deployment: str | None = None) -> None:
        """构造私有计数器。

        :param directory: 测试可指定目录，默认使用部署环境。
        :param deployment: 测试可指定部署身份。
        :return: None。
        """
        self.directory, self.deployment = directory, deployment
        self.lock = threading.RLock()
        self.active = {}
        self.node_image_fetches = set()
        self._slot_stage = 'active'
        self._slot_draining = False
        self._slot_drain_persistent = False
        self._slot_drain_deadline: float | None = None
        self._slot_drain_epoch = 0

    def slot_stage(self) -> str:
        """读取当前槽位运行阶段（`standby` / `serving` / `active`）。:return: 当前阶段。"""
        with self.lock:
            return self._slot_stage

    def set_slot_stage(self, stage: str) -> str:
        """更新当前槽位运行阶段。:param stage: 目标阶段。:return: 更新后的阶段。"""
        if stage not in ('standby', 'serving', 'active'):
            raise ValueError('槽位运行阶段无效')
        with self.lock:
            self._slot_stage = stage
            return self._slot_stage

    def is_slot_draining(self) -> bool:
        """判定本槽位是否处于切流排空态；非持久短租期到期后自动恢复。:return: 是否排空中。"""
        with self.lock:
            if not self._slot_draining:
                return False
            if not self._slot_drain_persistent and self._slot_drain_deadline is not None:
                if time.monotonic() >= self._slot_drain_deadline:
                    self._slot_draining = False
                    self._slot_drain_deadline = None
                    return False
            return True

    def enter_slot_drain(self, drain_hold_ms: int = 4000, *, persistent: bool = False) -> dict:
        """置入本槽位切流排空态：非持久模式携带自愈租期，切流确认后转为持久排空。

        :param drain_hold_ms: 非持久排空的自愈毫秒数（夹逼至 200..30000）。
        :param persistent: 是否已切流确认进入持久排空。
        :return: 当前槽位状态快照。
        """
        clamped = max(200, min(int(drain_hold_ms), 30000))
        with self.lock:
            self._slot_draining = True
            self._slot_drain_persistent = bool(persistent)
            self._slot_drain_epoch += 1
            self._slot_drain_deadline = None if persistent else time.monotonic() + (clamped / 1000.0)
            return self.slot_status()

    def resume_slot(self) -> dict:
        """切前校验失败时撤销排空态并恢复接单与调度。:return: 当前槽位状态快照。"""
        with self.lock:
            self._slot_draining = False
            self._slot_drain_persistent = False
            self._slot_drain_deadline = None
            self._slot_drain_epoch += 1
            return self.slot_status()

    def slot_status(self) -> dict:
        """返回槽位阶段、排空状态与实时活动计数。:return: 槽位状态字典。"""
        with self.lock:
            draining = self.is_slot_draining()
            snap = self.state()
            return {
                'slot': current_slot(),
                'stage': self._slot_stage,
                'draining': draining,
                'persistent': self._slot_drain_persistent if draining else False,
                'active': snap['active'],
                'central_active': snap['central_active'],
                'control_active': snap['control_active'],
                'activities': snap['activities'],
            }

    def state(self) -> dict:
        """在实际准入锁内取得维护状态及在途计数。

        :return: legacy 或持久门禁及进程活动。
        """
        with self.lock:
            path = self.directory or (Path(os.environ['V3_UPDATE_GATE_DIR']) if os.environ.get('V3_UPDATE_GATE_DIR') else None)
            if path is None:
                value = {'phase': 'idle', 'epoch': None, 'enabled': False}
            else:
                try:
                    value = {**read_gate(path, self.deployment or os.environ.get('V3_DEPLOYMENT_ID', '')), 'enabled': True}
                except (ValueError, OSError):
                    value = {'phase': 'reconcile', 'epoch': None, 'enabled': True}
            return {**value, 'active': len(self.active), 'central_active': len(self.active.keys() - self.node_image_fetches),
                'control_active': sum(identifier not in self.node_image_fetches and not source.startswith('job:node-stream:')
                    for identifier, source in self.active.items()),
                'activities': list(self.active.values())}

    @contextmanager
    def node_image_fetch(self, identifier: str | None):
        """节点仅传输制品时释放中央排空占用。:param identifier: 已持久节点安装的活动。:return: 正常返回时可继续节点写入。"""
        if identifier is None:
            yield
            return
        with self.lock:
            if self.state()['phase'] != 'idle':
                raise NodeImageFetchPaused('中央正在切换，节点等待续跑')
            scope = {*ADMISSIONS.get(), identifier}
            if (len(scope) != 2 or not self.active.get(identifier, '').startswith('job:cluster-node-install:')
                    or any(key not in self.active for key in scope)):
                raise RuntimeError('节点制品传输活动归属无效')
            self.node_image_fetches.update(scope)
        try:
            yield
        finally:
            with self.lock:
                self.node_image_fetches.difference_update(scope)
                if self.state()['phase'] != 'idle':
                    # 传输只修改节点镜像缓存。中央关闭后禁止把它转成新的节点写入。
                    raise NodeImageFetchPaused('中央正在切换，节点等待续跑')

    @contextmanager
    def admission(self, source: str):
        """在同一锁内核验门禁并登记实际活动，结束时定向释放。

        :param source: 固定脱敏来源名称。
        :return: 上下文管理器；维护中抛出 RuntimeError。
        """
        identifier = uuid.uuid4().hex
        with self.lock:
            if self._slot_stage == 'standby' or self.is_slot_draining():
                raise RuntimeError('控制面槽位正在切换，暂停新调度')
            if self.state()['phase'] != 'idle':
                raise RuntimeError('平台正在维护，等待本次更新完成')
            self.active[identifier] = source
        token = ADMISSIONS.set((*ADMISSIONS.get(), identifier))
        try:
            yield
        finally:
            ADMISSIONS.reset(token)
            with self.lock:
                self.active.pop(identifier, None)

    def continuing(self) -> bool:
        """核对本调用链是否持有维护前已经登记的活动。

        :return: 原活动仍在本进程登记时为 True。
        """
        with self.lock:
            return any(identifier in self.active for identifier in ADMISSIONS.get())

    def proof(self) -> str | None:
        """读取当前有限调用链仍被登记的私有证明身份。

        :return: 私有活动 ID，或 None。
        """
        with self.lock:
            return next((identifier for identifier in reversed(ADMISSIONS.get()) if identifier in self.active), None)

    def reserve(self, source: str, *, allow_slot_drain: bool = False) -> str | None:
        """登记跨请求的真实作业，结束时由原作业定向释放。

        :param source: 不可复用的原执行来源。
        :param allow_slot_drain: 仅限数据面只读中继（`node-stream:*`）在蓝绿 `slot-drain`
            （`phase == 'idle'` 且非 `standby`）期间继续放行；`standby`、离线维护（`phase != 'idle'`）
            及任意非 `node-stream:` 作业均继续严格拦截。
        :return: 启用底座时的私有活动 ID。
        """
        with self.lock:
            state = self.state()
            data_plane_exempt = allow_slot_drain and source.startswith('node-stream:')
            slot_blocked = self._slot_stage == 'standby' or (self.is_slot_draining() and not data_plane_exempt)
            if not state['enabled']:
                if slot_blocked and not self.continuing():
                    raise RuntimeError('控制面槽位正在切换，新作业等待切换完成')
                return None
            if (state['phase'] != 'idle' or slot_blocked) and not self.continuing():
                raise RuntimeError('平台维护中，新的作业等待更新完成')
            identifier = uuid.uuid4().hex
            self.active[identifier] = 'job:' + source
            return identifier

    def restore_reserved(self, source: str) -> str | None:
        """重启后登记已由持久账本核对的旧作业占用。

        :param source: 已存在作业的固定脱敏来源。
        :return: 旧作业活动标识；此登记不授予维护期新工作许可。
        """
        if not isinstance(source, str) or not 1 <= len(source) <= 256:
            raise ValueError('恢复作业来源无效')
        with self.lock:
            if not self.state()['enabled']:
                return None
            identifier = uuid.uuid4().hex
            self.active[identifier] = 'job:' + source
            return identifier

    def reserve_maintenance(self, source: str, operation_id: str, epoch: str) -> str:
        """为已认证宿主的同一维护操作登记内部节点工作。

        :param source: 固定维护来源。
        :param operation_id: 已认证的原宿主操作。
        :param epoch: 原维护代次。
        :return: 只供原内部工作使用的活动证明。
        """
        with self.lock:
            state = self.state()
            if (state.get('phase') != 'blocked' or state.get('operation_id') != operation_id
                    or state.get('epoch') != epoch):
                raise RuntimeError('节点维护操作或代次已变化')
            identifier = uuid.uuid4().hex
            self.active[identifier] = 'maintenance:' + source
            return identifier

    def release_reserved(self, identifier: str | None) -> None:
        """按真实作业身份定向释放登记。

        :param identifier: 原活动 ID。
        :return: None。
        """
        with self.lock:
            self.active.pop(identifier, None)

    @contextmanager
    def continue_reserved(self, identifier: str):
        """为原登录确认等后续请求派生有限证明，拒绝已撤销的原作业。

        :param identifier: 原作业活动 ID。
        :return: 有限续接上下文。
        """
        with self.lock:
            if identifier not in self.active:
                raise RuntimeError('原作业登记已经失效')
            child = uuid.uuid4().hex
            self.active[child] = 'continuation'
        token = ADMISSIONS.set((*ADMISSIONS.get(), child))
        try:
            yield
        finally:
            ADMISSIONS.reset(token)
            self.release_reserved(child)


UPDATE_GATE = DeploymentGate()


def update_open() -> bool:
    """查询当前业务是否允许新认领。

    :return: 已明确空闲且本槽位非待机/排空时为 True。
    """
    return (UPDATE_GATE.state()['phase'] == 'idle'
            and UPDATE_GATE.slot_stage() != 'standby'
            and not UPDATE_GATE.is_slot_draining())


def background_activity(function):
    """包装后台有限活动，维护期间保留原计划等待下次扫描。

    :param function: 同步后台扫描入口。
    :return: 保持原签名的包装函数。
    """
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            activity = UPDATE_GATE.admission('background:' + function.__qualname__)
            activity.__enter__()
        except RuntimeError:
            return None
        try:
            return function(*args, **kwargs)
        finally:
            activity.__exit__(None, None, None)
    return wrapped


def scheduled_activity(function):
    """让已持久排队的有限任务等待门禁开放，避免维护造成业务失败。

    :param function: Scheduler 的有限执行或单项投放事务；整批等待不持有活动。
    :return: 可随调度器停止事件退出的包装函数。
    """
    @wraps(function)
    def wrapped(self, *args, **kwargs):
        while not self._window_stop.is_set():
            try:
                activity = UPDATE_GATE.admission('scheduler:' + function.__name__)
                activity.__enter__()
                break
            except RuntimeError:
                self._window_stop.wait(0.5)
        else:
            return None
        try:
            return function(self, *args, **kwargs)
        finally:
            activity.__exit__(None, None, None)
    return wrapped
