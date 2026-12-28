"""v3 单账号固定容器、执行句柄和服务间传输登记。"""
from __future__ import annotations

from database_schema import initialize_account_runtime_schema
from cluster_owner_state import pending_owner_transition

import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from socket import SHUT_WR
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit

from docker.errors import DockerException, NotFound
from account_isolation import ISOLATION_VERSION, ROLE_COLUMNS, ROLE_LABELS, create_environment, role_container, tui_host_memory, tui_reservations
from tui_capacity import tui_configured_processes, tui_process_override
from account_update_identity import compatible_account_origin, configured_release, image_origin, role_release
from capture_artifacts import capture_context_json
from run_artifacts import ordinary_run_alias
from cli_telemetry_policy import cli_telemetry_environment
from cli_scratchpad import preserve_cli_scratchpad, remove_scratchpad_volume, restore_cli_scratchpad
from process_metrics import PROCESS_SOURCE, merge_process_metrics, validate_process_metrics
from physical_features import MAX_SNAPSHOT_BYTES, PHYSICAL_FEATURES_PROBE, validate_features
from project_runtime_policy import ProjectRuntimeError, check_python_runtime
from resource_budget import account_limits, default_account_memory, isolated_account_limits
from native_kernel_upgrade import archive_binding_records, migrate_records, migration_context, pending_upgrade, recover_interrupted, reconcile_legacy, validate_records
from native_criu_policy import restore_policy
from native_sender import builtin_config, installed_versions, native_resource_layout, prewarm_account_id, registered_293, sender_config
from native_capture import cleanup_captures
from agy_runtime.capture import cleanup_environment_steps as cleanup_agy_capture_steps
from native_capture_policy import capture_enabled
from runtime_diagnostics import NetworkContextError, network_failure
from runtime_files import atomic_json, atomic_text, directory_fd as _directory_fd
from runtime_names import account_container_prefix
from storage_maintenance import deduplicate_immutable_tree
from cli_preload import (
    CLI_INSTALL_KILL_AFTER_SECONDS,
    CLI_INSTALL_TIMEOUT_SECONDS,
    CLI_PRELOAD_DIRNAME,
    CliVersionPrepareError,
    classify_cli_exit_code,
    preload_cli_on_docker,
    seed_cli_from_preload,
    valid_cli_version,
)
from system_update_gate import UPDATE_GATE, background_activity, update_open
from system_update_contract import safe_read, strict_json
from tui_direct_version import DIRECT_CLI_VERSIONS
from tui_managed_policy import DEFAULT_DIRECT_LABEL, managed_policy, shipped_direct_policy
from system_profile import (MAX_CPUINFO_BYTES, generate_computer_profile, generate_system_profile,
    render_computer_profile, render_system_profile, validate_computer_profile, validate_system_profile,
    verify_computer_profile, verify_system_profile)


NETWORK_INSPECTION_MODES = {"passthrough", "quota", "capture"}
V3_DEFAULT_TIMEZONE = "America/Los_Angeles"
CLI_CONFIG_IDENTITY_SOURCES = {
    "2.1.293": "cli:2.1.293:config.userID",
    "2.1.354": "cli:2.1.354:config.userID",
}
CLI_REQUEST_IDENTITY_SOURCE = "cli:/v1/messages:metadata.user_id.device_id"


def read_cli_identity_at(root: Path, profile_root: Path, version: str) -> dict:
    """在已归属的环境或迁移暂存树中复用同一CLI身份核验合同。

    :param root: 当前账号环境根或操作私有暂存根。
    :param profile_root: 已核对来源的同账号profile目录。
    :param version: 原冻结CLI版本。
    :return: 无凭据的设备、账号与已验证来源；冲突时拒绝。
    """
    identity_file = root / "runtime" / "identity.json"
    has_observation = identity_file.exists() or identity_file.is_symlink()
    try:
        top = _read_json(root / "home" / ".claude.json")
        profile = _read_json(profile_root / ".claude.json")
        observed = _read_json(identity_file) if has_observation else None
    except (OSError, ValueError):
        raise ValueError("CLI 身份配置缺失或损坏，请检查固定环境的登录产物") from None
    if not isinstance(top, dict) or not isinstance(profile, dict):
        raise ValueError("CLI 身份配置格式无效，已阻止同步")
    oauth = top.get("oauthAccount")
    profile_oauth = profile.get("oauthAccount")
    account_uuid = oauth.get("accountUuid") if isinstance(oauth, dict) else None
    if not isinstance(account_uuid, str) or not account_uuid.strip() or not isinstance(profile_oauth, dict) \
            or account_uuid != profile_oauth.get("accountUuid"):
        raise ValueError("CLI 设备身份与当前登录账号归属不一致，已阻止同步")
    if has_observation:
        if not isinstance(observed, dict) or observed.get("conflict") \
                or not isinstance(observed.get("device_id"), str) \
                or not re.fullmatch(r"[a-f0-9]{64}", observed["device_id"]) \
                or observed.get("source") != CLI_REQUEST_IDENTITY_SOURCE:
            raise ValueError("客户端设备身份观察损坏或存在冲突，已阻止同步")
        if observed.get("account_uuid") != account_uuid:
            raise ValueError("观测设备身份与当前登录账号归属不一致，已阻止同步")
    source = CLI_CONFIG_IDENTITY_SOURCES.get(version)
    if source:
        # 此映射已由指定官方版本的隔离请求验证；不能按字段名推定其它版本或 machineID。
        device_id = top.get("userID")
        if not isinstance(device_id, str) or not re.fullmatch(r"[a-f0-9]{64}", device_id):
            raise ValueError("CLI 登录产物缺少有效设备身份，请检查固定 HOME")
        if observed is not None and observed["device_id"] != device_id:
            raise ValueError("本地 CLI 设备身份与历史请求观察冲突，已阻止同步")
        return {"device_id": device_id, "account_uuid": account_uuid, "source": source}
    if observed is not None:
        return {key: observed[key] for key in ("device_id", "account_uuid", "source")}
    raise ValueError("当前 CLI 版本的设备身份来源尚未验证，暂不能同步到 cc2api")


def locale_for_timezone(timezone: str | None) -> str:
    """
    为显式时区选择同地区的可用 locale。

    :param timezone: IANA 时区名；空值使用英语回退
    :return: 账号镜像已生成的 UTF-8 locale
    """
    value = timezone or V3_DEFAULT_TIMEZONE
    if value == "Asia/Tokyo":
        return "ja_JP.UTF-8"
    if value == "Asia/Seoul":
        return "ko_KR.UTF-8"
    if value == "Europe/Berlin":
        return "de_DE.UTF-8"
    if value == "Europe/Paris":
        return "fr_FR.UTF-8"
    if value == "Europe/London":
        return "en_GB.UTF-8"
    return "en_US.UTF-8"


def derive_v3_fingerprint(timezone: str | None = None) -> dict[str, object]:
    """
    生成首次随机且可持久化的 v3 账号画像。

    :param timezone: 账号显式 IANA 时区；空值使用洛杉矶时区
    :return: profile v2 指纹字段
    """
    mac = bytearray(secrets.token_bytes(6))
    # Docker 账号 MAC 使用本地管理单播地址；各字段独立取随机值，不共享 seed。
    mac[0] = (mac[0] | 0x02) & 0xFE
    return {
        "profile_version": 2,
        "hostname": secrets.token_hex(6),
        "machine_id": secrets.token_hex(16),
        "mac": ":".join(f"{value:02x}" for value in mac),
        "tz": timezone or V3_DEFAULT_TIMEZONE,
        "lang": locale_for_timezone(timezone),
    }


def _read_json(path: Path, maximum_bytes: int | None = 16 * 1024 ** 2):
    """读取不跟随链接的JSON配置，业务profile沿实际文件大小读取。

    :param path: 已限定归属的配置文件。
    :param maximum_bytes: 小型协议记录的可选读取预算。
    :return: 已解码配置；读取期间变化继续拒绝。
    """
    if path.name in ('.claude.json', '.credentials.json', 'settings.json'):
        maximum_bytes = None
    directory = _directory_fd(path.parent)
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, 'rb') as source:
            metadata = os.fstat(source.fileno())
            if not S_ISREG(metadata.st_mode) or maximum_bytes is not None and metadata.st_size > maximum_bytes:
                raise ValueError('账号配置文件类型或协议记录大小无效')
            raw = source.read(metadata.st_size + 1)
            current = os.fstat(source.fileno())
            if (len(raw) != metadata.st_size or current.st_size != metadata.st_size
                    or current.st_mtime_ns != metadata.st_mtime_ns or current.st_ctime_ns != metadata.st_ctime_ns):
                raise ValueError('读取期间账号配置发生变化')
            return json.loads(raw)
    finally:
        os.close(directory)


class RuntimeBusy(ValueError):
    """低优先级作业遇到正式工作时顺延，不能记为认证或任务失败。"""


class RuntimeCapacityUnavailable(RuntimeBusy):
    """当前节点的后台启动名额已用满。"""


def active_account_environments(client, deployment: str, node_key: str | None) -> set[str]:
    """统计所属节点实际占用的账号角色。@param client 节点 Docker。@param deployment 部署。@param node_key 远程节点。@return 活动环境身份。"""
    running = client.containers.list(filters={"label": ["vibebench.product=v3", f"vibebench.deployment={deployment}"]})
    return {container.labels.get("vibebench.environment") or container.id for container in running
        if container.labels.get("vibebench.role") in ("account", "account-network", "account-sender")
        and container.labels.get('vibebench.cluster-node') == node_key}


class AccountRuntime:
    """管理每账号的固定逻辑环境和隔离角色；执行结束保留 HOME 与网络。

    :param client: Docker SDK 客户端
    :param data: 调度器本地数据根
    :param host_data: Docker daemon 视角的数据根
    :param database: 返回 SQLite connection 的函数
    :param fingerprint: 首次创建时读取现有环境参数的函数
    :param gateway: 受信任 cc2api 客户端
    """

    def __init__(self, client, data: Path, host_data: Path, database: Callable,
                 fingerprint: Callable, gateway, quota_identity: Callable | None = None,
                 placement: Callable | None = None, locality: Callable | None = None) -> None:
        """初始化固定环境与可选节点准入。

        :param client: Docker 客户端。
        :param data: 本地数据根。
        :param host_data: Docker 宿主数据根。
        :param database: 数据库连接工厂。
        :param fingerprint: 固定身份生成回调。
        :param gateway: 受信网关客户端。
        :param quota_identity: 额度身份校验回调。
        :param placement: 可选的账号节点准入回调。
        :param locality: 可选的环境本机归属判定，用于维护及恢复扫描。
        :return: None。
        """
        self.client, self.data, self.host_data = client, data, host_data
        self.database, self.fingerprint, self.gateway = database, fingerprint, gateway
        self.quota_identity = quota_identity
        self.placement = placement
        self.locality = locality
        self.execution_admission = None
        self.execution_input = None
        self.execution_input_release = None
        self.credential_ownership = None
        self.project_iterations = None
        from project_review_runtime import ProjectReviewRuntime
        self.reviews = ProjectReviewRuntime(self)
        self.deployment = os.environ["V3_DEPLOYMENT_ID"]
        self.node_key = os.environ.get('V3_NODE_KEY') or None
        if self.node_key is not None and not re.fullmatch('[a-f0-9]{32}', self.node_key):
            raise ValueError('账号执行节点身份无效')
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,35}", self.deployment):
            raise ValueError("V3_DEPLOYMENT_ID 格式不合法")
        self.image = os.environ["V3_ACCOUNT_IMAGE"]
        self._cli_artifact_protocol = 0
        self.network = os.environ["V3_NETWORK"]
        self.release_id = os.environ.get("V3_RELEASE", "")
        self.account_release_id = (os.environ.get("V3_ACCOUNT_RELEASE") or self.release_id) if os.environ.get('V3_UPDATE_GATE_DIR') else self.release_id
        self.limit = int(os.environ.get("V3_MAX_ACTIVE_ACCOUNTS", "1"))
        if self.limit < 1:
            raise ValueError("v3 活跃环境预算必须大于零")
        self.cli_limit = int(os.environ.get("PER_ACCOUNT_CONCURRENCY", "2"))
        if self.cli_limit not in (1, 2):
            raise ValueError("v3 每账号 CLI 并发必须为 1 或 2")
        self.lock = threading.RLock()
        self.environment_locks: dict[str, threading.RLock] = {}
        self.credential_locks_guard = threading.Lock()
        self.credential_locks: dict[str, threading.RLock] = {}
        self.capacity_lock = threading.RLock()
        self.rollout_capacity_reservations: set[str] = set()
        self.heartbeat_pool = ThreadPoolExecutor(max_workers=self.limit * self.cli_limit + 1, thread_name_prefix="v3-lease")
        self.jobs: dict[str, dict] = {}
        self._native_notified: dict[int, tuple[str, int]] = {}
        self.stopping = threading.Event()
        self.native_prewarm_account_id = prewarm_account_id(os.environ.get("V3_NATIVE_PREWARM_ACCOUNT_ID", ""))
        self.native_startup = threading.Thread(target=self._prewarm_startup, name="v3-native-startup", daemon=True)
        self.heartbeat = threading.Thread(target=self._heartbeat, daemon=True)
        self.capture_cleanup = threading.Thread(target=self._capture_cleanup, name="v3-capture-cleanup", daemon=True)
        self._capture_cleanup_cursor = None
        self.capture_cleanup_health = {"scanned": 0, "deleted": 0, "failed": 0}
        connection = database()
        try:
            with connection:
                initialize_account_runtime_schema(connection)
        finally:
            connection.close()

    def environment_jobs(self, environment_id: str) -> list[dict]:
        """列出一个环境的全部在途作业，兼容旧单作业登记。

        :param environment_id: 持久环境 ID。
        :return: 该环境当前登记的作业快照。
        """
        with self.lock:
            return [job for key, job in self.jobs.items()
                if key == environment_id or job.get("row", {}).get("environment_id") == environment_id]

    def _owns_job(self, job: dict) -> bool:
        return any(current is job for current in self.jobs.values())

    def _register_job(self, job: dict) -> None:
        environment_id = job["row"]["environment_id"]
        key = environment_id + ":" + job["source"] if job.get("shared_cli") else environment_id
        if key in self.jobs and self.jobs[key] is not job:
            raise RuntimeBusy("该执行来源已经占用账号环境")
        if self.jobs.get(key) is job:
            return
        with UPDATE_GATE.lock:
            if not update_open() and not UPDATE_GATE.continuing():
                raise RuntimeBusy('平台正在维护，新的执行认领等待更新完成')
            job['system_update_admitted'] = True
            job['update_activity_id'] = UPDATE_GATE.reserve(job['source'])
            self.jobs[key] = job

    def _remove_job(self, job: dict) -> None:
        for key, current in list(self.jobs.items()):
            if current is job:
                self.jobs.pop(key)
                UPDATE_GATE.release_reserved(job.get('update_activity_id'))

    def _execution_path(self, job: dict) -> Path:
        root = self._root(job["row"]) / "runtime"
        if job.get("shared_cli"):
            return root / "executions" / (hashlib.sha256(job["source"].encode()).hexdigest() + ".json")
        return root / "execution.json"

    @staticmethod
    def _owned_lease(snapshot: dict, source: str) -> dict | None:
        holders = snapshot.get("holders")
        if isinstance(holders, list):
            if any(not isinstance(holder, dict) for holder in holders):
                raise ValueError("账号门禁返回了损坏的执行列表")
            matches = [holder for holder in holders if holder.get("owner") == source]
            if len(matches) > 1:
                raise ValueError("账号门禁存在重复执行来源")
            return matches[0] if matches else None
        lease = snapshot.get("lease")
        return lease if isinstance(lease, dict) and lease.get("owner") == source else None

    def environment_lock(self, environment_id: str):
        """取得账号级生命周期锁，全局登记锁只用于读取锁映射。

        :param environment_id: 不可变环境 ID
        :return: 可重入的账号锁
        """
        with self.lock:
            return self.environment_locks.setdefault(environment_id, threading.RLock())

    def _account_lock(self, account: dict):
        with self.lock:
            row = self._row(account["name"], account.get("id"), account.get("timezone"))
            draft_path = self.data / "login-drafts" / (row["environment_id"] + ".json")
            if draft_path.exists() and _read_json(draft_path).get("phase") == "deleting":
                raise ValueError("登录草稿正在清理，禁止唤醒或重建")
        return self.environment_lock(row["environment_id"])

    def _credential_lock(self, account_name: str):
        """取得独立的账号凭据发布锁，不进入环境锁或全局作业锁。:param account_name: 持久账号名。:return: 可重入发布锁。"""
        with self.credential_locks_guard:
            return self.credential_locks.setdefault(account_name, threading.RLock())

    def tui_oauth_profile(self, account: dict) -> dict | None:
        """读取当前绑定账号的原生 OAuth 画像。:param account: 已定位的管理账号。
        :return: 仅用于文件凭据的元数据，没有保存过文件时返回空值。
        """
        name = account["name"]
        if name in ("", ".", "..") or Path(name).name != name or account["profile_path"] != f"profiles/{name}":
            raise ValueError("V2 OAuth 画像的账号路径无效")
        try:
            with self._credential_lock(name):
                document = _read_json(self.data / "profiles" / name / ".credentials.json")
        except FileNotFoundError:
            return None
        oauth = document.get("claudeAiOauth") if isinstance(document, dict) else None
        if not isinstance(oauth, dict):
            raise ValueError("V2 OAuth 画像格式无效")
        if "scopes" in oauth and (not isinstance(oauth["scopes"], list)
                                  or any(not isinstance(scope, str) or not scope for scope in oauth["scopes"])):
            raise ValueError("V2 OAuth 画像权限范围无效")
        # 令牌和到期时间以 Gateway 刷新后的同次账号快照为准。
        return {key: value for key, value in oauth.items() if key not in ("accessToken", "refreshToken", "expiresAt")}

    @staticmethod
    def execution_token(container_id: str, source: str) -> str:
        """生成绑定执行来源的句柄，固定容器 ID 不能单独用于清理。

        :param container_id: 固定容器 ID
        :param source: 不可复用的执行来源
        :return: 绑定来源摘要的执行 token
        """
        return container_id + ":" + hashlib.sha256(source.encode()).hexdigest()[:20]

    def _sync_proxy(self, account: dict, configuration: dict) -> None:
        """仅从 cc2api 同步绑定账号代理；保留身份和运行目录。"""
        proxy = configuration["proxy_url"] or ""
        try:
            parsed = urlsplit(proxy)
            if proxy and (parsed.scheme not in ("http", "socks5", "socks5h") or not parsed.hostname
                    or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
                raise ValueError
            fields = {"upstream_proxy_scheme": parsed.scheme or "socks5",
                "upstream_socks5_host": parsed.hostname or "", "upstream_socks5_port": parsed.port or (80 if parsed.scheme == "http" else 1080),
                "upstream_socks5_user": unquote(parsed.username) if parsed.username else "",
                "upstream_socks5_pass": unquote(parsed.password) if parsed.password else ""}
        except ValueError:
            raise ValueError("cc2api 代理配置不支持当前账号网络环境") from None
        if all(account.get(key) == value for key, value in fields.items()):
            return
        connection = self.database()
        try:
            with connection:
                cursor = connection.execute("UPDATE accounts SET " + ",".join(f"{key}=?" for key in fields)
                    + " WHERE id=? AND cc2api_account_id=?", (*fields.values(), account["id"], account["cc2api_account_id"]))
                if cursor.rowcount != 1:
                    raise ValueError("账号绑定已改变，拒绝发布代理配置")
            account.update(fields)
        finally:
            connection.close()

    def _row(self, name: str, account_id=None, timezone: str | None = None) -> dict:
        """
        读取或首次登记固定账号环境。

        :param name: 账号名
        :param account_id: 可选正式账号 ID
        :param timezone: 新环境首次固化的显式时区
        :return: 环境数据库行
        """
        connection = self.database()
        try:
            row = connection.execute("SELECT * FROM account_environments WHERE account_id=? OR name=?",
                                     (account_id, name)).fetchone()
            if account_id is not None and (row is None or row["account_id"] is None) and connection.execute(
                    "SELECT 1 FROM account_environments WHERE state='retired' "
                    "AND json_extract(fingerprint_json,'$.account_deletion.account_id')=? "
                    "AND NOT EXISTS (SELECT 1 FROM accounts WHERE id=? AND name=? AND deleted_at IS NULL)",
                    (account_id, account_id, name)).fetchone():
                raise RuntimeBusy('工程账号已删除')
            if row:
                if account_id is not None and row["account_id"] not in (None, account_id):
                    raise ValueError("环境已绑定其它账号")
                if account_id is not None and row["account_id"] is None:
                    with connection:
                        connection.execute("UPDATE account_environments SET account_id=? WHERE environment_id=?",
                                           (account_id, row["environment_id"]))
                result = dict(row)
                if account_id is not None:
                    result["account_id"] = account_id
                    if result["name"] != name:
                        with connection:
                            connection.execute("UPDATE account_environments SET name=? WHERE environment_id=?", (name, row["environment_id"]))
                        result["name"] = name
                return result
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
                raise ValueError("账号名称不合法")
            environment_id = uuid.uuid4().hex
            fingerprint = self.fingerprint(timezone)
            fingerprint["mem"] = default_account_memory()
            fingerprint["swap"] = os.environ.get("V3_ACCOUNT_SWAP", "0")
            account_limits(fingerprint["mem"], fingerprint["swap"])
            with connection:
                connection.execute("INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,isolation_version) VALUES(?,?,?,?,?)",
                                   (environment_id, name, account_id, json.dumps(fingerprint), 0))
            return {"environment_id": environment_id, "name": name, "account_id": account_id,
                    "fingerprint_json": json.dumps(fingerprint), "generation": 0,
                    "container_id": None, "network_container_id": None, "sender_container_id": None,
                    "isolation_version": 0, "state": "stopped"}
        finally:
            connection.close()

    def _update(self, row: dict, **fields) -> None:
        connection = self.database()
        try:
            with connection:
                connection.execute("UPDATE account_environments SET " + ",".join(f"{key}=?" for key in fields)
                                   + " WHERE environment_id=?", (*fields.values(), row["environment_id"]))
            row.update(fields)
        finally:
            connection.close()

    def _root(self, row: dict) -> Path:
        if not self.owns_environment(row):
            raise RuntimeBusy('该环境的资料位于远程节点，请通过所属节点操作')
        return self.data / "environments" / row["environment_id"]

    def owns_environment(self, row: dict) -> bool:
        """核对本机执行及文件操作的归属，不受接单开关影响。

        :param row: 持久环境行。
        :return: 环境归属本机时为 True，未知归属保持拒绝。
        """
        if self.locality is None:
            return True
        return self.locality(row)

    def _check_node_fence(self, row: dict) -> None:
        if pending_owner_transition(self._root(row)):
            raise RuntimeBusy('该环境凭据交接尚未完成，请继续原操作')
        path = self._root(row) / 'runtime/node-fence.json'
        if path.exists() or path.is_symlink():
            value = _read_json(path)
            if not isinstance(value, dict) or value.get('phase') != 'cancelled':
                raise RuntimeBusy('该环境属于已隔离的迁移源，请核对原迁移操作')

    def prepare_system_profile(self, row: dict, network) -> None:
        """在受控创建窗口保存一次画像，并发布 CLI 专属只读文件。

        :param row: 已持有生命周期锁且尚未创建 CLI 的环境。
        :param network: 同账号实际 Docker 网络角色，用于读取真实 CPU。
        :return: None；坏画像保留，不重新随机。
        """
        if self.environment_jobs(row["environment_id"]):
            raise ValueError("活动执行中不能生成或应用系统画像")
        if row.get("container_id"):
            raise ValueError("已有 CLI 实例不能切换系统画像，请先空闲重建")
        result = network.exec_run(["cat", "/proc/cpuinfo"])
        if result.exit_code or not isinstance(result.output, bytes) or len(result.output) > MAX_CPUINFO_BYTES:
            raise ValueError("无法读取实际 Docker CPU 信息，系统画像未启用")
        try:
            cpuinfo = result.output.decode("utf-8")
        except UnicodeError:
            raise ValueError("系统画像来源损坏") from None
        connection = self.database()
        try:
            # 写事务内重读，防止并发初始化或旧 row 副本覆盖已经发布的随机身份。
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                saved = connection.execute("SELECT fingerprint_json,generation,container_id FROM account_environments"
                    " WHERE environment_id=?", (row["environment_id"],)).fetchone()
                if not saved or saved["container_id"] or saved["generation"] != row["generation"] \
                        or self.environment_jobs(row["environment_id"]):
                    raise ValueError("环境代次或执行状态已改变，禁止切换系统画像")
                fingerprint = json.loads(saved["fingerprint_json"])
                if not isinstance(fingerprint, dict):
                    raise ValueError("系统画像保存记录格式无效")
                if "system_profile" not in fingerprint:
                    fingerprint["system_profile"] = generate_system_profile(cpuinfo)
                profile = validate_system_profile(fingerprint["system_profile"], cpuinfo)
                occupied = set()
                for other in connection.execute("SELECT fingerprint_json FROM account_environments WHERE environment_id<>?",
                        (row["environment_id"],)):
                    try:
                        other_fingerprint = json.loads(other["fingerprint_json"])
                    except ValueError:
                        continue
                    computer = other_fingerprint.get("computer_profile") if isinstance(other_fingerprint, dict) else None
                    dmi = computer.get("dmi") if isinstance(computer, dict) else None
                    if isinstance(dmi, dict) and isinstance(dmi.get("uuid"), str):
                        occupied.add(dmi["uuid"])
                if "computer_profile" not in fingerprint:
                    for _ in range(8):
                        computer = generate_computer_profile(profile)
                        if computer["dmi"]["uuid"] not in occupied:
                            fingerprint["computer_profile"] = computer
                            break
                    else:
                        raise ValueError("计算机画像 UUID 冲突，尚未发布身份")
                computer = validate_computer_profile(fingerprint["computer_profile"], profile)
                if computer["dmi"]["uuid"] in occupied:
                    raise ValueError("已保存计算机画像 UUID 重复，禁止重新随机")
                encoded = json.dumps(fingerprint)
                connection.execute("UPDATE account_environments SET fingerprint_json=? WHERE environment_id=?",
                    (encoded, row["environment_id"]))
            row["fingerprint_json"] = encoded
        finally:
            connection.close()
        directory = self._root(row) / "runtime/system-profile"
        for folder in (directory, directory / "dmi"):
            descriptor = _directory_fd(folder, create=True)
            try:
                os.fchown(descriptor, 0, 0)
                os.fchmod(descriptor, 0o755)
            finally:
                os.close(descriptor)
        files = {**render_system_profile(profile, cpuinfo), **render_computer_profile(computer, profile)}
        for name, content in files.items():
            atomic_text(directory / name, content, 0o444)

    def check_system_profile(self, row: dict, container) -> None:
        """只读确认 CLI 已应用固定画像，不迁移或改写运行配置。

        :param row: 当前环境行。
        :param container: 当前 CLI 角色。
        :return: None；旧容器提示空闲重建，API 角色不受影响。
        """
        try:
            fingerprint = json.loads(row["fingerprint_json"])
            if not isinstance(fingerprint, dict) or "system_profile" not in fingerprint \
                    or "computer_profile" not in fingerprint:
                raise ValueError("CLI 尚无固定系统画像，请空闲重建账号环境")
            verify_system_profile(container, fingerprint["system_profile"])
            verify_computer_profile(container, fingerprint["computer_profile"], fingerprint["system_profile"])
        except ValueError:
            # 只关闭 CLI 门禁，不能为本地画像问题中断健康的独立 API。
            self._update(row, state="cli_reconcile")
            raise

    def _labels(self, row: dict) -> dict:
        labels = {"vibebench.product": "v3", "vibebench.deployment": self.deployment,
            "vibebench.environment": row["environment_id"], "vibebench.role": "account"}
        if self.node_key is not None:
            labels['vibebench.cluster-node'] = self.node_key
        return labels

    def _container(self, row: dict):
        if not self.owns_environment(row):
            raise RuntimeBusy('该环境的容器位于远程节点，请通过所属节点操作')
        if row.get("isolation_version") == ISOLATION_VERSION:
            return role_container(self, row, "cli")
        container = self.client.containers.get(row["container_id"])
        if (container.labels.get('vibebench.cluster-node') != self.node_key
                or any(container.labels.get(key) != value for key, value in self._labels(row).items())):
            raise ValueError("容器部署归属不匹配，拒绝操作")
        return container

    def _network_runtime(self, row: dict) -> Path:
        return self._root(row) / "runtime" / "network" if row.get("isolation_version") == ISOLATION_VERSION else self._root(row) / "runtime"

    def _adopt_sender_evidence(self, row: dict) -> None:
        # 旧布局由 root 追加证据；转换后必须移交现有文件，不能只修改父目录属主。
        directory = _directory_fd(self._root(row) / "flows/api", create=True)
        try:
            os.fchown(directory, 1001, 1001)
            os.fchmod(directory, 0o700)
            for name in ("observations.jsonl", "observations.jsonl.previous"):
                try:
                    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                except FileNotFoundError:
                    continue
                try:
                    metadata = os.fstat(descriptor)
                    if not S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                        raise ValueError("API 证据必须为无硬链接的普通文件")
                    os.fchown(descriptor, 1001, 1001)
                    os.fchmod(descriptor, 0o600)
                finally:
                    os.close(descriptor)
        finally:
            os.close(directory)

    def _cli_runtime(self, row: dict) -> Path:
        return self._root(row) / "runtime" / "cli" if row.get("isolation_version") == ISOLATION_VERSION else self._root(row) / "runtime"

    def _sender_config(self, row: dict) -> Path:
        parent = self._root(row) / "runtime"
        return (parent / "sender" if row.get("isolation_version") == ISOLATION_VERSION else parent) / "sender.json"

    def _applied_native_sender(self, row: dict) -> dict | None:
        """按冻结布局准备 CLI，避免目标 API 预算改变现有角色。

        :param row: 当前账号环境及冻结画像。
        :return: 已生效的原生配置；首次或基础布局返回 None，损坏配置明确拒绝。
        """
        fingerprint = json.loads(row["fingerprint_json"])
        path = self._sender_config(row)
        if path.is_symlink():
            raise ValueError("账号发送器配置来源异常，请先对账")
        if not path.is_file():
            if any(row.get(column) for column in ROLE_COLUMNS.values()) or fingerprint.get("native_sender_memory"):
                raise ValueError("账号发送器配置缺失，请先对账")
            return None
        configuration = _read_json(path)
        if "native" not in configuration and fingerprint.get("native_sender_memory"):
            raise ValueError("账号发送器布局缺失，请先对账")
        native = configuration.get("native")
        if native is None:
            if fingerprint.get("native_sender_memory") != configuration.get("tui_host_memory"):
                raise ValueError("账号发送器布局与冻结预算不符，请先对账")
            return None
        if (not isinstance(native, dict) or type(native.get("memory_mib")) is not int
                or native["memory_mib"] < 0 or type(native.get("max_workers")) is not int
                or native["max_workers"] <= 0 or registered_293(native) is None
                or native.get("work_root") != "/native"):
            raise ValueError("账号原生发送器配置无效，请先对账")
        budget = "unlimited" if native["memory_mib"] == 0 else str(native["memory_mib"]) + "m"
        host_budget = configuration.get('tui_host_memory') or budget
        if fingerprint.get("native_sender_memory") != host_budget:
            raise ValueError("账号原生发送器与冻结预算不符，请先对账")
        isolated_account_limits(fingerprint["mem"], fingerprint.get("swap", "0"), host_budget)
        # 内核选择继续由原生命周期处理，CLI 不将其误判为资源布局变化。
        return native_resource_layout(native)

    def _write_sender_config(self, row: dict, configuration: dict) -> None:
        path = self._sender_config(row)
        atomic_json(path, configuration, 0o640 if row.get("isolation_version") == ISOLATION_VERSION else 0o600)
        if row.get("isolation_version") == ISOLATION_VERSION:
            os.chown(path, 0, 1001, follow_symlinks=False)

    def _wait_network(self, row: dict) -> None:
        network = self._network_container(row)
        deadline = time.monotonic() + 120
        while network.exec_run(["test", "-f", "/run/v3/ready"]).exit_code:
            network.reload()
            if network.status != "running" or time.monotonic() >= deadline:
                raise ValueError("账号隔离网络未就绪，业务请求未启动")
            time.sleep(0.25)

    def _network_container(self, row: dict):
        return role_container(self, row, "network") if row.get("isolation_version") == ISOLATION_VERSION else self._container(row)

    def role_status(self, row: dict) -> dict:
        """只读核对环境角色状态，不唤醒容器或改变生命周期。

        :param row: 持久环境行。
        :return: 各角色的有限状态；不返回配置或服务秘密。
        """
        result = {}
        roles = ROLE_COLUMNS if row.get("isolation_version") == ISOLATION_VERSION else ("cli",)
        for role in roles:
            try:
                if not row.get(ROLE_COLUMNS[role]):
                    result[role] = "未创建"
                    continue
                container = role_container(self, row, role) if row.get("isolation_version") == ISOLATION_VERSION else self._container(row)
                container.reload()
                result[role] = str(container.status)
            except NotFound:
                result[role] = "缺失"
            except ValueError:
                result[role] = "归属或批次不匹配"
            except DockerException:
                result[role] = "状态未知"
        return result

    def refresh_physical_features(self, row: dict) -> None:
        """在已归属的空闲 CLI 中只读采集，不唤醒容器或改变身份。

        :param row: 调用者已持有 owner/profile/environment 锁的环境行。
        :return: None；成功原子保存私有快照，占用或读取失败抛出 ValueError。
        """
        with self.environment_lock(row["environment_id"]):
            with self.lock:
                if self.environment_jobs(row["environment_id"]):
                    raise RuntimeBusy("CLI 正在执行，请在本轮完成后刷新实测")
            container = (role_container(self, row, "cli") if row.get("isolation_version") == ISOLATION_VERSION
                else self._container(row))
            container.reload()
            if container.status != "running":
                raise ValueError("容器未运行，保留上次实测；可在正常启动后刷新")
            # 探针进程有独立截止，Docker SDK 同时沿用已有有限传输超时。
            result = container.exec_run(["timeout", "--signal=KILL", "5", "python3", "-I", "-c", PHYSICAL_FEATURES_PROBE],
                user="1000:1000", workdir="/tmp")
            if result.exit_code or not isinstance(result.output, bytes) or len(result.output) > MAX_SNAPSHOT_BYTES:
                raise ValueError("物理特征采集失败或超时，已保留上次观察")
            try:
                values = validate_features(json.loads(result.output))
            except (ValueError, TypeError):
                raise ValueError("物理特征采集结果无效，已保留上次观察") from None
            atomic_json(self._root(row) / "runtime/physical-features.json", {"schema": 1,
                "environment_id": row["environment_id"], "generation": row["generation"],
                "container_id": container.id, "observed_at": time.time(), "values": values})

    def _stop_environment(self, row: dict, remove: bool = False) -> None:
        """按角色归属停止完整环境，保留持久数据；停止失败不假报成功。

        :param row: 已确认的环境记录。
        :param remove: 是否在停止后移除运行实例。
        :return: None。
        """
        containers = []
        for role in ("cli", "sender", "network") if row.get("isolation_version") == ISOLATION_VERSION else ("cli",):
            if not row.get(ROLE_COLUMNS[role]):
                continue
            try:
                containers.append(role_container(self, row, role, allow_old_release=True)
                    if row.get("isolation_version") == ISOLATION_VERSION else self._container(row))
            except NotFound:
                continue
        if row.get("isolation_version") == ISOLATION_VERSION:
            # Docker 创建成功与 DB 登记之间可能中断；精确标签补收孤儿，不能靠名字猜归属。
            expected = self._labels(row)
            expected.pop("vibebench.role")
            instances = self.client.containers.list(all=True, filters={"label": [
                key + "=" + value for key, value in expected.items()]})
            known = {container.id for container in containers}
            for container in instances:
                if container.labels.get('vibebench.cluster-node') != self.node_key:
                    continue
                if (any(container.labels.get(key) != value for key, value in expected.items())
                        or container.labels.get("vibebench.role") not in {*ROLE_LABELS.values(), 'project-review'}
                        or container.labels.get("vibebench.isolation-version") != str(ISOLATION_VERSION)):
                    raise ValueError("孤立角色归属不匹配，拒绝操作")
                if container.id not in known:
                    containers.append(container)
                    known.add(container.id)
        if row.get("isolation_version") == ISOLATION_VERSION:
            order = {ROLE_LABELS[role]: index for index, role in enumerate(("cli", "sender", "network"))}
            order['project-review'] = -1
            containers.sort(key=lambda current: order[current.labels["vibebench.role"]])
        for container in containers:
            if container.labels.get('vibebench.role') == ROLE_LABELS['cli']:
                preserve_cli_scratchpad(self, row, container)
        for container in containers:
            container.stop(timeout=5)
        if remove:
            for container in containers:
                container.remove()
            remove_scratchpad_volume(self, row)
            self._update(row, container_id=None, sender_container_id=None, network_container_id=None)

    def remove_retired_work_files(self, row: dict) -> None:
        """清除已移除角色的凭据副本和进程检查点。@param row 原环境。@return 无。"""
        root = self._root(row)
        # HOME 里的个人文件和工程另有持久归属。只从已固定的原目录移除已知运行材料。
        for path in (self._sender_config(row), root / 'home/.claude/.credentials.json', root / 'runtime/native-criu'):
            try:
                directory = _directory_fd(path.parent)
            except FileNotFoundError:
                continue
            try:
                if path.name == 'native-criu':
                    shutil.rmtree(path.name, dir_fd=directory)
                else:
                    os.unlink(path.name, dir_fd=directory)
            except FileNotFoundError:
                pass
            finally:
                os.close(directory)

    def ensure(self, account: dict, version: str | None = None, allow_inactive_login: bool = False,
               allow_login_recovery: bool = False, preserve_proxy: bool = False,
               scenario_resources: bool = False, ownership_source: str | None = None,
               require_quota_mount: bool = True, startup_prewarm: bool = False,
               prepare_sender: bool = True, native_migration: bool = False, capacity_reserved: bool = False,
               prepare_tui: bool = False) -> tuple[dict, object]:
        """创建或唤醒固定环境，沿用首次固化参数。

        :param account: bench 账号或登录草稿
        :param version: 可选目标 CLI 版本；发送器准备无需 CLI
        :param allow_inactive_login: 仅显式重授权允许读取非 active OAuth 配置
        :param allow_login_recovery: 仅恢复原登录提交可进入本地保存门禁
        :param preserve_proxy: 指标读取只核对权威代理，不回写账号代理字段
        :param scenario_resources: 提前核验项目串行评审预算，新旧固定容器均保持原限额
        :param ownership_source: 只有原受控登录会话可进入凭据维护阶段
        :param require_quota_mount: 是否要求补齐额度挂载；仅独立 API 传输准备可跳过明确缺失
        :param startup_prewarm: 后台启动只使用空余容量，且不重建现有容器
        :param prepare_sender: API 准备目标发送器；CLI/管理操作只使用已生效布局
        :param native_migration: 仅环境对账在原维护租约中恢复内置布局。
        :param capacity_reserved: 调用方已在生命周期锁内使用 rollout_capacity 保留本账号容量。
        :param prepare_tui: 当前账号页切换或 V2 请求需要实际准备交互 CLI。
        :return: 环境记录与 Docker container
        """
        if self.placement:
            self.placement(account)
        with self._account_lock(account):
            # 等待环境锁期间人工归属可能已切换，取得锁后必须重新核对执行位置。
            if self.placement:
                self.placement(account)
            if self.credential_ownership:
                self.credential_ownership.guard(account, ownership_source)
            row = self._row(account["name"], account.get("id"), account.get("timezone"))
            if 'account_deletion' in json.loads(row['fingerprint_json']):
                raise RuntimeBusy('原工程账号正在删除')
            # 历史画像门禁没有凭据失效证据；只迁移生命周期，不旋转画像或 HOME。
            if row["state"] in ("profile_reauth", "profile_reauth_reconcile"):
                self._update(row, state="reconcile" if row["state"] == "profile_reauth_reconcile" else "stopped")
            image = self.client.images.get(self.image)
            image_labels = image.attrs["Config"].get("Labels") or {}
            if not configured_release(self) or image_labels.get("vibebench.product") != "v3" or image_labels.get("vibebench.role") != "account" or image_labels.get("vibebench.release") != configured_release(self):
                raise ValueError("账号镜像角色或构建批次不匹配")
            self._cli_artifact_protocol = 2 if image_labels.get('vibebench.cli-install-version') == '2' else 0
            gateway_configuration = {}
            if account.get("cc2api_account_id") is not None:
                configuration = self.gateway._request("GET", f"/admin/runtime/accounts/{account['cc2api_account_id']}/config")
                gateway_configuration = configuration
                if configuration["auth_type"] != "oauth" or (configuration["status"] != "active" and not allow_inactive_login):
                    raise ValueError("绑定账号认证类型或状态不可用")
                if preserve_proxy:
                    if self._proxy(account) != configuration["proxy_url"]:
                        raise ValueError("代理配置不一致，请先完成账号配置维护")
                else:
                    self._sync_proxy(account, configuration)
            draft_path = self.data / "login-drafts" / (row["environment_id"] + ".json")
            if draft_path.exists() and _read_json(draft_path).get("phase") == "submitting" and not allow_login_recovery:
                raise ValueError("原登录保存尚未完成，请先继续登录提交")
            root = self._root(row)
            self._check_node_fence(row)
            if (root / "runtime/credential-handoff.json").exists():
                raise ValueError("解绑凭据交接尚未完成，请再次解绑完成交接")
            if native_migration and not migration_context(root, row, account.get('cc2api_account_id')):
                raise ValueError('内置内核迁移上下文已变化')
            if pending_upgrade(root) and not native_migration:
                if startup_prewarm:
                    raise RuntimeBusy("账号内核维护中，跳过后台预启动")
                raise ValueError('历史内核维护待环境对账')
            if account.get('cc2api_account_id') and gateway_configuration.get('request_backend') == 'native293':
                validate_records(root, account['cc2api_account_id'], reconciled=native_migration)
            if self.reviews.serial_state(row):
                # 发送器仍可服务 API；任何 CLI 准备均须等原评审完成资源交接。
                if version is not None:
                    raise RuntimeBusy("等待评审完成并恢复账号 CLI")
                return row, self._container(row)
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            for name in ("home", "projects", "workspaces", "flows", "controls", "ca", "cli", "runtime"):
                (root / name).mkdir(exist_ok=True, mode=0o700)
            for name in ("home", "projects"):
                os.chown(root / name, 1000, 1000, follow_symlinks=False)
            if row["state"] == "reconcile":
                raise ValueError("账号环境需要先对账，拒绝自动放行")
            if row.get("isolation_version") != ISOLATION_VERSION:
                if row["generation"] or row.get("container_id"):
                    raise ValueError("旧账号环境需要先空闲重建以升级 Docker 隔离，身份和 HOME 保留")
                self._update(row, isolation_version=ISOLATION_VERSION)
            if image_labels.get("vibebench.isolation-version") != str(ISOLATION_VERSION):
                raise ValueError("账号镜像不支持当前隔离布局，请使用同批新镜像")
            if (default_account_memory() == 'unlimited' and prepare_sender
                    and gateway_configuration.get('request_backend') == 'native293'
                    and image_labels.get('vibebench.native-runtime') != '293-raw-1'):
                raise ValueError("账号镜像缺少固定 293 原生能力")
            self._apply_unlimited_memory(row, image, startup_prewarm=startup_prewarm)
            fingerprint = json.loads(row["fingerprint_json"])
            native = (sender_config(gateway_configuration, fingerprint["mem"], fingerprint.get("swap", "0"), versions=installed_versions(image_labels))
                if prepare_sender else builtin_config(self._applied_native_sender(row), installed_versions(image_labels)))
            if startup_prewarm and (not native or self.stopping.is_set() or row["state"] not in ("ready", "stopped")):
                raise RuntimeBusy("账号环境当前不接受预启动")
            supports_tui = image_labels.get('vibebench.tui-sender-protocol') == '1'
            tui_transport = tui_reservations(gateway_configuration) if supports_tui else None
            tui_concurrency = gateway_configuration['concurrency'] if tui_transport is not None else None
            tui_processes = (tui_configured_processes(tui_concurrency, tui_process_override())
                             if tui_concurrency is not None else None)
            supports_managed_tui = image_labels.get('vibebench.tui-managed-oauth') == '1'
            tui_budget = (tui_host_memory(root, fingerprint, tui_transport, native,
                                          managed_oauth=supports_managed_tui, processes=tui_processes)
                          if image_labels.get('vibebench.tui-session-host') == '1' and account.get('cc2api_account_id') else None)
            tui_managed_oauth = bool(tui_budget and supports_managed_tui
                                    and not (root / 'runtime/sender/tui-local-provider.json').is_file())
            tui_policy = managed_policy(self.data, account_id=account.get('cc2api_account_id'),
                                        environment_id=row['environment_id'])
            active_oauth = gateway_configuration.get('status') == 'active' and tui_managed_oauth
            release_direct = image_labels.get(DEFAULT_DIRECT_LABEL) == '1'
            if active_oauth and release_direct and tui_policy is None:
                tui_policy = shipped_direct_policy(self.data, account_id=account['cc2api_account_id'],
                                                   environment_id=row['environment_id'])
            if tui_policy and (not tui_managed_oauth or image_labels.get('vibebench.tui-managed-policy') != '1'):
                raise ValueError('Claude 托管策略需要同批正式账号镜像和受管 OAuth sender')
            # 原管理员策略优先。按实际镜像和策略形成能力，账号页持久值决定使用的内核。
            tui_direct = bool(active_oauth and release_direct and tui_policy and tui_policy['managed_order']
                              and tui_policy['direct_hook_sha256']
                              and image_labels.get('vibebench.tui-direct-protocol') == '1')
            account = {**account, "native_sender": native, "native_migration": native_migration,
                       'tui_transport': tui_transport, 'tui_host_memory': tui_budget, 'tui_request_concurrency': tui_concurrency,
                       'tui_managed_oauth': tui_managed_oauth, 'tui_managed_policy': tui_policy, 'tui_direct': tui_direct,
                       'tui_direct_from_release': tui_direct}
            if native and image_labels.get("vibebench.native-runtime") != "293-raw-1":
                raise ValueError("账号镜像缺少固定 293 原生能力")
            configuration = None
            if capacity_reserved and row['environment_id'] not in self.rollout_capacity_reservations:
                raise ValueError('账号更新尚未保留环境容量')
            with nullcontext() if capacity_reserved else self.capacity_lock:
                present = [bool(row.get(column)) for column in ROLE_COLUMNS.values()]
                if any(present) and not all(present):
                    self._update(row, state="reconcile")
                    raise ValueError("账号隔离角色登记不完整，需要先对账")
                if all(present) and os.environ.get('V3_UPDATE_GATE_DIR'):
                    origin = image_origin(self, row)
                    if origin['image_id'] != image.attrs['Id']:
                        originals = [role_container(self, row, role) for role in ROLE_COLUMNS]
                        for current in originals:
                            current.reload()
                        if (startup_prewarm or any(current.status == 'running' for current in originals)
                                or self.environment_jobs(row['environment_id'])):
                            raise ValueError('账号镜像需要由系统更新操作在空闲维护阶段重建')
                        self._stop_environment(row, remove=True)
                        present = [False]
                if all(present):
                    try:
                        containers = {role: role_container(self, row, role) for role in ROLE_COLUMNS}
                        for current in containers.values():
                            current.reload()
                    except NotFound:
                        self._update(row, state="reconcile")
                        raise ValueError("账号隔离角色缺失，需要先对账") from None
                    configuration = _read_json(self._sender_config(row))
                    actual_native = configuration.get("native")
                    if isinstance(actual_native, dict):
                        # 内核选择属于 sender 进程代次；只有部署预算及路径变化才要求重建角色。
                        actual_native = native_resource_layout(actual_native)
                    restore = restore_policy(native, fingerprint, image_labels.get('vibebench.native-criu') == '1',
                                             image_labels=image_labels)
                    running = any(current.status == 'running' for current in containers.values())
                    policy_changed = (configuration.get('tui_managed_policy') != tui_policy
                                      or bool(configuration.get('tui_direct')) != tui_direct
                                      or bool(configuration.get('tui_direct_from_release')) != account['tui_direct_from_release'])
                    if policy_changed and running:
                        raise RuntimeBusy('Claude 托管策略已变更，请先排空并停止当前账号环境')
                    if policy_changed or ((prepare_sender or not running) and (actual_native != native
                            or configuration.get('tui_host_memory') != tui_budget
                            or bool(configuration.get('tui_managed_oauth')) != tui_managed_oauth
                            or bool(configuration.get('native_criu_enabled')) != restore['eligible']
                            or configuration.get("native_capture_dir") != ("/flows/api/cc-prepared" if (native or tui_budget) and capture_enabled(fingerprint) else None))):
                        if startup_prewarm:
                            raise RuntimeBusy("后台预启动跳过需要重建的账号环境")
                        if pending_upgrade(root) or self.environment_jobs(row["environment_id"]) or self._running_sender_active(row):
                            raise ValueError("账号有活动作业，不能调整 sender 布局")
                        self._stop_environment(row, remove=True)
                        present = [False]
                    elif (account.get("id") is not None
                            and not self._network_has_quota_mount(account["id"], containers["network"])
                            and require_quota_mount):
                        self._rebuild_idle_environment(row, containers)
                        row = self._row(account["name"], account["id"])
                        present = [False]
                    elif configuration.get("proxy_source", configuration["proxy_url"]) != self._proxy(account):
                        if startup_prewarm:
                            raise RuntimeBusy("后台预启动跳过需要代理维护的账号环境")
                        if any(current.status == "running" for current in containers.values()) or self.environment_jobs(row["environment_id"]):
                            raise ValueError("代理已改变，请先空闲维护账号环境")
                        self._stop_environment(row, remove=True)
                        present = [False]
                    elif not any(current.status == "running" for current in containers.values()):
                        if not capacity_reserved:
                            self._make_room(row, allow_eviction=not startup_prewarm)
                        generation = int(row["generation"]) + 1
                        configuration["binding"].update(generation=generation, secret=secrets.token_hex(32))
                        self._write_sender_config(row, configuration)
                        (self._network_runtime(row) / "ready").unlink(missing_ok=True)
                        self._update(row, generation=generation, state="starting")
                        try:
                            containers["network"].start()
                            self._wait_network(row)
                            containers["cli"].start()
                            restore_cli_scratchpad(self, row, containers["cli"])
                            containers["sender"].start()
                        except Exception:
                            self._update(row, state="reconcile")
                            self._stop_environment(row)
                            raise
                    elif containers["network"].status != "running" or containers["sender"].status != "running":
                        self._update(row, state="reconcile")
                        raise ValueError("账号公共网络或发送器退出，需要先对账")
                    elif containers["cli"].status != "running":
                        self._update(row, state="cli_reconcile")
                if not any(present):
                    if tui_budget:
                        fingerprint['native_sender_memory'] = tui_budget
                    elif native:
                        fingerprint["native_sender_memory"] = "unlimited" if native["memory_mib"] == 0 else str(native["memory_mib"]) + "m"
                    else:
                        fingerprint.pop("native_sender_memory", None)
                    self._update(row, fingerprint_json=json.dumps(fingerprint))
                    if not capacity_reserved:
                        self._make_room(row, allow_eviction=not startup_prewarm)
                    name = account_container_prefix(self.deployment, node_key=self.node_key) + row['environment_id']
                    create_environment(self, row, account, name, atomic_json)
                    configuration = None
                    if account.get("id") is not None:
                        try:
                            network = role_container(self, row, "network")
                            network.reload()
                            if not self._network_has_quota_mount(account["id"], network):
                                raise ValueError("新账号网络缺少本账号只读额度挂载")
                        except Exception:
                            self._update(row, state="reconcile")
                            raise
                self._wait_network(row)
                container = self._container(row)
                deadline = time.monotonic() + 30
                while True:
                    try:
                        self._sender_active(row)
                        break
                    except (OSError, urllib.error.URLError):
                        sender = role_container(self, row, "sender")
                        sender.reload()
                        if sender.status != "running" or time.monotonic() >= deadline:
                            self._update(row, state="reconcile")
                            raise ValueError("账号发送器尚未就绪") from None
                        time.sleep(0.1)
                if configuration is None:
                    if native and image_labels.get('vibebench.native-platform-managed') == '1':
                        self.verify_native_installations(row, installed_versions(image_labels))
                    configuration = _read_json(self._sender_config(row))
                if row["state"] != "cli_reconcile":
                    self._update(row, state="ready")
                adaptive = bool(native and account.get("cc2api_account_id") == self.native_prewarm_account_id)
                update_adaptive = configuration.get("native_adaptive_prewarm", False) != adaptive
                update_tui = supports_tui and (configuration.get('tui_v2') != tui_transport or
                                               configuration.get('tui_request_concurrency') != tui_concurrency)
                if prepare_sender and (update_adaptive or update_tui):
                    if update_adaptive:
                        configuration["native_adaptive_prewarm"] = adaptive
                    if update_tui:
                        if tui_transport is None:
                            configuration.pop('tui_v2', None)
                            configuration.pop('tui_request_concurrency', None)
                        else:
                            configuration['tui_v2'] = tui_transport
                            configuration['tui_request_concurrency'] = tui_concurrency
                    self._write_sender_config(row, configuration)
        # 只有具备运行额度且已装配同容器 TUI 时，才首次安装其固定版本。
        tui_install = root / 'cli/2.1.293'
        tui_ready = (tui_install / '.ready').is_file()
        if tui_ready and (tui_install / '.v3-cli-install.json').exists():
            tui_ready = bool((tui_install / '.v3-cli-install.json').stat().st_mode & 0o004)
        if tui_budget and not tui_ready and version != '2.1.293':
            self._ensure_version(container, '2.1.293')
        needs_direct_cli = tui_direct and (prepare_tui or gateway_configuration.get('request_backend') == 'tui_v2')
        if needs_direct_cli:
            # 直发环境预装本发行直发版本（2.1.354），与默认基线 2.1.293 共存以保障灰度切换与一键回退。
            for direct_version in DIRECT_CLI_VERSIONS:
                direct_install = root / 'cli' / direct_version
                direct_ready = (direct_install / '.ready').is_file()
                if direct_ready and (direct_install / '.v3-cli-install.json').exists():
                    direct_ready = bool((direct_install / '.v3-cli-install.json').stat().st_mode & 0o004)
                if not direct_ready and version != direct_version:
                    self._ensure_version(container, direct_version)
        # 版本缓存准备不持有环境生命周期锁。
        if version is not None:
            self.check_system_profile(row, container)
            self._ensure_version(container, version)
        if scenario_resources:
            with self.environment_lock(row['environment_id']):
                self.reviews.serial_layout(row,container)
        if native and prepare_sender:
            self._notify_native_preparation(account, row)
        return row, container

    def native_preparation_snapshots(self) -> tuple[dict[int, dict], str | None]:
        """批量读取最近巡检结果，避免列表逐账号阻塞。

        :return: 按网关账号ID索引的快照及本次读取错误。
        """
        try:
            values = self.gateway._request('GET', '/admin/native-preparations', timeout=3)
            if (not isinstance(values, list) or len(values) > 4096 or any(not isinstance(value, dict)
                    or type(value.get('account_id')) is not int or value['account_id'] <= 0 for value in values)):
                return {}, 'read_failed'
            return {value['account_id']: value for value in values}, None
        except (ValueError, OSError, RuntimeError):
            return {}, 'read_failed'

    def native_preparation_summary(self, row: dict, account: dict | None, snapshots: dict[int, dict], read_error: str | None = None) -> dict | None:
        """将巡检快照投影到当前环境，秘密和旧代次证据不进入页面。

        :param row: 当前环境记录
        :param account: bench 账号和网关绑定
        :param snapshots: 本次批量读取的网关快照
        :param read_error: 本次请求的受控读取错误。
        :return: 原生安全状态；legacy 或草稿为空。
        """
        if not account or not account.get('cc2api_account_id'):
            return None
        try:
            configuration = _read_json(self._sender_config(row))
            if not isinstance(configuration, dict):
                return {'state': 'unknown', 'reason': 'capability_unknown'}
            native = configuration.get('native')
            if not native:
                value = snapshots.get(account['cc2api_account_id'], {})
                if value.get('request_backend') != 'native293':
                    return None
                reason = value.get('reason')
                allowed = ('native_sender_budget_missing', 'native_sender_budget_insufficient',
                    'account_memory_insufficient', 'preparation_failed', 'system_maintenance', 'maintenance')
                state = value.get('state')
                return {'state': state if state in ('failed', 'maintenance', 'preparing', 'disabled') else 'unprepared',
                    'reason': reason if reason in allowed else 'backend_pending',
                    'checking': value.get('checking') is True}

            native = registered_293(native)
            if native is None:
                return {'state': 'unknown', 'reason': 'runtime_not_installed'}
        except (OSError, ValueError, TypeError):
            return {'state': 'unknown', 'reason': 'capability_unknown'}
        failure = snapshots.get(account['cc2api_account_id'], {})
        if (failure.get('request_backend') == 'native293' and failure.get('state') == 'failed'
                and failure.get('reason') in ('native_sender_budget_missing', 'native_sender_budget_insufficient', 'account_memory_insufficient')):
            return {'state': 'failed', 'reason': failure['reason'], 'checking': failure.get('checking') is True}
        if row.get('state') == 'stopped':
            return {'state': 'sleeping', 'reason': None}
        if read_error:
            return {'state': 'unknown', 'reason': 'read_failed'}
        if account['cc2api_account_id'] not in snapshots:
            return {'state': 'unknown', 'reason': 'snapshot_missing'}
        value = snapshots.get(account['cc2api_account_id'], {})
        if value.get('source_version', '2.1.293') != '2.1.293':
            return {'state': 'unknown', 'reason': 'binding_unverified'}
        state = value.get('state')
        if state in ('sleeping', 'disabled', 'maintenance'):
            reason = 'system_maintenance' if state == 'maintenance' and value.get('reason') == 'system_maintenance' else state
            return {'state': state, 'reason': reason}
        checking = value.get('checking') is True
        # 首轮检查尚未得到身份；仅提供进度，不能把旧进程投影到当前环境。
        if (not value.get('environment_id') or type(value.get('generation')) is not int
                or isinstance(native, dict) and native.get('kernel_generation') is not None
                and value.get('kernel_generation') is None):
            reason = value.get('reason')
            if reason not in ('check_failed', 'preparation_failed', 'invalidated', 'identity_changed'):
                reason = 'snapshot_pending'
            return {'state': 'unknown', 'reason': reason, 'checking': checking}
        if (value.get('environment_id') != row['environment_id'] or value.get('generation') != row['generation']
                or not isinstance(native, dict) or value.get('kernel_generation') != native.get('kernel_generation')):
            return {'state': 'unknown', 'reason': 'binding_unverified', 'checking': checking}
        checked = value.get('checked_at_ms')
        if type(checked) is not int or not 0 <= time.time() * 1000 - checked <= 45000:
            return {'state': 'unknown', 'reason': 'check_expired', 'checked_at_ms': checked if type(checked) is int else None, 'checking': checking}
        states = {'ready', 'busy', 'preparing', 'unprepared', 'failed', 'unknown'}
        reasons = {'identity_changed', 'worker_unavailable', 'check_expired', 'check_failed', 'preparation_failed', 'invalidated'}
        result = {key: value[key] for key in ('checked_at_ms', 'generation', 'environment_id') if key in value}
        result['state'] = state if state in states else 'unknown'
        result['reason'] = value.get('reason') if value.get('reason') in reasons else None
        result['checking'] = checking
        result['adaptive_prewarm'] = configuration.get('native_adaptive_prewarm') is True
        for key in ('idle_workers', 'live_workers', 'pid'):
            number = value.get(key)
            result[key] = number if type(number) is int and number >= (1 if key == 'pid' else 0) else None
        if result['state'] == 'ready' and (not result['idle_workers'] or not result['pid']):
            return {'state': 'unknown', 'reason': 'check_failed'}
        return result

    def _notify_native_preparation(self, account: dict, row: dict) -> None:
        """环境就绪后只入队通知，避免生命周期锁内等待原生加载。

        :param account: 已完成环境准备的 bench 账号
        :param row: 当前持久环境记录
        :return: None
        """
        account_id = account.get("cc2api_account_id")
        if not account_id or row.get("state") not in ("ready", "cli_reconcile"):
            return
        key = (row["environment_id"], int(row["generation"]))
        with self.lock:
            if self._native_notified.get(int(account_id)) == key:
                return
            self._native_notified[int(account_id)] = key
        try:
            self.gateway._request("POST", f"/admin/accounts/{int(account_id)}/native-preparation", {})
        except Exception:
            # 通知失败允许后续环境准备补偿，业务仍使用原来的惰性池。
            with self.lock:
                if self._native_notified.get(int(account_id)) == key:
                    self._native_notified.pop(int(account_id), None)

    def existing_transport(
        self,
        account: dict,
        *,
        rollout_only: bool = False,
        placement_check=None,
        ownership_source: str | None = None,
    ) -> dict | None:
        """只读取当前运行绑定，保持休眠和停止环境的生命周期。

        :param account: 唯一绑定的 bench 账号
        :param rollout_only: 只采用宿主授权且正在运行的旧发送器。
        :param placement_check: 中央只读入口核对迁移排空中的原分配。
        :param ownership_source: 可选的受限凭据维护来源（仅活跃恢复或原登录租约）。
        :return: 已运行环境的受限绑定；停止或休眠时为空
        """
        placement = placement_check or self.placement
        if placement:
            placement(account)
        connection = self.database()
        try:
            stored = connection.execute("SELECT * FROM account_environments WHERE account_id=?", (account["id"],)).fetchone()
        finally:
            connection.close()
        if stored is None:
            return None
        row = dict(stored)
        with self.environment_lock(row["environment_id"]):
            if placement_check:
                placement_check(account)
            self._check_node_fence(row)
            if row["state"] not in ("ready", "cli_reconcile") or row.get("isolation_version") != ISOLATION_VERSION:
                return None
            if rollout_only and not compatible_account_origin(self, row, account['cc2api_account_id']):
                return None
            if self.credential_ownership:
                self.credential_ownership.guard(account, ownership_source)
            try:
                for role in ("network", "sender"):
                    container = role_container(self, row, role)
                    container.reload()
                    if container.status != "running":
                        return None
            except NotFound:
                return None
            config = _read_json(self._sender_config(row))
            binding = config["binding"]
            if (binding["account_id"] != account["cc2api_account_id"]
                    or binding["environment_id"] != row["environment_id"]
                    or binding["generation"] != row["generation"]
                    or binding.get("release_id") != role_release(self, row)
                    or config.get("proxy_source", config["proxy_url"]) != self._proxy(account)):
                raise ValueError("运行绑定归属或配置不一致")
            if rollout_only:
                current = self.gateway._request('GET', f"/admin/runtime/accounts/{account['cc2api_account_id']}/config")
                if (current['status'] != 'active' or current['auth_type'] != 'oauth'
                        or current['proxy_url'] != self._proxy(account)
                        or bool(config.get('native')) != (current.get('request_backend') == 'native293')):
                    raise ValueError('原账号环境与当前配置不兼容，等待后台更新')
                # 旧实例可能尚未服务过 API，首次绑定仍须沿正常入口同步额度身份。
                identity = self.quota_identity(account) if self.quota_identity else ''
                if config.get('quota_identity') != identity:
                    config['quota_identity'] = identity
                    self._write_sender_config(row, config)
            return binding

    def _network_has_quota_mount(self, account_id: int, network) -> bool:
        """核对实际账号额度挂载，只把明确无挂载视为可补齐缺失。

        :param account_id: 不可变的正式 bench 账号 ID。
        :param network: 已核验归属并刷新过的网络角色容器。
        :return: 本账号专属只读挂载完整时为 True；完全缺失时为 False。
        """
        if type(account_id) is not int or account_id < 1:
            raise ValueError("正式账号 ID 不合法，拒绝核验额度挂载")
        mounts = network.attrs.get("Mounts")
        if not isinstance(mounts, list) or any(not isinstance(mount, dict)
                or not isinstance(mount.get("Destination"), str) for mount in mounts):
            raise ValueError("账号网络挂载信息不可核验，拒绝继续执行")
        quota = [mount for mount in mounts if mount["Destination"] == "/quota-accounts"
            or mount["Destination"].startswith("/quota-accounts/")]
        if not quota:
            return False
        expected = {"Type": "bind", "Source": str(self.host_data / "quota" / str(account_id)),
            "Destination": "/quota-accounts/" + str(account_id), "RW": False}
        if len(quota) != 1 or any(quota[0].get(key) != value for key, value in expected.items()) or quota[0].get("RW") is not False:
            raise ValueError("账号额度挂载的归属、来源或只读属性不符，请核对环境")
        return True

    def _apply_unlimited_memory(self, row: dict, image, *, startup_prewarm: bool) -> None:
        """在原生命周期锁内应用部署无限策略，忙环境保留原限额。

        :param row: 调用者持有环境锁的当前登记；成功时原地更新。
        :param image: 已核验的账号镜像。
        :param startup_prewarm: 后台预启动禁止重建已有环境。
        :return: None；不确定现场沿原对账路径收口。
        """
        fingerprint = json.loads(row['fingerprint_json'])
        if (default_account_memory() != 'unlimited' or fingerprint['mem'] == 'unlimited'
                or startup_prewarm or not update_open() or row['state'] not in ('ready', 'stopped')
                or self.environment_jobs(row['environment_id']) or pending_upgrade(self._root(row))):
            return
        account_limits(fingerprint['mem'], fingerprint.get('swap', '0'))
        present = [bool(row.get(column)) for column in ROLE_COLUMNS.values()]
        if any(present) and not all(present):
            raise ValueError('账号隔离角色登记不完整，需要先对账')
        if all(present) and os.environ.get('V3_UPDATE_GATE_DIR'):
            if image_origin(self, row)['image_id'] != image.attrs['Id']:
                return
        # 先校验原生配置与旧预算，避免用迁移掩盖损坏的实际布局。
        native = self._applied_native_sender(row)
        if native and image.attrs['Config']['Labels'].get('vibebench.native-runtime') != '293-raw-1':
            raise ValueError('账号镜像缺少固定 293 原生能力')
        if all(present):
            if self._running_sender_active(row):
                return
            containers = {role: role_container(self, row, role) for role in ROLE_COLUMNS}
            for current in containers.values():
                current.reload()
            try:
                self._rebuild_idle_environment(row, containers)
            except RuntimeBusy:
                return
            row.update(self._row(row['name'], row['account_id']))
        fingerprint['mem'] = 'unlimited'
        try:
            if native or fingerprint.get('native_sender_memory'):
                configuration = _read_json(self._sender_config(row))
                if native:
                    configuration['native']['memory_mib'] = 0
                if configuration.get('tui_host_memory'):
                    configuration['tui_host_memory'] = 'unlimited'
                self._write_sender_config(row, configuration)
                fingerprint['native_sender_memory'] = 'unlimited'
            self._update(row, fingerprint_json=json.dumps(fingerprint))
        except Exception:
            # 旧角色已排空；配置发布中断后保留对账状态，禁止沿混合预算重建。
            self._update(row, state='reconcile')
            raise

    def _rebuild_idle_environment(self, row: dict, containers: dict) -> None:
        """经原空闲维护门禁应用内存或只读挂载变化。

        :param row: 已持有生命周期锁并核验的布局 2 环境。
        :param containers: 已刷新且归属正确的原三角色容器。
        :return: None；占用或未知执行保留现场，拒绝自动重建。
        """
        if self.environment_jobs(row["environment_id"]):
            raise RuntimeBusy("账号仍有 CLI 或维护工作，等待空闲后重建环境")
        root = self._root(row)
        execution = root / "runtime/execution.json"
        pending = root / "runtime/login-commit.json"
        if (row["state"] not in ("ready", "stopped") or execution.exists() or execution.is_symlink()
                or pending.exists() or pending.is_symlink() or self._execution_records(row)):
            raise ValueError("账号有未确认的执行或提交，请先对账再重建环境")
        if containers["cli"].status == "running":
            result = containers["cli"].exec_run(["python3", "-I", "/usr/local/bin/v3-cli-control", "orphans"])
            try:
                observed = json.loads(result.output) if not result.exit_code else None
            except (ValueError, TypeError):
                raise ValueError("账号 CLI 进程信息不可核验，拒绝自动重建") from None
            if not isinstance(observed, dict) or observed.get("orphans") != []:
                raise ValueError("账号仍有未确认的 CLI 进程，拒绝自动重建")
        elif containers["cli"].status not in ("exited", "created"):
            raise ValueError("账号 CLI 状态不可核验，拒绝自动重建")
        try:
            # 复用原排他租约保护整个旧角色移除阶段，避免截断API或兄弟CLI。
            self.maintenance(row["environment_id"], "rebuild")
        except RuntimeBusy:
            raise
        except Exception:
            # 移除或维护租约收口不确定时保留登记，由原对账入口恢复，不能盲建下一代。
            self._update(row, state="reconcile")
            raise

    def ensure_cli_preloaded(self, versions: dict[str, str | None], *, target_image: str | None = None,
                             label_owner: str = 'local-rollout') -> list[str]:
        """在停机或替换账号容器之前，将缺失 CLI 版本预下载并校验至节点共享 ``cli-preload`` 目录。

        :param versions: ``{version: expected_sha256_or_None}`` 目标版本映射。
        :param target_image: 可选已验签目标账号镜像 ID，缺省使用当前运行时镜像。
        :param label_owner: 短命预下载容器的归属标签。
        :return: 本次实际新下载并校验完成的版本列表。
        """
        if not versions:
            return []
        return preload_cli_on_docker(
            self.client,
            target_image or self.image,
            str(self.host_data),
            versions,
            label_owner=label_owner,
            environment=os.environ,
        )

    def _ensure_version(self, container, version: str) -> None:
        if valid_cli_version(version) is None:
            raise CliVersionPrepareError('invalid_version', '')
        row = (self._row_for_container(container)
            if container.labels.get("vibebench.isolation-version") == str(ISOLATION_VERSION) else None)
        seeded = False
        if row is not None and row.get('isolation_version') == ISOLATION_VERSION:
            root = self._root(row)
            seeded = seed_cli_from_preload(
                self.data / CLI_PRELOAD_DIRNAME,
                root / 'cli',
                version,
                lock_path=self._network_runtime(row) / 'cli-install.lock',
                expected_program_sha256=DIRECT_CLI_VERSIONS.get(version),
            )
        if not seeded:
            network = self._network_container(row) if row is not None else container
            result = network.exec_run([
                "timeout",
                f"--kill-after={CLI_INSTALL_KILL_AFTER_SECONDS}",
                str(CLI_INSTALL_TIMEOUT_SECONDS),
                "/usr/local/bin/v3-cli-version",
                version,
            ])
            if result.exit_code != 0:
                raise classify_cli_exit_code(result.exit_code, version)
        if (self._cli_artifact_protocol == 2 and row is not None
                and row.get('isolation_version') == ISOLATION_VERSION):
            # 只有暂存安装协议才能保证已共享程序不会被后续安装原地改写。
            root = self._root(row)
            try:
                deduplicate_immutable_tree(root / 'cli' / version, minimum_bytes=1024**2,
                    owner_uid=0, canonical_root=self.data / 'cli-artifacts')
            except (OSError, ValueError):
                # 去重是空间优化；新安装的私有版本已通过验证，不能因缓存故障阻断业务。
                pass

    def _row_for_container(self, container) -> dict:
        connection = self.database()
        try:
            row = connection.execute("SELECT * FROM account_environments WHERE container_id=?", (container.id,)).fetchone()
        finally:
            connection.close()
        if not row:
            raise ValueError("CLI 容器没有当前环境登记")
        return dict(row)

    @staticmethod
    def _proxy(account: dict) -> str:
        host = account.get("upstream_socks5_host") or ""
        if not host:
            return ""
        scheme = account.get("upstream_proxy_scheme") or "socks5"
        if scheme not in ("http", "socks5", "socks5h"):
            raise ValueError("不支持该上游代理协议")
        user, password = account.get("upstream_socks5_user"), account.get("upstream_socks5_pass")
        credentials = f"{quote(user, safe='')}:{quote(password or '', safe='')}@" if user else ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{scheme}://{credentials}{host}:{int(account.get('upstream_socks5_port') or 1080)}"

    @staticmethod
    def _local_oauth(credentials: dict) -> dict:
        """校验本地刷新所有者的完整凭据，错误不包含秘密。"""
        oauth = credentials.get("claudeAiOauth") if isinstance(credentials, dict) else None
        if (not isinstance(oauth, dict)
                or any(not isinstance(oauth.get(key), str) or not oauth[key].strip()
                    for key in ("accessToken", "refreshToken"))
                or type(oauth.get("expiresAt")) not in (int, float)
                or not 0 < oauth["expiresAt"] < 2 ** 53):
            raise ValueError("本地 OAuth 凭据不完整，请恢复同账号完整凭据或重新授权")
        return oauth

    def _local_credentials(self, row: dict, account: dict, take_ownership: bool = False) -> dict | None:
        """选择本地权威凭据，仅在已证明来源一致时补齐 AT-only HOME。"""
        profile = self.data / "profiles" / account["name"]
        path = profile / ".credentials.json"
        if not path.exists():
            return None
        home = self._root(row) / "home"
        destination = home / ".claude/.credentials.json"
        try:
            credentials = _read_json(path)
            if not destination.exists():
                self._local_oauth(credentials)
                return credentials
            current = _read_json(destination)
            oauth = current.get("claudeAiOauth") if isinstance(current, dict) else None
            if not isinstance(oauth, dict):
                raise ValueError("本地 HOME 凭据损坏，请恢复同账号完整凭据或重新授权")
            if oauth.get("refreshToken"):
                self._local_oauth(current)
                # 独立运行后的 HOME 持有轮换结果，旧管理副本不能回滚它。
                if not take_ownership:
                    return current
            source = self._local_oauth(credentials)
            identities = [_read_json(folder / ".claude.json") for folder in (profile, home)]
            expected = identities[0]
            if (not isinstance(expected, dict) or not isinstance(identities[1], dict)
                    or not isinstance(expected.get("userID"), str) or not expected["userID"]
                    or not isinstance(expected.get("oauthAccount"), dict)
                    or not isinstance(expected["oauthAccount"].get("accountUuid"), str)
                    or not expected["oauthAccount"]["accountUuid"]
                    or identities[1].get("userID") != expected["userID"]
                    or not isinstance(identities[1].get("oauthAccount"), dict)
                    or identities[1]["oauthAccount"].get("accountUuid") != expected["oauthAccount"]["accountUuid"]):
                raise ValueError("本地 HOME 与管理凭据账号身份不一致，请先核对或重新授权")
            if oauth.get("refreshToken"):
                if (any(not secrets.compare_digest(oauth[key], source[key])
                        for key in ("accessToken", "refreshToken")) or oauth["expiresAt"] != source["expiresAt"]):
                    raise ValueError("解绑前 HOME 存在独立凭据，请先核对凭据所有权")
                return current
            if not take_ownership and (not isinstance(oauth.get("accessToken"), str)
                    or not secrets.compare_digest(oauth["accessToken"], source["accessToken"])
                    or oauth.get("expiresAt") != source["expiresAt"]):
                raise ValueError("本地 HOME 凭据来源不能确认，请恢复同账号完整凭据或重新授权")
            # 显式解绑可交接原管理所有者的最新快照；普通修复只补同一 AT 的 RT。
            return {**current, **credentials, "claudeAiOauth": {**oauth, **source}}
        except (OSError, ValueError) as error:
            if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError):
                raise
            raise ValueError("本地凭据或账号身份文件无法读取，请检查后重新授权") from None

    def sync_credentials(self, row: dict, account: dict, *, take_ownership: bool = False) -> None:
        """绑定时发布 AT-only；未绑定时保留完整的本地刷新所有者。

        :param row: 固定环境
        :param account: bench 账号
        :param take_ownership: 显式从原 cc2api 绑定接管本地刷新权
        :return: None
        """
        # 读取和全部副本发布必须串行；只锁原子替换会让迟到的旧快照覆盖刚同步的新 AT。
        # 使用独立账号锁，避免后台 owner→发布与作业环境→发布之间产生反向锁序。
        with self._credential_lock(account["name"]):
            profile = self.data / "profiles" / account["name"]
            path = profile / ".credentials.json"
            if not path.exists():
                return
            credentials = (self._local_credentials(row, account, take_ownership)
                if account.get("cc2api_account_id") is None else _read_json(path))
            home = self._root(row) / "home"
            destination = home / ".claude" / ".credentials.json"
            if account.get("cc2api_account_id") is not None:
                credentials.get("claudeAiOauth", {}).pop("refreshToken", None)
            atomic_json(destination, credentials)
            os.chown(destination.parent, 1000, 1000, follow_symlinks=False)
            os.chown(destination, 1000, 1000, follow_symlinks=False)
            access = self._root(row) / "runtime" / "access" / ".credentials.json"
            atomic_json(access, credentials)
            if row.get("isolation_version") == ISOLATION_VERSION:
                access.parent.chmod(0o750)
                os.chown(access.parent, 0, 1000, follow_symlinks=False)
                os.chown(access, 1000, 1000, follow_symlinks=False)
                network_access = self._network_runtime(row) / "access" / ".credentials.json"
                snapshot = json.loads(json.dumps(credentials))
                snapshot.get("claudeAiOauth", {}).pop("refreshToken", None)
                atomic_json(network_access, snapshot)
            if not (home / ".claude.json").exists() and (profile / ".claude.json").exists():
                shutil.copy2(profile / ".claude.json", home / ".claude.json")
                os.chown(home / ".claude.json", 1000, 1000, follow_symlinks=False)

    def transport(
        self,
        account: dict,
        version: str,
        *,
        prepare_tui: bool = False,
        ownership_source: str | None = None,
    ) -> dict:
        """返回只用于服务间调用的当前传输绑定。

        :param account: 绑定的 bench 账号
        :param version: 兼容旧调用方的 CLI 版本，不参与 API 环境准备
        :param prepare_tui: 网关已请求准备固定交互 CLI。
        :param ownership_source: 可选的受限凭据维护来源（仅活跃恢复或原登录租约）。
        :return: 当前账号传输绑定，含受限服务秘密
        """
        # 旧发送器只在宿主明确授权期间复用，重建始终使用当前配置的目标镜像；
        # 远端节点（node_key 非空）跨账号发行逐号滚动期间，CC V2 新轮（prepare_tui=True）同样优先复用
        # 仍在运行且获宿主授权的旧发送器（未运行或本机旧发行仍沿用原 prepare_tui 准备路径）。
        if os.environ.get('V3_UPDATE_GATE_DIR') and (not prepare_tui or self.node_key is not None):
            binding = self.existing_transport(
                account, rollout_only=True, ownership_source=ownership_source
            )
            if binding:
                return binding
        # API 已持有自己的并发许可，不能在这里等待排空自己；它也不读取 CLI 的额度文件。
        row, _ = self.ensure(
            account,
            ownership_source=ownership_source,
            require_quota_mount=False,
            prepare_tui=prepare_tui,
        )
        config_path = self._sender_config(row)
        config = _read_json(config_path)
        binding = config["binding"]
        if config.get("proxy_source", config["proxy_url"]) != self._proxy(account):
            raise ValueError("代理配置已改变，请空闲重建环境后再使用")
        identity = self.quota_identity(account) if self.quota_identity else ""
        if binding["account_id"] != account["cc2api_account_id"] or config.get("quota_identity") != identity:
            binding["account_id"] = int(account["cc2api_account_id"])
            config["quota_identity"] = identity
            self._write_sender_config(row, config)
        return binding

    def read_sender_configuration(self, row: dict) -> dict:
        """读取现有私有发送配置。@param row 当前环境。@return 已校验文件形状的配置。"""
        return _read_json(self._sender_config(row))

    def _sender_status(self, row: dict, *, timeout: float = 5) -> dict:
        binding = _read_json(self._sender_config(row))["binding"]
        request = urllib.request.Request(binding["endpoint"] + "/internal/status",
            headers={"Authorization": "Bearer " + binding["secret"]})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            value = json.load(response)
        if value["environment_id"] != row["environment_id"] or value["generation"] != row["generation"]:
            raise ValueError("发送器代次不一致")
        if value.get("evidence_ok") is False:
            raise ValueError("API 证据写入异常，账号环境需要维护")
        return value

    def _sender_active(self, row: dict) -> int:
        return int(self._sender_status(row)["active"])

    def _sender_agy_reload(self, row: dict, expected_adapter_revision: str, *, timeout: float = 20) -> dict:
        """向运行中账号发送器发起 AGY V2 内核显式热加载并等待目标监督器就绪握手。
        @param row 当前账号环境记录。@param expected_adapter_revision 期望激活的 64 位内核修订。
        @param timeout 单次热加载握手超时秒数。@return 发送器返回的已核验热加载回执。
        """
        binding = _read_json(self._sender_config(row))["binding"]
        payload = json.dumps({
            "expected_adapter_revision": expected_adapter_revision,
            "timeout_ms": max(1000, min(30000, int(timeout * 1000))),
        }).encode("utf-8")
        request = urllib.request.Request(
            binding["endpoint"] + "/internal/agy/reload",
            data=payload,
            headers={
                "Authorization": "Bearer " + binding["secret"],
                "Content-Type": "application/json",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout + 2) as response:
                value = json.loads(response.read(65537))
        except urllib.error.HTTPError as error:
            raw = b""
            try:
                raw = error.read(4096)
            except OSError:
                pass
            detail = raw.decode("utf-8", errors="replace").strip()
            if error.code == 503 and "排空监督器已达上限" in detail:
                raise RuntimeBusy("AGY 排空监督器已达上限，请等待旧代次收口") from error
            raise ValueError(f"AGY 内核热加载被拒绝 ({error.code}): {detail or error.reason}") from error
        if not isinstance(value, dict) or value.get("reloaded") is not True:
            raise ValueError("AGY 内核热加载回执无效")
        return value

    def tui_runtime_summary(self, row: dict) -> dict | None:
        """只读核对该账号及当前环境代次的 V2 发送器。@param row 已投影的环境。@return 公开状态或未知。"""
        if row.get('role_status', {}).get('sender') != 'running':
            return None
        try:
            value = self._sender_status(row, timeout=1).get('tui_v2')
        except (KeyError, OSError, TypeError, ValueError):
            return None
        account = row.get('gateway_account_id')
        if (not isinstance(value, dict) or type(value.get('protocol')) is not int or value['protocol'] != 1
                or type(account) is not int
                or type(value.get('account_id')) is not int or value['account_id'] != account
                or type(value.get('ready')) is not bool):
            return None
        ready = value['ready']
        idle = value.get('idle')
        direct = value.get('direct_https_protocol')
        result = {'ready': ready, 'idle': idle if ready and type(idle) is bool else None,
                  'direct': type(direct) is int and direct == 1 if ready else None}
        reason = value.get('reason')
        if not ready and reason in (
            'not_configured', 'not_running', 'binding_unverified', 'messages_tool_and_usage_events_unavailable',
            'readiness_unverified', 'readiness_config', 'readiness_ledger', 'readiness_source', 'direct_unavailable',
        ):
            result['reason'] = reason
        return result

    def verify_native_installations(self, row: dict, versions: tuple[str, ...]) -> None:
        """在维护重建结束前核验完整安装表及发送器的固定制品。

        :param row: 当前已启动的环境身份与代次。
        :param versions: 目标镜像声明的官方版本集合。
        :return: None；任一版缺失或固定摘要核验失败时拒绝完成重建。
        """
        config = _read_json(self._sender_config(row))
        if config.get('native') != builtin_config(config.get('native'), versions):
            raise ValueError('目标内核安装登记尚未完整迁移')
        binding = config['binding']
        request = urllib.request.Request(binding['endpoint'] + '/internal/native/status',
            headers={'Authorization': 'Bearer ' + binding['secret']})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=30) as response:
            value = json.loads(response.read(65537))
        if value.get('environment_id') != row['environment_id'] or value.get('generation') != row['generation']:
            raise ValueError('内核安装核验回执代次不一致')
        installed = value.get('versions', {})
        if any(not isinstance(installed.get(version), dict) or installed[version].get('available') is not True
                or installed[version].get('version') != version for version in versions):
            raise ValueError('目标镜像内核制品尚未通过发送器固定身份核验')

    def _running_sender_active(self, row: dict) -> int:
        if not row.get("sender_container_id" if row.get("isolation_version") == ISOLATION_VERSION else "container_id"):
            return 0
        try:
            container = role_container(self, row, "sender", allow_old_release=True) if row.get("isolation_version") == ISOLATION_VERSION else self._container(row)
        except NotFound:
            return 0
        container.reload()
        return self._sender_active(row) if container.status == "running" else 0

    @contextmanager
    def owner_transition(self, account: dict, target_id: int | None, *, handoff_credentials: bool = True,
                         lease_gateway=None):
        """在绑定切换整个事务期间关闭两端门禁并撤销旧发送实例。

        :param account: 切换前的 bench 账号
        :param target_id: 新 cc2api 绑定，None 表示解绑或删除
        :param handoff_credentials: 本地账号删除无需交接凭据，其余切换保留发布
        :param lease_gateway: Node受信事务已持有的中央真实lease适配器，默认原网关。
        :return: 持有环境锁与远端门禁的上下文
        """
        with self._account_lock(account):
            gateway = self.gateway if lease_gateway is None else lease_gateway
            row = self._row(account["name"], account["id"])
            if self.environment_jobs(row["environment_id"]):
                raise ValueError("账号环境正在执行工作，不能切换绑定")
            if pending_upgrade(self._root(row)):
                raise ValueError('历史内核维护待环境对账')
            validate_records(self._root(row), account.get('cc2api_account_id'))
            if handoff_credentials and 'account_deletion' in json.loads(row['fingerprint_json']):
                raise RuntimeBusy('原工程账号正在删除')
            handoff = self._root(row) / "runtime/credential-handoff.json"
            profile = self.data / "profiles" / account["name"] / ".credentials.json"
            take_ownership = handoff_credentials and account.get("cc2api_account_id") is not None and target_id is None
            if handoff_credentials and handoff.exists():
                try:
                    pending = _read_json(handoff)
                    valid = (isinstance(pending, dict) and pending.get("schema") == 1
                        and pending.get("account_id") == account["id"]
                        and pending.get("environment_id") == row["environment_id"]
                        and account.get("cc2api_account_id") in (None, pending.get("previous_binding"))
                        and pending.get("profile_sha256") == hashlib.sha256(profile.read_bytes()).hexdigest())
                except (OSError, ValueError):
                    valid = False
                if target_id is not None or not valid:
                    raise ValueError("解绑凭据交接记录或来源已变化，请先核对同账号凭据")
                take_ownership = True
            leases = []
            try:
                for account_id in sorted({int(value) for value in (account.get("cc2api_account_id"), target_id) if value is not None}):
                    path = f"/admin/runtime/accounts/{account_id}/lease"
                    try:
                        snapshot = gateway._request("GET", path)
                        if snapshot["active"] or snapshot.get("waiting") or snapshot["lease"]:
                            raise ValueError("绑定账号有活动或等待请求，不能切换绑定")
                        snapshot = gateway._request("POST", path, {"operation": "prepare", "owner": f"binding:{uuid.uuid4().hex}"})
                    except ValueError as error:
                        cause = error.__cause__
                        if (target_id is not None or account_id != account.get("cc2api_account_id")
                                or not isinstance(cause, HTTPError) or cause.code != 404):
                            raise
                        # 仅原绑定的明确删除允许本地收口；路由 404、坏分页和网络故障保持拒绝。
                        if any(item["id"] == account_id for item in gateway.list_accounts(require_complete=True)):
                            raise
                        continue
                    leases.append((path, snapshot["lease"]))
                    if snapshot["active"] or self._running_sender_active(row):
                        raise ValueError("账号发送连接尚未收口，不能切换绑定")
                if self._running_sender_active(row):
                    raise ValueError("账号发送连接尚未收口，不能切换绑定")
                local_credentials = None
                if take_ownership:
                    # 交接所需资料先校验，身份/完整性冲突不能先清空本地绑定。
                    local_credentials = self._local_credentials(row, account, True)
                if handoff_credentials:
                    self._stop_environment(row)
                else:
                    self._stop_environment(row, remove=True)
                    self.remove_retired_work_files(row)
                self._update(row, state="stopped")
                archive_binding_records(self._root(row), account.get('cc2api_account_id'))
                if local_credentials is not None and not handoff.exists():
                    # 先持久化无令牌意图，再提交 DB；跨文件失败可由重复解绑接着完成。
                    atomic_json(handoff, {"schema": 1, "account_id": account["id"],
                        "environment_id": row["environment_id"], "previous_binding": account["cc2api_account_id"],
                        "profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest()})
                yield
                connection = self.database()
                try:
                    current = connection.execute("SELECT * FROM accounts WHERE id=?", (account["id"],)).fetchone()
                finally:
                    connection.close()
                if current and handoff_credentials:
                    try:
                        self.sync_credentials(row, dict(current), take_ownership=take_ownership)
                    except Exception:
                        # DB 已提交而文件未收口时保留隔离，重复解绑可重新完成发布。
                        self._update(row, state="reconcile")
                        raise
                handoff.unlink(missing_ok=True)
            except Exception:
                if handoff.exists():
                    self._update(row, state="reconcile")
                raise
            finally:
                for path, lease in reversed(leases):
                    try:
                        gateway._request("POST", path, {"operation": "release", "owner": lease["owner"], "generation": lease["generation"]})
                    except Exception:
                        if handoff_credentials:
                            self._update(row, state="reconcile")
                        raise

    def claim(self, row: dict, account: dict, source: str, idle_only: bool = False,
              exclusive: bool = False, shared_cli: bool = False) -> dict:
        """认领有界 CLI 槽位；只有环境维护需要排空独立 API。

        :param row: 环境记录
        :param account: 当前账号
        :param source: 不可复用的执行来源
        :param idle_only: 低优先级工作遇到正式 CLI 或维护时立即顺延
        :param exclusive: 是否修改共享环境并需要排空 API
        :param shared_cli: 是否可与同账号其他普通 CLI 并行
        :return: 本代执行句柄
        """
        with self.environment_lock(row["environment_id"]):
            if self.placement:
                self.placement(account)
            self._check_node_fence(row)
            if self.credential_ownership:
                self.credential_ownership.guard(account, source)
            if self.reviews.serial_state(row):
                raise RuntimeBusy("等待评审资源交接完成")
            if (not exclusive and self.reviews.pending(row.get('account_id'))
                    and not (source.startswith('run:') and self.reviews.is_review(source.split(':',2)[1]))):
                raise RuntimeBusy("同账号待评审优先，等待已有 CLI 释放")
            if source.startswith(('run:','continue:')):
                refresh=self.reviews.owner_refresh_state({**account,'id':row['account_id']})
                if refresh and refresh['status'] in ('waiting','refreshing'):
                    raise RuntimeBusy('等待原凭据所有者刷新，当前执行保留队列')
            connection = self.database()
            try:
                current = connection.execute("SELECT state FROM account_environments WHERE environment_id=?",
                    (row["environment_id"],)).fetchone()
            finally:
                connection.close()
            if current:
                row["state"] = current["state"]
            if not exclusive and (self._network_runtime(row) / "cli-unhealthy").exists():
                self._update(row, state="cli_reconcile")
            maintenance = (row["state"] == "cli_reconcile" and exclusive and idle_only
                and source.startswith("maintenance:"))
            if row["state"] in ("reconcile", "cli_reconcile") and not maintenance:
                raise ValueError("账号 CLI 需要先对账，拒绝开始下一作业")
            with self.lock:
                pending = self._root(row) / "runtime" / "login-commit.json"
                if pending.exists() and source != f"login:{_read_json(pending)['sid']}":
                    raise ValueError("重授权提交尚未收口，请先对账")
                siblings = self.environment_jobs(row["environment_id"])
                if (siblings and (not shared_cli or exclusive or idle_only
                        or any(not current.get("shared_cli") for current in siblings)
                        or len(siblings) >= self.cli_limit)):
                    if idle_only:
                        raise RuntimeBusy("账号环境正在执行其它工作，低优先级工作顺延")
                    if shared_cli:
                        raise RuntimeBusy("账号 CLI 槽位已满或正在进行独占操作")
                    raise RuntimeBusy("账号环境正在执行其它工作")
                if shared_cli and (self._root(row) / "runtime/execution.json").exists():
                    raise RuntimeBusy("原单执行记录尚未收口，不能开始并行作业")
                if shared_cli:
                    registered = {hashlib.sha256(current["source"].encode()).hexdigest()
                        for current in siblings if current.get("shared_cli")}
                    if any(path.stem not in registered for path in self._execution_records(row)):
                        raise RuntimeBusy("遗留共享执行记录尚未收口，不能开始下一作业")
                job = {"row": row, "account": dict(account), "source": source, "lease": None, "exec": None,
                    "claimed": False, "exclusive": exclusive, "shared_cli": shared_cli,
                    "last_used": time.monotonic()}
                job["lease_lock"] = threading.RLock()
                job["token"] = self.execution_token(row.get("container_id") or row["environment_id"], source)
                self._register_job(job)
            account_id = account.get("cc2api_account_id")
            try:
                if account_id is not None:
                    path = f"/admin/runtime/accounts/{account_id}/lease"
                    if idle_only:
                        snapshot = self.gateway._request("GET", path)
                        if snapshot["lease"] or (exclusive and (snapshot["active"] or snapshot.get("waiting"))):
                            raise RuntimeBusy("账号有正式请求，低优先级工作顺延")
                    operation = "prepare" if exclusive else "prepare-cli-shared" if shared_cli else "prepare-cli"
                    result = self.gateway._request("POST", path, {"operation": operation, "owner": source})
                    job["lease"] = self._owned_lease(result, source)
                    if job["lease"] is None:
                        raise ValueError("账号门禁没有返回本执行的租约")
                    if shared_cli and job["lease"].get("shared_cli") is not True:
                        raise ValueError("账号网关未提供真实共享 CLI 槽位")
                    if exclusive and idle_only and (result["active"] or self._running_sender_active(row)):
                        raise RuntimeBusy("账号已有请求，低优先级工作顺延")
                    deadline = time.monotonic() + 120
                    while exclusive and (result["active"] or self._running_sender_active(row)):
                        if time.monotonic() > deadline:
                            raise ValueError("账号既有请求未完成，执行未启动")
                        self._lease(job, "heartbeat")
                        time.sleep(0.5)
                        result = self.gateway._request("GET", path)
                    self._lease(job, "claim")
                elif exclusive and self._running_sender_active(row):
                    raise ValueError("未绑定环境仍有发送连接，需先对账")
                if job.get("heartbeat_failed"):
                    raise ValueError("执行门禁心跳失败，执行未启动")
                job["claimed"] = True
                self._save_execution(job)
                return job
            except Exception:
                # 排空未完成时尚未启动 CLI，可撤销本次排空门禁，保留已接受的 API 流。
                try:
                    self._lease(job, "release")
                except Exception:
                    self._save_execution(job)
                    self._isolate_job(job)
                    raise
                finally:
                    with self.lock:
                        self._remove_job(job)
                raise

    def _lease(self, job: dict, operation: str) -> dict:
        with job.setdefault("lease_lock", threading.RLock()):
            lease = job.get("lease")
            if not lease:
                return {}
            result = self.gateway._request("POST", f"/admin/runtime/accounts/{job['account']['cc2api_account_id']}/lease",
                {"operation": operation, "owner": lease["owner"], "generation": lease["generation"]})
            job["lease"] = None if operation == "release" else self._owned_lease(result, lease["owner"])
            if operation != "release" and job["lease"] is None:
                raise ValueError("本执行租约已经丢失")
            return result

    def _save_execution(self, job: dict) -> None:
        execution = {"schema": 2 if job.get("shared_cli") else 1,
            "source": job["source"], "lease": job["lease"], "shared_cli": job.get("shared_cli", False),
            "account_id": job["account"].get("cc2api_account_id"), "phase": "claimed",
            "exclusive": job.get("exclusive", True), "container_id": job["row"].get("container_id"),
            "generation": job["row"]["generation"]}
        for key in ("exec", "handle", "tmux", "tmux_socket", "hooks_before", "statusline_before", "statusline_command",
                "version", "process", "process_permitted", "run_id", "settings_override", "network_inspection_mode",
                "execution_role", "review_container_id", "private_relative", "review_intent", "review_phase", "resource_mode", "capture_flows"):
            if key in job:
                execution[key] = job[key]
        atomic_json(self._execution_path(job), execution)

    def restore_execution(self, row: dict, account: dict, source: str, lease: dict | None, *, shared_cli: bool,
                          credential_refresh: bool = False, credential_usage: bool = False,
                          account_login: bool = False, draft_login_recovery: bool = False) -> dict | None:
        """恢复原私有执行的停止定位，保持新启动和输入许可关闭。

        :param row: 已核对原环境和实际容器代次。
        :param account: 原账号及网关绑定。
        :param source: 原不可复用执行来源。
        :param lease: 节点保存的原中央租约证明；独立账号为None。
        :param shared_cli: 原真实CLI模式。
        :param credential_refresh: 仅恢复独立账号具体OAuth维护的独占停止能力。
        :param credential_usage: 仅恢复独立账号具体usage查询的非独占停止能力。
        :param account_login: 仅恢复原login:SID的独占tmux停止能力；绑定账号须保留原排他lease。
        :param draft_login_recovery: 仅NULL草稿原产物检查作业允许无tmux的冻结版本定位。
        :return: 原运行时作业；原执行文件明确缺失时为None。
        """
        independent = account.get('cc2api_account_id') is None
        if (not isinstance(source, str) or not 1 <= len(source) <= 160 or type(shared_cli) is not bool
                or type(credential_refresh) is not bool or credential_refresh and (not independent or shared_cli
                    or re.fullmatch(r'oauth-refresh:[a-f0-9]{32}',source) is None)
                or type(credential_usage) is not bool or credential_usage and (not independent or shared_cli
                    or credential_refresh or re.fullmatch(r'quota:[a-f0-9]{32}',source) is None)
                or type(account_login) is not bool or account_login and (shared_cli
                    or credential_refresh or credential_usage or re.fullmatch(r'login:[a-f0-9]{12}',source) is None)
                or type(draft_login_recovery) is not bool or draft_login_recovery and (not account_login
                    or not independent or account.get('id') is not None or row.get('account_id') is not None)
                or row.get('account_id') != account.get('id') or row.get('name') != account.get('name')
                or independent and lease is not None
                or not independent and (not isinstance(lease, dict) or lease.get('owner') != source
                    or lease.get('exclusive') is not account_login or lease.get('shared_cli') is not shared_cli)):
            raise ValueError('原执行恢复的账号、来源或租约模式不一致')
        exclusive_maintenance=credential_refresh or account_login

        def same_lease(value):
            # 独立作业必须保留null，禁止为恢复停止虚构一个网关租约。
            return value is None if independent else (isinstance(value, dict)
                and all(value.get(field) == lease.get(field) for field in ('owner', 'generation', 'exclusive', 'shared_cli')))

        def unstarted_credential(value):
            # claim先落盘；具体维护保存任何输入定位前崩溃时，原Scope仍可只恢复释放。
            return ((credential_refresh or credential_usage) and value.get('execution_role') is None
                and value.get('phase','claimed')=='claimed' and all(value.get(field) is None for field in
                    ('exec','handle','tmux','tmux_socket','process','process_permitted','run_id','review_intent',
                        'review_container_id','private_relative','settings_override')))

        def original_login(value):
            # 原begin_login在tmux创建前保存完整定位；该来源只恢复原socket的停止能力。
            roles=(None,'draft-login-recovery') if draft_login_recovery else (None,'account-login')
            if (not account_login or value.get('execution_role') not in roles
                    or any(value.get(field) is not None for field in ('exec','handle','process','run_id','review_intent'))):
                return False
            if draft_login_recovery:
                return (value.get('tmux') is None and value.get('tmux_socket') is None
                    and (value.get('version') is None or re.fullmatch(r'2\.1\.[0-9]{1,6}',str(value['version'])) is not None))
            if value.get('tmux') is None:
                return value.get('tmux_socket') is None and value.get('version') is None
            return (value.get('tmux')==source.removeprefix('login:')
                and value.get('tmux_socket')=='/tmp/v3-login-'+source.removeprefix('login:')+'.sock'
                and re.fullmatch(r'2\.1\.[0-9]{1,6}',str(value.get('version',''))) is not None)

        with self.environment_lock(row['environment_id']), self.lock:
            key = row['environment_id'] + ':' + source if shared_cli else row['environment_id']
            existing = self.jobs.get(key)
            if existing is not None:
                if (existing['source'] != source or existing['row']['generation'] != row['generation']
                        or existing['row'].get('container_id') != row.get('container_id')
                        or existing['account'].get('id') != account['id']
                        or existing['account'].get('cc2api_account_id') != account.get('cc2api_account_id')
                        or existing.get('shared_cli') is not shared_cli or not same_lease(existing.get('lease'))
                        or existing.get('exclusive',False) is not exclusive_maintenance
                        or credential_refresh and existing.get('execution_role')!='credential-refresh' and not unstarted_credential(existing)
                        or credential_usage and existing.get('execution_role')!='credential-usage' and not unstarted_credential(existing)
                        or account_login and not original_login(existing)):
                    raise ValueError('原执行恢复位置已有其他实际作业')
                return existing
            job = {'row': row, 'account': account, 'source': source, 'lease': lease,
                'shared_cli': shared_cli, 'exclusive': exclusive_maintenance, 'claimed': True,
                'recovery_only': True,
                'token': self.execution_token(row['container_id'] or row['environment_id'], source),
                'lease_lock': threading.RLock()}
            path = self._execution_path(job)
            if not path.exists() and not path.is_symlink():
                return None
            execution = strict_json(safe_read(path, 256 * 1024, private=True), 256 * 1024)
            old_lease = execution.get('lease')
            if (execution.get('schema') != (2 if shared_cli else 1) or execution.get('source') != source
                    or execution.get('shared_cli') is not shared_cli or execution.get('exclusive') is not exclusive_maintenance
                    or execution.get('container_id') != row['container_id'] or execution.get('generation') != row['generation']
                    or execution.get('account_id') != account.get('cc2api_account_id')
                    or not same_lease(old_lease)
                    or credential_refresh and execution.get('execution_role')!='credential-refresh' and not unstarted_credential(execution)
                    or credential_usage and execution.get('execution_role')!='credential-usage' and not unstarted_credential(execution)
                    or account_login and not original_login(execution)
                    or not shared_cli and not credential_refresh and not credential_usage and not account_login and execution.get('execution_role') != 'pi-capture'
                        and not (re.fullmatch(r'run:[a-f0-9]{12}:[0-9]+', source)
                            and execution.get('run_id') == source.split(':')[1]
                            and execution.get('execution_role') in (None, 'project-review'))
                        and not (re.fullmatch(r'continue:[a-f0-9]{12}:[0-9]+', source)
                            and re.fullmatch(r'[a-f0-9]{12}', str(execution.get('run_id', '')))
                            and not execution.get('execution_role'))):
                raise ValueError('原私有执行登记与实际账号、容器代次或租约不一致')
            for field in ('exec', 'handle', 'tmux', 'tmux_socket', 'hooks_before', 'statusline_before', 'statusline_command',
                    'version', 'process', 'process_permitted', 'run_id', 'settings_override', 'network_inspection_mode',
                    'execution_role', 'review_container_id', 'private_relative', 'review_intent', 'review_phase',
                    'resource_mode', 'capture_flows'):
                if field in execution:
                    job[field] = execution[field]
            # 这是持久旧作业的收口能力；恢复占用不授予维护期新执行许可。
            job['system_update_admitted'] = True
            job['update_activity_id'] = UPDATE_GATE.restore_reserved(source)
            self.jobs[key] = job
            return job

    def _isolate_job(self, job: dict) -> None:
        # 普通 CLI 收口失败只禁止下一 CLI，独立发送器继续处理已接受的 API。
        if job.get("exclusive", True):
            try:
                if job.get("claimed", True):
                    self._stop_environment(job["row"])
            finally:
                self._update(job["row"], state="reconcile")
        else:
            self._update(job["row"], state="cli_reconcile")

    def release(self, job: dict) -> None:
        """确认本作业收口后释放租约；共享 CLI 不等待独立 API。

        :param job: 领取的执行句柄
        :return: None
        """
        row = job["row"]
        with self.environment_lock(row["environment_id"]):
            with self.lock:
                if not self._owns_job(job):
                    return
            released = False
            try:
                if job.get("exec") and self.client.api.exec_inspect(job["exec"]).get("Running"):
                    raise ValueError("执行尚未停止")
                if job.get("exclusive", True) and self._running_sender_active(row):
                    raise ValueError("账号发送连接尚未收口")
                if job.get('execution_role') == 'project-review':
                    child = self.reviews.container(job, missing_ok=True)
                    if child is not None:
                        child.reload()
                        if child.status == 'running':
                            raise ValueError('私有评审容器仍在运行，不能释放共享holder')
                    self.reviews.restore_serial(job)
                else:
                    self._restore_cli_quota(job)
                if (job.get('execution_role') != 'project-review' and row.get("account_id") is not None
                        and job["account"].get("cc2api_account_id") is None):
                    credentials = self._root(row) / "home" / ".claude" / ".credentials.json"
                    if credentials.exists():
                        current = _read_json(credentials)
                        self._local_oauth(current)
                        atomic_json(self.data / "profiles" / row["name"] / ".credentials.json", current)
                self._lease(job, "release")
                if job.get('resource_mode') == 'serial-v1':
                    self.reviews.clear_serial(job)
                self._execution_path(job).unlink(missing_ok=True)
                if self.execution_input_release is not None:
                    self.execution_input_release(job)
                released = True
                if row["state"] == "cli_reconcile" and not job.get("shared_cli"):
                    self._update(row, state="ready")
            except Exception:
                self._isolate_job(job)
                raise
            finally:
                with self.lock:
                    if released or job.get('execution_role')!='project-review':
                        self._remove_job(job)

    def _capture_cleanup_steps(self):
        """按持久环境分页生成清理步骤，迭代游标只持有一个目录。

        :return: 当前步骤的受控计数。
        """
        yield from cleanup_agy_capture_steps(self)
        after = ""
        while not self.stopping.is_set():
            connection = self.database()
            try:
                rows = connection.execute("SELECT e.*,a.cc2api_account_id FROM account_environments e "
                    "JOIN accounts a ON a.id=e.account_id WHERE a.cc2api_account_id IS NOT NULL "
                    "AND e.environment_id>? ORDER BY e.environment_id LIMIT 32", (after,)).fetchall()
            finally:
                connection.close()
            if not rows:
                return
            for stored in rows:
                if self.stopping.is_set():
                    return
                row = dict(stored)
                after = row["environment_id"]
                if not self.owns_environment(row):
                    continue
                try:
                    self._check_node_fence(row)
                except (ValueError, OSError):
                    continue
                try:
                    if not re.fullmatch(r"[a-f0-9]{32}", after) or type(row["cc2api_account_id"]) is not int or row["cc2api_account_id"] <= 0:
                        raise ValueError("环境归属无效")
                    yield from cleanup_captures(self._root(row), row["cc2api_account_id"], stopping=self.stopping.is_set)
                    yield {"scanned": 0, "deleted": 0, "failed": 0}
                except FileNotFoundError:
                    yield {"scanned": 0, "deleted": 0, "failed": 0}
                except (ValueError, OSError):
                    yield {"scanned": 0, "deleted": 0, "failed": 1}

    def _capture_cleanup_cycle(self) -> None:
        """执行有界后台批次，剩余目录项由下一周期继续。

        :return: None；失败只记录固定计数。
        """
        totals = {"scanned": 0, "deleted": 0, "failed": 0}
        try:
            if self._capture_cleanup_cursor is None:
                self._capture_cleanup_cursor = self._capture_cleanup_steps()
            deadline = time.monotonic() + 2
            for _ in range(512):
                if self.stopping.is_set() or time.monotonic() >= deadline:
                    break
                try:
                    result = next(self._capture_cleanup_cursor)
                except StopIteration:
                    self._capture_cleanup_cursor = None
                    break
                for key in totals:
                    totals[key] += result[key]
        except Exception:
            self._capture_cleanup_cursor = None
            totals["failed"] += 1
        for key in totals:
            self.capture_cleanup_health[key] += totals[key]
        logger = logging.getLogger(__name__)
        report = logger.warning if totals["failed"] else logger.info
        report("请求快照清理 scanned=%d deleted=%d failed=%d", totals["scanned"], totals["deleted"], totals["failed"])

    def _capture_cleanup(self) -> None:
        """启动及每小时清理，使用独立线程保护租约续期。

        :return: 服务停止后释放游标。
        """
        # 节点清理线程独立于中央调度，完整维护取证时须等当前批次退出并暂停新批次。
        cycle = background_activity(self._capture_cleanup_cycle) if self.node_key else self._capture_cleanup_cycle
        try:
            while not self.stopping.is_set():
                cycle()
                if self.stopping.wait(3600):
                    return
        finally:
            if self._capture_cleanup_cursor is not None:
                self._capture_cleanup_cursor.close()
                self._capture_cleanup_cursor = None

    def _heartbeat(self) -> None:
        while not self.stopping.wait(5):
            with self.lock:
                jobs = list(self.jobs.values())
            # 每个账号独立续期，单个慢服务请求不能耗尽其它账号的 30 秒租约。
            for job in jobs:
                future = job.get("heartbeat_future")
                if not future or future.done():
                    job["heartbeat_future"] = self.heartbeat_pool.submit(self._renew_job, job)

    def _renew_job(self, job: dict) -> None:
        failed = False
        with job.setdefault("lease_lock", threading.RLock()):
            with self.lock:
                if self.stopping.is_set() or not self._owns_job(job):
                    return
            try:
                self._lease(job, "heartbeat")
            except Exception:
                job["heartbeat_failed"] = True
                failed = True
        if failed:
            # 不能带租约锁等待环境锁，cleanup 的锁顺序相反；旧 token 也不能清理新代。
            with self.environment_lock(job["row"]["environment_id"]):
                with self.lock:
                    if not self._owns_job(job):
                        return
                if job["claimed"]:
                    try:
                        self.cleanup(job["token"])
                    except Exception:
                        pass
        elif job["row"].get("isolation_version") == ISOLATION_VERSION and job.get("version"):
            try:
                with self.environment_lock(job["row"]["environment_id"]):
                    with self.lock:
                        if not self._owns_job(job):
                            return
                    if job.get('execution_role') == 'project-review':
                        self.reviews.sample_metrics(job)
                    else:
                        self._sample_cli_metrics(job["row"], self._container(job["row"]))
            except (OSError, ValueError, RuntimeError, DockerException):
                # 指标缺失不改变认证/执行状态；独立导入会准确返回采样错误。
                pass

    @staticmethod
    def execution_environment(row: dict) -> dict[str, str]:
        """从已固化画像提取实际 CLI 环境，避免上层旧派生值覆盖。

        :param row: 含 fingerprint_json 的持久环境行
        :return: TZ、LANG、LC_ALL 以及官方 CLI 遥测策略环境变量
        """
        fingerprint = json.loads(row["fingerprint_json"])
        return cli_telemetry_environment({"TZ": fingerprint["tz"], "LANG": fingerprint["lang"], "LC_ALL": fingerprint["lang"]})

    def authorize_input(self, job: dict) -> None:
        """在实际启动或输入前核对可选的节点有限许可。

        :param job: 本进程持有的原执行句柄。
        :return: None；默认本机沿用原租约合同。
        """
        if job.get('recovery_only') is True:
            raise ValueError('原执行仅恢复停止能力，新输入等待原作业收口')
        if self.execution_admission is not None:
            self.execution_admission(job)

    @contextmanager
    def _cli_setup(self, account: dict, source: str, version: str,
                   idle_only: bool = False, exclusive: bool = False, allow_inactive_login: bool = False,
                   shared_cli: bool = False, scenario_resources: bool = False):
        row, container = self.ensure(account, allow_inactive_login=allow_inactive_login,
            allow_login_recovery=source.startswith("login:"), scenario_resources=scenario_resources,
            ownership_source=source, prepare_sender=False)
        with self.environment_lock(row["environment_id"]):
            # 检查至认领必须连续持锁，否则评审可在画像 exec 前停止尚未认领的 CLI。
            if self.reviews.serial_state(row):
                raise RuntimeBusy("等待评审结束后恢复账号 CLI")
            self.check_system_profile(row, container)
            shared_cli = shared_cli and row.get("isolation_version") == ISOLATION_VERSION and not exclusive
            job = self.claim(row, account, source, idle_only, exclusive, shared_cli)
        try:
            self._ensure_version(container, version)
            with self.environment_lock(row["environment_id"]):
                with self.lock:
                    if not self._owns_job(job) or job.get("heartbeat_failed"):
                        raise ValueError("CLI 准备期间租约失效，执行未启动")
                self.authorize_input(job)
                # CLI 版本由管理端固定，禁止账号 CLI 自行写入 root 管理的版本缓存。
                settings = self._root(row) / "home/.claude/settings.json"
                value = _read_json(settings) if settings.is_file() else {}
                environment = value.get("env") if isinstance(value.get("env"), dict) else {}
                value["env"] = cli_telemetry_environment({**environment, "DISABLE_AUTOUPDATER": "1", **self.execution_environment(row)})
                atomic_json(settings, value)
                os.chown(settings, 1000, 1000, follow_symlinks=False)
                yield row, container, job
        except Exception as error:
            try:
                self.cleanup(job["token"])
            except Exception as cleanup_error:
                # 原启动失败仍是主异常，收口失败通过因果链保留，不能覆盖首个故障。
                raise error from cleanup_error
            raise

    def start_run(self, account: dict, task: dict, run_id: str, worker_env: dict, quota_env: dict, *, project_manager=None, defer_permission: bool = False) -> tuple[str, str]:
        """在固定容器内创建独立工作目录并启动一次 driver exec。

        :param account: 当前账号
        :param task: 已冻结的 run 配置
        :param run_id: 原 run ID
        :param worker_env: 既有 driver 环境变量
        :param quota_env: 当前额度上下文
        :param project_manager: 本次经典项目的受限文件提供器，省略时使用中央原管理器
        :param defer_permission: 是否等待中央复核后再放行已准备的监督进程
        :return: 相同的执行 token，供旧 DTO 的两个字段兼容使用
        """
        source = worker_env.get("QUOTA_SOURCE") or f"run:{run_id}:{task.get('quota_attempt', 0)}"
        manager = project_manager if project_manager is not None else self.project_iterations
        project_context = manager.run_context(run_id) if manager else None
        scenario = project_context if project_context and project_context.get('scenario_execution') else None
        if scenario and scenario['role'] == 'review':
            return self.reviews.start_run(account,task,run_id,worker_env,quota_env,
                project_manager=project_manager,defer_permission=defer_permission)
        if defer_permission and (manager is None or task.get('capture_full_http') or task.get('warmup')):
            raise ValueError('延后监督放行需要原共享经典项目')
        with self._cli_setup(account, source, worker_env["CLAUDE_CODE_VERSION"], bool(task.get("warmup")),
                shared_cli=not task.get("capture_full_http") and not task.get("warmup"), scenario_resources=bool(scenario)) as (row, container, job):
            try:
                self.sync_credentials(row, account)
                root = self._root(row)
                settings = root / "home" / ".claude" / "settings.json"
                if not job.get("shared_cli"):
                    job["hooks_before"] = _read_json(settings).get("hooks") if settings.exists() else None
                cwd = self._project_view(row, run_id, manager=manager)
                workspace = root / "projects" / Path(cwd).name
                legacy = self.data / "workspaces" / run_id
                legacy.parent.mkdir(parents=True, exist_ok=True)
                if not legacy.exists():
                    legacy.symlink_to(os.path.relpath(workspace, legacy.parent), target_is_directory=True)
                elif legacy.resolve() != workspace.resolve():
                    # 只允许迁入独立 v3 的历史工作目录；不可让旧文件留在第二个运行位置。
                    if any(legacy.iterdir()):
                        shutil.copytree(legacy, workspace, dirs_exist_ok=True)
                    shutil.rmtree(legacy)
                    legacy.symlink_to(os.path.relpath(workspace, legacy.parent), target_is_directory=True)
                handle = hashlib.sha256(source.encode()).hexdigest()[:20]
                self._session_view(row, run_id, cwd)
                controls = root / "controls" / handle
                controls.mkdir(parents=True, exist_ok=True, mode=0o700)
                (root / "controls").chmod(0o750)
                os.chown(root / "controls", 0, 1000, follow_symlinks=False)
                controls.chmod(0o750)
                os.chown(controls, 0, 1000, follow_symlinks=False)
                runtime_run = root / "runtime" / "runs" / run_id
                runtime_job = root / "runtime" / "jobs" / handle
                for directory in (runtime_run, runtime_job):
                    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                    os.chown(directory, 1000, 1000, follow_symlinks=False)
                if job.get("shared_cli"):
                    override = runtime_job / "settings.json"
                    atomic_json(override, _read_json(settings) if settings.exists() else {})
                    os.chown(override, 1000, 1000, follow_symlinks=False)
                    job["settings_override"] = str(override.relative_to(root))
                control_files = {
                    ".bench-status.json": runtime_run / "status.json",
                    ".bench-transcript.log": runtime_run / "transcript.log",
                    ".bench-session-baseline.json": runtime_run / "session-baseline.json",
                }
                for name, destination in control_files.items():
                    legacy_control = workspace / name
                    if legacy_control.is_file():
                        if not destination.exists():
                            shutil.copy2(legacy_control, destination)
                        legacy_control.unlink()
                for name in (".cc2api-oauth-refresh-request.json", ".cc2api-oauth-refresh-result.json"):
                    (workspace / name).unlink(missing_ok=True)
                    (runtime_run / name.removeprefix(".cc2api-")).unlink(missing_ok=True)
                local_settings = workspace / ".claude" / "settings.local.json"
                if local_settings.is_file() and "claude-stop-seen" in local_settings.read_text(errors="ignore"):
                    local_settings.unlink()
                    try:
                        local_settings.parent.rmdir()
                    except OSError:
                        pass
                encoded_project = cwd.replace("/", "-")
                script = self.render_driver(run_id,handle,cwd,bool(quota_env.get('QUOTA_IDENTITY')),bool(task.get('capture_full_http')))
                script_path = root / "runtime" / "drivers" / f"job-{handle}.sh"
                script_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                os.chown(script_path.parent, 0, 1000, follow_symlinks=False)
                script_path.write_text(script)
                os.chown(script_path, 0, 1000, follow_symlinks=False)
                script_path.chmod(0o750)
                original_flows = self.data / "flows" / account["name"] / str(task["id"]) / run_id
                flow_directory = self.execution_flows(account, source, original_flows)
                if task.get("capture_full_http"):
                    job["capture_flows"] = str(flow_directory.relative_to(root / "flows"))
                if not task.get("capture_full_http"):
                    self._install_cli_quota(job, cwd, flow_directory, quota_env.get("QUOTA_IDENTITY"))
                flow_path = "/flows/" + str(flow_directory.relative_to(root / "flows"))
                context = dict(quota_env)
                inspection_mode = "capture" if task.get("capture_full_http") else "passthrough"
                context.update(STATS_FILE=f"{flow_path}/stats.jsonl",
                    CAPTURE_FILE=f"{flow_path}/http_capture.jsonl", CAPTURE_INDEX_FILE=f"{flow_path}/capture_index.json",
                    CAPTURE_FULL_HTTP="1" if task.get("capture_full_http") else "0",
                    SAVE_FULL_FLOWS="1" if task.get("capture_full_http") else "0",
                    NETWORK_INSPECTION_MODE=inspection_mode)
                if task.get("capture_full_http"):
                    context['CAPTURE_CONTEXT'] = capture_context_json(source, worker_env['CLAUDE_CODE_VERSION'],
                        run_id=run_id, version_source=task.get('claude_code_version_source'))
                original_controls = self.data / "quota-controls" / run_id / handle
                self._link_directory(original_controls, controls)
                for key in ("QUOTA_STATE_FILE", "QUOTA_SIGNAL_FILE", "QUOTA_OBSERVATIONS_FILE"):
                    if key in context:
                        local = Path(context[key])
                        # 旧 sidecar 路径不能沿用；只发布本账号网络进程可读写的位置。
                        if key == "QUOTA_SIGNAL_FILE":
                            context[key] = f"/controls/{handle}/pause.json"
                        elif key == "QUOTA_OBSERVATIONS_FILE":
                            context[key] = f"{flow_path}/passive-quota.jsonl"
                        elif local.name == "state.json":
                            context[key] = f"/quota-accounts/{account['id']}/state.json"
                context["QUOTA_CREDENTIALS_FILE"] = "/run/v3/access/.credentials.json"
                if job.get("shared_cli"):
                    # 普通执行共享同一透传监听；不能用第二个作业的来源重启或覆盖第一个作业。
                    shared_context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": ""}
                    current_context = self._network_runtime(row) / "context.json"
                    if current_context.exists() and _read_json(current_context).get("NETWORK_INSPECTION_MODE") != "passthrough":
                        raise RuntimeBusy("账号网络仍处于独占捕获模式")
                    atomic_json(current_context, shared_context)
                    self._configure_network_context(container, shared_context, reuse_passthrough=True,
                        require_reuse=len(self.environment_jobs(row["environment_id"])) > 1)
                else:
                    atomic_json(self._network_runtime(row) / "context.json", context)
                    self._configure_network_context(container, context)
                environment = cli_telemetry_environment(worker_env)
                environment.update(self.execution_environment(row))
                environment.update(V3_PERSISTENT_HOME="1", USE_SIDECAR_DNS="1", HOME="/home/node",
                    PATH=f"/cli/{worker_env['CLAUDE_CODE_VERSION']}/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                    QUOTA_SIGNAL_FILE=context.get("QUOTA_SIGNAL_FILE", ""), TMUX_TMPDIR=f"/run/v3/jobs/{handle}",
                    QUOTA_WARMUP="1" if inspection_mode == "quota" else "0",
                    NETWORK_INSPECTION_MODE=inspection_mode)
                if job.get("shared_cli"):
                    environment["CLAUDE_EXECUTION_SETTINGS"] = f"/run/v3/jobs/{handle}/settings.json"
                scenario_execution = scenario
                if manager and (project_context and project_context.get('plan_id') or scenario_execution):
                    if not job.get("shared_cli"):
                        raise ValueError("同会话项目计划需要支持定向控制的账号环境")
                    native = root / "home" / ".claude" / "projects" / encoded_project
                    workflow = manager.scenarios if scenario_execution else manager.plans
                    plan_config = workflow.execution_configuration(run_id, source,
                        int(task.get("quota_attempt") or 0), native, runtime_run / "project-plan-request.json",
                        controls / "project-plan-decision.json", cwd)
                    environment.update(PROJECT_PLAN_JSON=json.dumps(plan_config, ensure_ascii=False),
                        PROJECT_SESSION_ID=plan_config["session_id"], TASK_PROMPT=plan_config["prompt"])
                    if scenario_execution:
                        python_environment = self.prepare_scenario_python(row,run_id,container,manager=manager)
                        environment.update(TIMEOUT_SEC=str(max(0,int(plan_config['work_limit_sec']))), TIMEOUT_WRAPUP_SEC='0',
                            CLEAN_WORKSPACE_DEPS='0',PYTHONPATH=cwd+'/library:'+cwd+'/app:'+python_environment['site'])
                        environment['PATH'] = python_environment['bin']+':'+environment['PATH']
                    if plan_config["resume"]:
                        environment["RESUME_SESSION_ID"] = plan_config["session_id"]
                    else:
                        environment.pop("RESUME_SESSION_ID", None)
                if job.get("shared_cli"):
                    execution_command = ["python3", "-I", "/usr/local/bin/v3-cli-control", "supervise",
                        "--source", source, "--proof", f"/run/v3/jobs/{handle}/process.json",
                        "--ready", f"/controls/{handle}/start.json", "--result", f"/run/v3/jobs/{handle}/process-result.json",
                        "--", "bash", f"/run/v3/drivers/job-{handle}.sh"]
                else:
                    execution_command = ["setsid", "--wait", "bash", "-c",
                        f"echo $$ > /run/v3/jobs/{handle}/group.pid; exec bash /run/v3/drivers/job-{handle}.sh"]
                job.update(run_id=run_id, context=context, handle=handle, cwd=cwd,
                    network_inspection_mode=inspection_mode, tmux=f"claude-{run_id}",
                    tmux_socket=f"/run/v3/jobs/{handle}/tmux-1000/default", version=worker_env["CLAUDE_CODE_VERSION"])
                if self.execution_input is not None:
                    environment.update(self.execution_input(self, job, controls))
                ex = self.client.api.exec_create(container.id,
                    # setsid 默认可能先返回，必须让 exec 生命周期跟随真实 driver。
                    execution_command,
                    environment=environment, workdir=cwd)
                job['exec'] = ex['Id']
                self._save_execution(job)
                connection = self.database()
                try:
                    with connection:
                        connection.execute("UPDATE runs SET environment_id=?,environment_generation=?,execution_source=?,runtime_release=? WHERE id=?",
                            (row["environment_id"], row["generation"], source, role_release(self, row), run_id))
                finally:
                    connection.close()
                if (manager and project_context
                        and not manager.can_start(run_id)):
                    raise RuntimeBusy("项目启动前门禁已改变，保留现场等待恢复")
                self.authorize_input(job)
                self.client.api.exec_start(ex["Id"], detach=True)
                if job.get("shared_cli"):
                    self._attach_process(job, runtime_job / "process.json")
                    if scenario_execution and not defer_permission:
                        manager.scenarios.permit_start(run_id,source)
                    self.authorize_input(job)
                    if not defer_permission:
                        atomic_json(controls / "start.json", job["process"], 0o640)
                        os.chown(controls / "start.json", 0, 1000, follow_symlinks=False)
                return job["token"], job["token"]
            except Exception:
                self.cleanup(job["token"])
                raise

    def render_driver(self, run_id: str, handle: str, cwd: str, quota_identity: bool, capture: bool) -> str:
        """为私有评审生成与原账号相同的受控driver路径映射。

        :param run_id: 真实Run。
        :param handle: 精确source摘要。
        :param cwd: 该执行实际目录。
        :param quota_identity: 是否安装本地被动额度采集。
        :param capture: 是否保留捕获模式；评审固定False。
        :return: 未含凭据及隐藏输入的driver脚本。
        """
        script = Path(os.environ.get('V3_WORKER_SCRIPT', '/opt/v3/worker.sh')).read_text()
        script = script.replace("  Stop: [{matcher: '', hooks: [{type: 'command', command: 'date +%s >> /tmp/claude-stop-seen'}]}],\n", '')
        if quota_identity and not capture:
            script = script.replace('(.[0] | del(.hooks, .statusLine)) * .[1]', '(.[0] | del(.hooks)) * .[1]')
        for old, new in {
            '/workspace/.bench-status.json': f'/run/v3/runs/{run_id}/status.json',
            '/workspace/.bench-transcript.log': f'/run/v3/runs/{run_id}/transcript.log',
            '/workspace/.bench-session-baseline.json': f'/run/v3/runs/{run_id}/session-baseline.json',
            '/workspace/.bench-followups.json': f'/run/v3/runs/{run_id}/followups.json',
            '/workspace/.cc2api-oauth-refresh-request.json': f'/run/v3/runs/{run_id}/oauth-refresh-request.json',
            '/workspace/.cc2api-oauth-refresh-result.json': f'/run/v3/runs/{run_id}/oauth-refresh-result.json',
        }.items():
            script = script.replace(old, new)
        script = script.replace('-workspace', cwd.replace('/', '-'))
        script = script.replace('/workspace', cwd).replace('/tmp/', f'/run/v3/jobs/{handle}/')
        script = script.replace('/mnt/profile', '/run/v3/access')
        return script.replace("runuser -u '$CLAUDE_USER' -- env", "env PATH='$PATH'")

    def prepare_scenario_python(self, row: dict, run_id: str, container, *, manager=None) -> dict:
        """准备固定离线依赖，候选只读复用，venv不进入源码快照。

        :param row: 原账号环境。
        :param run_id: 新场景候选Run。
        :param container: 已核验固定CLI，用于确认Python版本。
        :param manager: 本次文件提供器，省略时沿用原中央项目管理器。
        :return: 该场景只读Python入口和共享依赖目录。
        """
        manager=manager if manager is not None else self.project_iterations
        context = manager.scenarios.context(run_id)
        library = manager._release(context['catalog_release_id'])
        project = library.projects[context['project_key']]
        profile = library.environments[project.manifest['environment']]
        observed = container.exec_run(['python3','-c','import platform;print(platform.python_version())'])
        if observed.exit_code:
            raise ProjectRuntimeError('python_probe_failed', '无法读取候选环境的 Python 版本', retryable=True)
        proof = check_python_runtime(profile, observed.output.decode().strip())
        from project_library import digest_json
        checksum = digest_json(profile)
        base = self._root(row) / 'cli/project-python' / checksum
        marker = self._root(row) / 'runtime/project-python' / (checksum+'.json')
        site = '/cli/project-python/' + checksum + '/site-packages'
        session_key = str(context['scenario_instance_id'])
        virtual = '/cli/project-python-sessions/' + session_key
        virtual_marker = self._root(row)/'runtime/project-python-sessions'/(session_key+'.json')
        if marker.exists():
            if _read_json(marker).get('profile_digest') != checksum or not (base/'site-packages').is_dir():
                raise ValueError('已准备离线依赖的版本证明缺失或冲突')
        else:
            wheels = base/'artifacts'
            wheels.mkdir(parents=True,exist_ok=True)
            for artifact in profile['artifacts']:
                source = library.root/'environments'/project.manifest['environment']/artifact['path']
                target = wheels/Path(artifact['path']).name
                if source.is_symlink() or library._artifact_digest(source) != artifact['digest']:
                    raise ValueError('离线依赖制品损坏')
                shutil.copyfile(source,target)
        network = role_container(self,row,'network')
        if not marker.exists():
            if (base/'site-packages').exists():
                shutil.rmtree(base/'site-packages')
            # pip --target 会先展开全部依赖，完整项目环境可能超过 network 的 64MiB 临时盘。
            # 暂存使用现有缓存下的 root 私有目录，成功或失败后清理，不放大角色资源。
            with TemporaryDirectory(prefix='.pip-install-', dir=base) as temporary:
                result = network.exec_run(['python3','-m','pip','install','--disable-pip-version-check','--no-index',
                    '--no-deps','--target',site,'--find-links','/cli/project-python/'+checksum+'/artifacts',*profile['requirements']],
                    environment={'TMPDIR':'/cli/project-python/'+checksum+'/'+Path(temporary).name})
            if result.exit_code:
                raise ValueError('候选离线Python依赖准备失败')
        atomic_json(marker, {'profile_digest': checksum, **proof})
        if not virtual_marker.exists():
            result = network.exec_run(['python3','-m','venv','--without-pip',virtual])
            if result.exit_code:
                raise ValueError('场景Python入口准备失败')
            directory = self._root(row)/'cli/project-python-sessions'/session_key/'lib'
            package_directory = next(directory.glob('python*/site-packages'))
            cwd = '/home/node/projects/'+Path(context['workspace_relative']).name
            (package_directory/'project-source.pth').write_text(cwd+'/library\n'+cwd+'/app\n'+site+'\n')
            atomic_json(virtual_marker,{'profile_digest':checksum,'scenario_id':context['scenario_instance_id']})
        elif _read_json(virtual_marker).get('profile_digest') != checksum:
            raise ValueError('场景Python入口环境摘要不符')
        return {'site':site,'bin':virtual+'/bin'}

    def _install_cli_quota(self, job: dict, cwd: str, flows: Path, identity: str | None) -> None:
        """为正式执行安装本地状态栏采集，先保存可跨重启恢复的原设置。

        :param job: 已领取的本代 CLI 执行
        :param cwd: 当前专属项目目录
        :param flows: 本代证据目录
        :param identity: 已登记额度游标的账号身份；未启用采集时为空
        :return: None
        """
        if not identity:
            return
        root = self._root(job["row"])
        relative = flows.relative_to(root / "flows")
        # 只赋予穿过本次路径的权限；UID1000 不获得父目录列表或私有 runtime 写权限。
        current = root / "flows"
        for part in (None, *relative.parts):
            if part is not None:
                current /= part
            if current.is_symlink():
                raise ValueError("额度采集目录不能是链接")
            current.chmod(0o710)
            os.chown(current, 0, 1000, follow_symlinks=False)
        directory = flows / "cli"
        if directory.is_symlink():
            raise ValueError("额度采集目录不能是链接")
        directory.mkdir(exist_ok=True, mode=0o700)
        os.chown(directory, 1000, 1000, follow_symlinks=False)
        settings = (root / job["settings_override"] if job.get("settings_override")
            else root / "home/.claude/settings.json")
        value = _read_json(settings) if settings.is_file() else {}
        original = value.get("statusLine")
        configuration = directory / "config.json"
        container_directory = "/flows/" + str(directory.relative_to(root / "flows"))
        command = "/usr/local/bin/v3-cli-quota --config " + shlex.quote(container_directory + "/config.json")
        if not job.get("shared_cli"):
            job["statusline_before"] = {"present": "statusLine" in value, "value": original}
            job["statusline_command"] = command
        self._save_execution(job)
        atomic_json(configuration, {"source": "cli:" + job["source"], "identity": identity, "cwd": cwd,
            "session_dir": "/home/node/.claude/projects/" + cwd.replace("/", "-"),
            "output": container_directory + "/cli-quota.jsonl", "started_at": time.time(),
            "previous_command": original.get("command") if isinstance(original, dict) else None})
        os.chown(configuration, 1000, 1000, follow_symlinks=False)
        value["statusLine"] = {**(original if isinstance(original, dict) else {}), "type": "command", "command": command}
        atomic_json(settings, value)
        os.chown(settings, 1000, 1000, follow_symlinks=False)

    def _restore_cli_quota(self, job: dict) -> None:
        """在进程收口后恢复本代状态栏设置，保留执行期间用户明确改写的配置。

        :param job: 本代执行或重启后恢复的执行记录
        :return: None
        """
        snapshot = job.get("statusline_before")
        if not snapshot:
            return
        root = self._root(job["row"])
        settings = root / (job.get("settings_override") or "home/.claude/settings.json")
        value = _read_json(settings) if settings.is_file() else {}
        current = value.get("statusLine")
        if not isinstance(current, dict) or current.get("command") != job.get("statusline_command"):
            return
        if snapshot["present"]:
            value["statusLine"] = snapshot["value"]
        else:
            value.pop("statusLine", None)
        atomic_json(settings, value)
        os.chown(settings, 1000, 1000, follow_symlinks=False)

    def _configure_network_context(self, container, context: dict, reuse_passthrough: bool = False,
                                   require_reuse: bool = False, *, row: dict | None = None) -> dict:
        """
        切换 CLI 网络监听并核对当前执行的模式与来源。

        :param container: 固定账号容器
        :param context: 当前执行的私有网络上下文
        :param reuse_passthrough: 是否先核对并复用已有透传监听
        :param require_reuse: 已有兄弟执行时禁止重启监听
        :param row: 恢复已停止 CLI 时使用已核对的环境行定位网络角色。
        :return: 已核对模式、来源和监听进程的网络确认。
        """
        mode = str(context.get("NETWORK_INSPECTION_MODE") or "passthrough")
        if mode not in NETWORK_INSPECTION_MODES:
            raise ValueError("网络检查模式不合法")
        if row is not None:
            network = self._network_container(row) if row.get('isolation_version') == ISOLATION_VERSION else container
            if network is None:
                raise ValueError('原网络监听尚无法定位，需先对账')
        else:
            network = (self._network_container(self._row_for_container(container))
                if container.labels.get("vibebench.isolation-version") == str(ISOLATION_VERSION) else container)
        command = ["/usr/local/bin/v3-network-context"]
        if reuse_passthrough:
            command.append("--reuse-passthrough")
        if require_reuse:
            command.append("--require-reuse")
        result = network.exec_run(command)
        if result.exit_code != 0:
            diagnostic = network_failure(result.output or '', str(context.get('QUOTA_SOURCE', '')))
            raise NetworkContextError(diagnostic)
        acknowledgement = network.exec_run(["cat", "/run/v3/context-ack.json"])
        if acknowledgement.exit_code != 0:
            raise ValueError("网络上下文确认不匹配")
        payload = json.loads(acknowledgement.output)
        if (payload.get("QUOTA_SOURCE") != context.get("QUOTA_SOURCE", "")
                or payload.get("NETWORK_INSPECTION_MODE") != mode
                or payload.get("process") != ("passthrough" if mode == "passthrough" else "recorder")):
            raise ValueError("网络上下文确认不匹配")
        return payload

    def wait_worker(self, container_id: str) -> int:
        """等待本次 exec，而非等待固定容器退出。

        :param container_id: 含本代执行来源的完整 token。
        :return: 本次 driver 的退出码
        """
        job = self.job_for_container(container_id)
        while True:
            state = self.client.api.exec_inspect(job["exec"])
            if not state.get("Running"):
                return int(state.get("ExitCode") if state.get("ExitCode") is not None else -1)
            if (job.get("shared_cli") or job.get('execution_role') in ('project-review', 'pi-capture')) and job.get("handle"):
                result = self._process_result(job)
                if result is not None and not result.get("cleaned"):
                    raise ValueError("本执行子进程未能完成定向收口")
            time.sleep(0.5)

    def _attach_process(self, job: dict, path: Path) -> None:
        deadline = time.monotonic() + 8
        while not path.is_file():
            if time.monotonic() >= deadline or not self.client.api.exec_inspect(job["exec"]).get("Running"):
                raise ValueError("CLI 监督进程未能发布启动证明")
            time.sleep(0.05)
        proof = _read_json(path)
        if (proof.get("schema") != 1 or proof.get("source") != job["source"]
                or type(proof.get("pid")) is not int or proof["pid"] <= 1
                or type(proof.get("started")) is not int or proof["started"] <= 0
                or proof.get("parent") != 0 or proof.get("uid") != 1000):
            raise ValueError("CLI 监督进程证明与本执行不符")
        job["process"] = proof
        observed = self.control_execution(job["token"], "inspect")
        if not observed.get("exists") or observed.get("started") != proof["started"]:
            raise ValueError("CLI 监督进程已经失效")
        # 先把可信内核身份保存在 CLI 不可写的控制端，再发布只读启动许可。
        job["process_permitted"] = True
        self._save_execution(job)

    def control_execution(self, token: str, operation: str) -> dict:
        """按已登记的内核身份暂停、恢复或清理单个 CLI 执行。

        :param token: 包含完整来源的执行 token。
        :param operation: inspect、freeze、resume 或 stop-job。
        :return: 受信任 helper 返回的内核状态；不能确认归属时拒绝。
        """
        if operation not in ("inspect", "freeze", "resume", "stop-job"):
            raise ValueError("不支持的 CLI 作业控制操作")
        job = self.job_for_container(token)
        proof = job.get("process")
        if (not job.get("shared_cli") and job.get('execution_role') not in ('project-review', 'pi-capture')) or not isinstance(proof, dict):
            raise ValueError("本执行缺少独立监督进程证明")
        container = self.reviews.container(job) if job.get('execution_role') == 'project-review' else self._container(job["row"])
        if operation == 'resume':
            self.authorize_input(job)
        answer = container.exec_run(["python3", "-I", "/usr/local/bin/v3-cli-control", operation,
            "--source", job["source"], "--pid", str(proof["pid"]), "--started", str(proof["started"])])
        if answer.exit_code:
            raise ValueError("CLI 作业控制失败或进程代次不符")
        observed = json.loads(answer.output)
        if not isinstance(observed, dict) or observed.get("source") != job["source"]:
            raise ValueError("CLI 作业控制返回了不同执行来源")
        return observed

    def _process_result(self, job: dict) -> dict | None:
        if not job.get("handle"):
            return None
        root = self.reviews.root_for_job(job) if job.get('execution_role') == 'project-review' else self._root(job['row'])
        path = root / "runtime/jobs" / job["handle"] / "process-result.json"
        if not path.is_file():
            return None
        result = _read_json(path)
        proof = job.get("process") or {}
        if any(result.get(key) != proof.get(key) for key in ("pid", "started", "source")):
            raise ValueError("CLI 清理结果与监督进程代次不符")
        return result

    def _cleanup_shared_job(self, job: dict, container) -> None:
        if job.get("exec") and not job.get("process"):
            root = self.reviews.root_for_job(job) if job.get('execution_role') == 'project-review' else self._root(job['row'])
            proof_path = root / "runtime/jobs" / job["handle"] / "process.json"
            if proof_path.is_file():
                self._attach_process(job, proof_path)
            elif self.client.api.exec_inspect(job["exec"]).get("Running"):
                raise ValueError("启动证明缺失，拒绝猜测或清理整个账号")
        if job.get("process"):
            observed = self.control_execution(job["token"], "stop-job")
            result = self._process_result(job)
            if not observed.get("cleaned") and not (result and result.get("cleaned") is True):
                raise ValueError("不能证明本执行子进程已经收口")
            deadline = time.monotonic() + 3
            while self.client.api.exec_inspect(job["exec"]).get("Running"):
                if time.monotonic() >= deadline:
                    raise ValueError("本执行的 Docker exec 尚未退出")
                time.sleep(0.05)
            answer = container.exec_run(["python3", "-I", "/usr/local/bin/v3-cli-control", "orphans"])
            if answer.exit_code or json.loads(answer.output).get("orphans"):
                raise ValueError("CLI 孤儿进程仍需对账，未清理兄弟执行")

    def register_exec(self, token: str, exec_id: str) -> None:
        """将交互执行句柄写入当前代次，支持重启后仅清理 CLI。

        :param token: 绑定执行来源的 token
        :param exec_id: Docker exec 标识
        :return: None
        """
        job = self.job_for_container(token)
        with self.environment_lock(job["row"]["environment_id"]):
            with self.lock:
                if not self._owns_job(job):
                    raise ValueError("执行代次已改变")
            job["exec"] = exec_id
            self._save_execution(job)

    def _finish_capture(self, job: dict, container) -> None:
        """收尾本代 Recorder 并保存真实结果，异常时保留证据和对账保护。

        :param job: 已停止 CLI 的本代捕获作业。
        :param container: 本账号固定 CLI 容器。
        :return: None；网络收口未确认时抛出异常。
        """
        relative = Path(job['capture_flows'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('捕获收尾目录不合法')
        directory = self._root(job['row']) / 'flows' / relative
        status = {'source': job['source'], 'state': 'stopping', 'updated_at': time.time()}
        atomic_json(directory / 'capture-status.json', status)
        try:
            idle = {'NETWORK_INSPECTION_MODE': 'passthrough', 'QUOTA_SOURCE': ''}
            atomic_json(self._network_runtime(job['row']) / 'context.json', idle)
            ack = self._configure_network_context(container, idle, row=job['row'])
            graceful = ack.get('previous_listener_graceful')
            status.update(state='closed' if graceful is True else 'partial', recorder_graceful=graceful)
        except Exception:
            status.update(state='error', message='Recorder 收尾尚未确认，已保留采集数据')
            raise
        finally:
            status['updated_at'] = time.time()
            atomic_json(directory / 'capture-status.json', status)

    def cleanup(self, container_id: str) -> None:
        """停止本代 driver/子进程并撤销诊断，保留固定容器。

        :param container_id: 带执行来源的完整 token；原始容器 ID 不触发清理
        :return: None
        """
        with self.lock:
            job = next((job for job in self.jobs.values() if job["token"] == container_id), None)
        if not job:
            return
        with self.environment_lock(job["row"]["environment_id"]):
            with self.lock:
                if not self._owns_job(job):
                    return
            commit_path = self._root(job["row"]) / "runtime" / "login-commit.json"
            if commit_path.exists() and _read_json(commit_path).get("phase") != "mirrored":
                raise ValueError("重授权提交结果尚未确认，必须先对账")
            container = self.reviews.container(job, missing_ok=True) if job.get('execution_role') == 'project-review' else self._container(job["row"])
            try:
                if job.get("shared_cli") or job.get('execution_role') in ('project-review', 'pi-capture'):
                    if job.get('execution_role') == 'project-review':
                        if container is not None:
                            container.reload()
                            if container.status == 'running':
                                try:
                                    self._cleanup_shared_job(job,container)
                                except Exception:
                                    # 私有容器只含本作业；完整停止其PID命名空间仍能证明没有遗留进程。
                                    pass
                        self.reviews.stop_container(job)
                    elif container is not None:
                        self._cleanup_shared_job(job, container)
                    if job.get('execution_role') == 'pi-capture' and job.get('capture_flows'):
                        self._finish_capture(job, container)
                    self.release(job)
                    if job.get('execution_role') == 'project-review' and container is not None:
                        try:
                            container.remove()
                        except Exception:
                            # 全部进程已退出才能释放；删除失败只保留精确标签供后续GC。
                            pass
                    return
                if job.get("tmux"):
                    container.exec_run(["tmux", "-S", job["tmux_socket"], "kill-server"])
                    processes = container.exec_run(["pgrep", "-f", job["tmux_socket"]])
                    if processes.exit_code == 0:
                        raise ValueError("登录进程尚未收口")
                if job.get("exec"):
                    inspected = self.client.api.exec_inspect(job["exec"])
                    if inspected.get("Running"):
                        pid_path = (self._root(job["row"]) / "runtime/jobs" / job['handle'] / "group.pid"
                            if job["row"].get("isolation_version") == ISOLATION_VERSION
                            else self._cli_runtime(job["row"]) / f"job-{job['handle']}.pid")
                        pid = int(pid_path.read_text().strip())
                        if pid > 1:
                            container.exec_run(["kill", "-TERM", "--", f"-{pid}"])
                        else:
                            raise ValueError("执行进程组不合法，拒绝清理其它进程")
                        deadline = time.monotonic() + 10
                        while self.client.api.exec_inspect(job["exec"]).get("Running") and time.monotonic() < deadline:
                            time.sleep(0.1)
                        if self.client.api.exec_inspect(job["exec"]).get("Running"):
                            container.exec_run(["kill", "-KILL", "--", f"-{pid}"])
                            deadline = time.monotonic() + 3
                            while self.client.api.exec_inspect(job["exec"]).get("Running") and time.monotonic() < deadline:
                                time.sleep(0.1)
                            if self.client.api.exec_inspect(job["exec"]).get("Running"):
                                raise ValueError("执行未完成收口，禁止下一 CLI 作业")
                # 一个账号只有一个 CLI 执行，收口该 UID 的全部子进程，防止项目服务器遗留。
                if job["row"].get("isolation_version") == ISOLATION_VERSION:
                    result = container.exec_run(["python3", "-I", "/usr/local/bin/v3-cli-control", "stop"])
                    if result.exit_code:
                        raise ValueError("账号子进程尚未完成收口，禁止下一 CLI 作业")
                else:
                    container.exec_run(["pkill", "-TERM", "-u", "1000"])
                    deadline = time.monotonic() + 3
                    while container.exec_run(["pgrep", "-u", "1000"]).exit_code == 0 and time.monotonic() < deadline:
                        time.sleep(0.1)
                    container.exec_run(["pkill", "-KILL", "-u", "1000"])
                    if container.exec_run(["pgrep", "-u", "1000"]).exit_code == 0:
                        raise ValueError("账号子进程尚未完成收口，禁止下一 CLI 作业")
                if job.get('capture_flows'):
                    self._finish_capture(job, container)
                else:
                    idle_context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": ""}
                    atomic_json(self._network_runtime(job["row"]) / "context.json", idle_context)
                    self._configure_network_context(container, idle_context)
                if "hooks_before" in job:
                    settings = self._root(job["row"]) / "home" / ".claude" / "settings.json"
                    value = _read_json(settings) if settings.exists() else {}
                    if job["hooks_before"] is None:
                        value.pop("hooks", None)
                    else:
                        value["hooks"] = job["hooks_before"]
                    atomic_json(settings, value)
                    os.chown(settings, 1000, 1000, follow_symlinks=False)
                if job.get("tmux") and job.get("home", "/home/node") != "/home/node" and job["account"].get("cc2api_account_id") is not None:
                    # RT 必须在释放排他门禁前销毁，避免普通 CLI 形成第二条刷新链。
                    shutil.rmtree(self._root(job["row"]) / "home" / ".v3-login" / job["tmux"], ignore_errors=False)
                self.release(job)
            except Exception:
                try:
                    self._isolate_job(job)
                finally:
                    with self.lock:
                        if job.get('execution_role')!='project-review':
                            self._remove_job(job)
                raise

    def execution_flows(self, account: dict, source: str, flows: Path) -> Path:
        """取得固定证据组内的分代目录，额度恢复不改写兼容入口。

        :param account: 当前账号
        :param source: 当前 run/续聊执行来源
        :param flows: 账号下原 run/续聊的兼容目录
        :return: Recorder 与额度游标共同使用的本代本地目录
        """
        relative = flows.relative_to(self.data / "flows" / account["name"])
        if ".." in relative.parts or not relative.parts:
            raise ValueError("证据目录不属于当前账号")
        row = self._row(account["name"], account["id"])
        with self.environment_lock(row["environment_id"]):
            group = self._root(row) / "flows" / ("group-" + hashlib.sha256(str(relative).encode()).hexdigest()[:20])
            group.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._link_directory(flows, group)
            # 保留每代原生 flow，不能用复制或共享文件让新 Recorder 覆盖旧证据。
            execution = group / "executions" / hashlib.sha256(source.encode()).hexdigest()[:20]
            execution.mkdir(parents=True, exist_ok=True, mode=0o700)
            return execution

    @staticmethod
    def _link_directory(path: Path, destination: Path) -> None:
        """将 v3 兼容入口固定到唯一数据目录，禁止改写指向其它目录的链接。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            if path.resolve() != destination.resolve():
                raise ValueError("数据目录绑定冲突")
            return
        if path.exists():
            shutil.copytree(path, destination, dirs_exist_ok=True)
            shutil.rmtree(path)
        path.symlink_to(os.path.relpath(destination, path.parent), target_is_directory=True)

    def set_project_iterations(self, manager) -> None:
        """接入持久项目归属解析器，不改变普通运行路径。

        :param manager: 项目迭代管理器。
        :return: None。
        """
        self.project_iterations = manager
        manager.review_admission = self.reviews.admission

    def _project_view(self, row: dict, run_id: str, *, manager=None) -> str:
        """
        为 run 创建不暴露内部 ID 的固定容器项目别名。

        :param row: 固定环境行
        :param run_id: 内部运行 ID
        :param manager: 本次执行的项目提供器，省略时沿用原中央管理器
        :return: 容器内项目 cwd
        """
        manager = manager if manager is not None else self.project_iterations
        root = self._root(row)
        if (manager and manager.run_context(run_id)
                and not manager.can_start(run_id)):
            raise RuntimeBusy("项目环境准备后需等待运行窗口、额度或批次恢复")
        project = manager.prepare_workspace(row, run_id, root) if manager else None
        alias = project[0] if project else ordinary_run_alias(row["environment_id"], run_id)
        if project:
            session_directory = root / "home" / ".claude" / "projects" / f"/home/node/projects/{alias}".replace("/", "-")
            manager.record_native_start(run_id, session_directory)
        projects = root / "projects"
        compatibility_root = root / "workspaces"
        projects.mkdir(parents=True, exist_ok=True)
        compatibility_root.mkdir(parents=True, exist_ok=True)
        os.chown(projects, 1000, 1000, follow_symlinks=False)
        view = projects / alias
        if view.is_symlink():
            raise ValueError("项目物理目录不能是符号链接")
        compatibility = compatibility_root / run_id
        if compatibility.is_symlink():
            if compatibility.resolve() != view.resolve():
                raise ValueError("项目兼容入口绑定冲突")
        elif view.exists():
            if compatibility.exists() and any(compatibility.iterdir()):
                raise ValueError("项目别名与旧工作目录同时存在")
            if compatibility.exists():
                compatibility.rmdir()
            compatibility.symlink_to(os.path.relpath(view, compatibility.parent), target_is_directory=True)
        elif compatibility.exists():
            # 实际 cwd 必须位于匿名目录；保留 run ID 路径只供宿主兼容读取。
            compatibility.rename(view)
            compatibility.symlink_to(os.path.relpath(view, compatibility.parent), target_is_directory=True)
        else:
            view.mkdir(mode=0o755)
            os.chown(view, 1000, 1000, follow_symlinks=False)
            compatibility.symlink_to(os.path.relpath(view, compatibility.parent), target_is_directory=True)
        cwd = f"/home/node/projects/{alias}"
        configuration = self._root(row) / "home" / ".claude.json"
        if configuration.is_file():
            value = _read_json(configuration)
            projects = value.get("projects") if isinstance(value.get("projects"), dict) else {}
            project = projects.get(cwd) if isinstance(projects.get(cwd), dict) else {}
            # 这里只信任本系统为当前任务创建的专属目录，避免首屏确认吞掉原题。
            value["projects"] = {**projects, cwd: {**project, "hasTrustDialogAccepted": True}}
            atomic_json(configuration, value)
            os.chown(configuration, 1000, 1000, follow_symlinks=False)
        return cwd

    def _session_view(self, row: dict, run_id: str, cwd: str | None = None) -> None:
        """
        把持久 HOME 的 Claude session 映射到历史 workspace 兼容视图。

        :param row: 固定环境行
        :param run_id: 内部运行 ID
        :param cwd: 当前容器项目目录
        :return: None
        """
        home = self._root(row) / "home"
        project_key = (cwd or f"/workspaces/{run_id}").replace("/", "-")
        project = home / ".claude" / "projects" / project_key
        project.mkdir(parents=True, exist_ok=True)
        os.chown(project, 1000, 1000, follow_symlinks=False)
        for parent in (project.parent, project.parent.parent):
            os.chown(parent, 1000, 1000, follow_symlinks=False)

        # 旧兼容层曾把 .claude-home 写进项目树；只移除本系统创建且仍指向当前 session 的链接。
        legacy_home = self._root(row) / "workspaces" / run_id / ".claude-home"
        # 此目录仅为旧 Runner 遗留；只清空目录，不跟随用户链接或删除内容。
        if legacy_home.is_symlink() or (legacy_home / "projects").is_symlink():
            return
        legacy_view = legacy_home / "projects" / "-workspace"
        if legacy_view.is_symlink() and legacy_view.resolve() == project.resolve():
            legacy_view.unlink()
            for directory in (legacy_view.parent, legacy_home):
                try:
                    directory.rmdir()
                except OSError:
                    break
        try:
            legacy_home.rmdir()
        except OSError:
            pass

    def run_session_path(self, run_id: str) -> Path:
        """
        解析 v3 run 的持久 Claude 主 session 目录。

        :param run_id: runs.id
        :return: 固定 HOME 下不进入项目树的 session 目录
        """
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("运行 ID 不合法")
        if self.reviews.is_review(run_id):
            return self.reviews.root_for_run(run_id) / 'home/.claude/projects/-home-node-review'
        connection = self.database()
        try:
            record = connection.execute("SELECT environment_id FROM runs WHERE id=?", (run_id,)).fetchone()
            row = connection.execute(
                "SELECT * FROM account_environments WHERE environment_id=?",
                (record["environment_id"],),
            ).fetchone() if record and record["environment_id"] else None
        finally:
            connection.close()
        if not row:
            return self.data / "missing-run-session" / run_id
        row = dict(row)
        context = self.project_iterations.run_context(run_id) if self.project_iterations else None
        if context and not context["workspace_relative"]:
            return self.data / "missing-run-session" / run_id
        alias = self.project_iterations.workspace_alias(row, run_id) if context else None
        alias = alias or ordinary_run_alias(row["environment_id"], run_id)
        project_key = f"/home/node/projects/{alias}".replace("/", "-")
        return self._root(row) / "home" / ".claude" / "projects" / project_key

    def run_workspace_path(self, run_id: str) -> Path:
        """按数据库归属解析普通运行的物理工作区，不经过兼容链接。

        :param run_id: 已有普通运行的标识。
        :return: 该环境下的专属物理项目目录；不存在时返回缺失路径。
        """
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("运行 ID 不合法")
        connection = self.database()
        try:
            record = connection.execute("SELECT environment_id FROM runs WHERE id=?", (run_id,)).fetchone()
            row = connection.execute("SELECT * FROM account_environments WHERE environment_id=?",
                (record["environment_id"],)).fetchone() if record and record["environment_id"] else None
        finally:
            connection.close()
        if not row:
            return self.data / "missing-run-workspace" / run_id
        alias = ordinary_run_alias(row["environment_id"], run_id)
        return self._root(dict(row)) / "projects" / alias

    def run_artifact_path(self, run_id: str, name: str) -> Path:
        """
        解析 v3 run 的受限状态或 transcript 文件。

        :param run_id: runs.id
        :param name: 状态、transcript、阶段或既有受限控制文件名。
        :return: 环境 runtime 下的文件路径
        """
        if name not in {"status.json", "transcript.log", "session-baseline.json", "followups.json",
                "project-plan-request.json", "project-plan-state.json", "project-work.json", "oauth-refresh-request.json", "oauth-refresh-result.json"}:
            raise ValueError("运行产物名称不合法")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("运行 ID 不合法")
        if self.reviews.is_review(run_id):
            return self.reviews.root_for_run(run_id) / 'runtime/runs' / run_id / name
        connection = self.database()
        try:
            row = connection.execute("SELECT environment_id FROM runs WHERE id=?", (run_id,)).fetchone()
        finally:
            connection.close()
        if not row or not row["environment_id"]:
            return self.data / "missing-run-artifact" / run_id / name
        return self.data / "environments" / row["environment_id"] / "runtime" / "runs" / run_id / name

    @contextmanager
    def rollout_capacity(self, row: dict):
        """保留正在滚动的单账号容量。@param row 已持有其生命周期锁的环境。@return 可在全局容量锁之外重建的上下文。"""
        identifier = row['environment_id']
        with self.capacity_lock:
            self._make_room(row, allow_eviction=False)
            self.rollout_capacity_reservations.add(identifier)
        try:
            yield
        finally:
            with self.capacity_lock:
                self.rollout_capacity_reservations.remove(identifier)

    def _make_room(self, requested: dict, *, allow_eviction: bool = True) -> None:
        active_environments = active_account_environments(self.client, self.deployment, self.node_key)
        active_environments.update(self.rollout_capacity_reservations)
        if requested["environment_id"] in active_environments or len(active_environments) < self.limit:
            return
        if not allow_eviction:
            raise RuntimeCapacityUnavailable("后台预启动跳过：当前没有空余账号环境容量")
        connection = self.database()
        try:
            rows = [dict(row) for row in connection.execute("SELECT * FROM account_environments")]
            for row in rows:
                if row["environment_id"] == requested["environment_id"]:
                    continue
                guard = self.environment_lock(row["environment_id"])
                # 不等待另一个正在准备的账号锁，避免两个环境相互等待资源预算。
                if not guard.acquire(blocking=False):
                    continue
                try:
                    with self.lock:
                        busy = self.environment_jobs(row["environment_id"])
                    if busy or row["environment_id"] not in active_environments:
                        continue
                    from agy_environment import lookup_environment, maintenance as agy_maintenance
                    agy = lookup_environment(self, row['environment_id'])
                    if agy:
                        try:
                            agy_maintenance(self, agy, 'stop')
                            return
                        except (ValueError, RuntimeError, OSError):
                            continue
                    account = connection.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
                    account = dict(account) if account else {"name": row["name"]}
                    try:
                        job = self.claim(row, account, f"idle:{uuid.uuid4().hex}", idle_only=True, exclusive=True)
                    except (ValueError, RuntimeError):
                        continue
                    self._stop_environment(row)
                    self._update(row, state="stopped")
                    (self._root(row) / "runtime" / "execution.json").unlink(missing_ok=True)
                    self._lease(job, "release")
                    with self.lock:
                        self._remove_job(job)
                    return
                finally:
                    guard.release()
        finally:
            connection.close()
        raise ValueError("已达到 v3 活跃环境预算且没有可停止的空闲账号")

    def begin_login(self, sid: str, account: dict, version: str, force: bool) -> tuple[dict, object, Path, str]:
        """在固定环境创建 tmux 登录；重授权使用同环境内的暂存 HOME。

        :param sid: 登录会话 ID
        :param account: 账号草稿或已存在账号
        :param version: 精确 CLI 版本
        :param force: 是否保护旧凭据
        :return: 环境、容器、登录 profile、本次 HOME
        """
        with self._cli_setup(account, f"login:{sid}", version, exclusive=True,
            allow_inactive_login=force and account.get("cc2api_account_id") is not None) as (row, container, job):
            idle_context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": f"login:{sid}"}
            atomic_json(self._network_runtime(row) / "context.json", idle_context)
            self._configure_network_context(container, idle_context)
            home = self._root(row) / "home"
            cli_home = "/home/node"
            if force:
                staged = home / ".v3-login" / sid
                staged_descriptor = _directory_fd(staged, create=True)
                os.close(staged_descriptor)
                for source in (home / ".claude.json", home / ".claude" / "settings.json"):
                    if source.exists():
                        target = staged / (".claude.json" if source.name == ".claude.json" else ".claude/settings.json")
                        atomic_json(target, _read_json(source))
                top = staged / ".claude.json"
                if top.exists():
                    configuration = _read_json(top)
                    # 只保留设备与本地设置；新身份必须由本次 CLI 登录重新写出。
                    configuration.pop("oauthAccount", None)
                    atomic_json(top, configuration)
                home = staged
                cli_home = f"/home/node/.v3-login/{sid}"
            profile = home / ".claude"
            profile.mkdir(exist_ok=True)
            for current, dirs, files in os.walk(home if force else profile):
                os.chown(current, 1000, 1000, follow_symlinks=False)
                for name in files:
                    os.chown(Path(current) / name, 1000, 1000, follow_symlinks=False)
            if force:
                os.chown(home.parent, 1000, 1000, follow_symlinks=False)
            socket_path = f"/tmp/v3-login-{sid}.sock"
            command = ["env", f"HOME={cli_home}",
                f"PATH=/cli/{version}/node_modules/.bin:/usr/local/bin:/usr/bin:/bin",
                *(f"{key}={value}" for key, value in self.execution_environment(row).items()),
                "claude", "auth", "login"]
            try:
                job.update(tmux=sid, tmux_socket=socket_path, home=cli_home, version=version)
                self._save_execution(job)
                result = container.exec_run(["tmux", "-S", socket_path, "new-session", "-d", "-s", sid,
                    "-x", "120", "-y", "36", shlex.join(command) + "; sleep 86400"])
                if result.exit_code:
                    raise ValueError("tmux 登录启动失败")
                return row, container, profile, cli_home
            except Exception:
                self.release(job)
                raise

    @staticmethod
    def cli_command(command: list[str]) -> list[str]:
        """保留实际 argv；普通用户与能力边界由整个 CLI 容器提供。

        :param command: 实际 argv
        :return: 不经过字符串拼接的命令副本
        """
        return list(command)

    def exec_cli(self, container_id: str, command: list[str], home: str, version: str):
        """在 passthrough 网络中执行短期 CLI 子命令。

        :param container_id: 本部署固定容器
        :param command: CLI argv
        :param home: 当前执行 HOME
        :param version: 精确版本
        :return: Docker ExecResult
        """
        job = self.job_for_container(container_id)
        self.authorize_input(job)
        return self._container(job["row"]).exec_run(self.cli_command(command),
            environment={"HOME": home, "PATH": f"/cli/{version}/node_modules/.bin:/usr/local/bin:/usr/bin:/bin",
                **self.execution_environment(job["row"])},
            workdir=home)

    def job_for_container(self, container_id: str) -> dict:
        """按容器或执行 token 找当前执行；异步回调必须传入带来源的 token。

        :param container_id: 固定容器 ID
        :return: 当前执行句柄
        """
        with self.lock:
            jobs = [job for job in self.jobs.values() if job["token"] == container_id
                or (":" not in container_id and job["row"]["container_id"] == container_id)]
        if len(jobs) != 1:
            raise ValueError("账号执行已过期")
        return jobs[0]

    def commit_login(self, session, account_id: int) -> None:
        """提交暂存登录配置，并把环境绑定到不可变账号 ID。

        :param session: 已通过登录校验的 LoginSession
        :param account_id: bench 账号 ID
        :return: None
        """
        job = self.job_for_container(self.execution_token(session.worker_id, f"login:{session.sid}"))
        row = self._row(session.name, account_id)
        self._publish_login_home(row, session.profile_dir)
        job["row"] = row

    def _publish_login_home(self, row: dict, profile: Path) -> None:
        """发布本次已核对的登录文件，恢复时可消费原私有冻结副本。"""
        destination = self._root(row) / "home"
        for relative in (".claude.json", ".claude/.credentials.json", ".claude/settings.json"):
            source = profile.parent / relative
            target = destination / relative
            if source.exists() and source.resolve() != target.resolve():
                atomic_json(target, _read_json(source))
                os.chown(target, 1000, 1000, follow_symlinks=False)
        if row["state"] == "profile_reauth":
            self._update(row, state="ready")

    def login_commit_context(self, session) -> dict:
        """取得本次登录的固定环境和受控提交记录位置。

        :param session: 当前登录会话
        :return: 环境、租约与 root 私有记录路径
        """
        job = self.job_for_container(self.execution_token(session.worker_id, f"login:{session.sid}"))
        return {"environment_id": job["row"]["environment_id"], "generation": job["row"]["generation"],
            "lease": dict(job["lease"] or {}), "path": self._root(job["row"]) / "runtime" / "login-commit.json"}

    def capture_login_pane(self, session) -> str:
        """读取原 tmux 的有界输出，浏览器断线不会丢失授权链接。

        :param session: 当前登录会话
        :return: 仅供链接提取的屏幕文本，不记录终端全文
        """
        job = self.job_for_container(self.execution_token(session.worker_id, f"login:{session.sid}"))
        result = self._container(job["row"]).exec_run(["tmux", "-S", job["tmux_socket"],
            "capture-pane", "-p", "-J", "-S", "-200"])
        if result.exit_code:
            raise ValueError("登录终端已结束")
        return result.output[-65536:].decode("utf-8", errors="replace")

    def login_terminal_alive(self, session) -> bool:
        """区分仍等待授权的 CLI 与用于保留屏幕的 sleep。

        :param session: 当前登录会话
        :return: CLI/tmux 尚未结束时为 True
        """
        job = self.job_for_container(self.execution_token(session.worker_id, f"login:{session.sid}"))
        result = self._container(job["row"]).exec_run(["tmux", "-S", job["tmux_socket"],
            "display-message", "-p", "-t", session.sid, "#{pane_current_command}"])
        return result.exit_code == 0 and result.output.strip() != b"sleep"

    def send_login_code(self, session, request_id: str, code: str) -> None:
        """经 stdin 向原登录 tmux 投递一次授权码；调用方持有 owner 锁。

        :param session: 当前登录会话
        :param request_id: 已校验的无秘密请求标识
        :param code: 已校验的完整授权码，仅用于 stdin
        :return: None；投递前拒绝为 ValueError，投递结果未知为 RuntimeError
        """
        token = self.execution_token(session.worker_id, f"login:{session.sid}")
        job = self.job_for_container(token)
        with self.environment_lock(job["row"]["environment_id"]):
            if self.job_for_container(token) is not job or job.get("heartbeat_failed"):
                raise ValueError("原登录执行已失效，请刷新状态")
            row = job["row"]
            connection = self.database()
            try:
                current = connection.execute("SELECT * FROM account_environments WHERE environment_id=?", (row["environment_id"],)).fetchone()
            finally:
                connection.close()
            proof = _read_json(self._root(row) / "runtime" / "execution.json")
            if (not current or current["generation"] != row["generation"] or current["container_id"] != session.worker_id
                or current["state"] in ("reconcile", "cli_reconcile") or proof.get("source") != f"login:{session.sid}"
                or proof.get("generation") != row["generation"] or proof.get("container_id") != session.worker_id
                or proof.get("tmux") != session.sid or proof.get("tmux_socket") != job.get("tmux_socket")
                or job.get("tmux") != session.sid or session.phase != "authorizing" or not self.login_terminal_alive(session)):
                raise ValueError("原登录终端或环境已改变，请重新检查登录状态")
            container = self._container(row)
            command = ["tmux", "-S", job["tmux_socket"]]
            stream = None
            try:
                # code 不进入 argv 或文件；半关闭 stdin 让 load-buffer 确认 EOF 后再 paste。
                execution = self.client.api.exec_create(container.id,
                    command + ["load-buffer", "-b", request_id, "-"], stdin=True, tty=False)
                stream = self.client.api.exec_start(execution["Id"], socket=True, tty=False)
                raw = getattr(stream, "_sock", None) or stream
                raw.settimeout(5)
                raw.sendall(code.encode("utf-8"))
                raw.shutdown(SHUT_WR)
                while raw.recv(4096):
                    pass
                inspected = self.client.api.exec_inspect(execution["Id"])
                if inspected.get("Running") or inspected.get("ExitCode") != 0:
                    raise RuntimeError("输入缓冲结果未确认")
                result = container.exec_run(command + ["paste-buffer", "-b", request_id, "-t", session.sid])
                if result.exit_code:
                    raise RuntimeError("终端投递结果未确认")
                result = container.exec_run(command + ["send-keys", "-t", session.sid, "Enter"])
                if result.exit_code:
                    raise RuntimeError("终端确认结果未确认")
            except Exception:
                # paste/Enter 可能已发生，任何错误均不能驱动自动重放。
                raise RuntimeError("发送结果未知，请查询回执和 CLI 状态，勿重复发送") from None
            finally:
                try:
                    try:
                        if stream is not None:
                            stream.close()
                    finally:
                        result = container.exec_run(command + ["delete-buffer", "-b", request_id])
                        if result.exit_code:
                            raise RuntimeError("临时输入清理未确认")
                except Exception:
                    # 清理也发生在可能投递之后，不能被外层误判为“尚未发送”。
                    raise RuntimeError("临时输入清理未确认，请检查环境，勿重复发送") from None

    def recover_login(self, sid: str, account: dict, version: str, home: str) -> tuple[dict, object]:
        """认领重启后保留的产物，只检查认证，不伪造旧 tmux。

        :param sid: 新的维护会话 ID
        :param account: 原草稿配置
        :param version: 原 CLI 版本
        :param home: 已校验的原容器 HOME
        :return: 原环境与容器
        """
        with self._cli_setup(account, f"login:{sid}", version, exclusive=True) as (row, container, job):
            idle_context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": f"login:{sid}"}
            atomic_json(self._network_runtime(row) / "context.json", idle_context)
            self._configure_network_context(container, idle_context)
            job.update(home=home, version=version)
            if account.get('id') is None:
                # 草稿恢复只认领认证检查；明确用途使重启后停止无需构造虚假的旧tmux。
                job['execution_role']='draft-login-recovery'
            self._save_execution(job)
            return row, container

    def finish_bound_login(self, record: dict, snapshot: dict) -> None:
        """镜像已确认的权威凭据，主 HOME 永远不发布 RT。

        :param record: root 私有的已验证提交记录
        :param snapshot: cc2api 同一账号当前凭据
        :return: None；任何不完整写入保留记录供重试
        """
        connection = self.database()
        try:
            existing = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (record["account_id"],)).fetchone()
        finally:
            connection.close()
        if not existing or existing["name"] != record["name"] or existing["cc2api_account_id"] != record["cc2api_account_id"]:
            raise ValueError("重授权的原关联账号已改变")
        account = dict(existing)
        row = self._row(account["name"], account["id"])
        if row["environment_id"] != record["environment_id"] or snapshot.get("account_id") != account["cc2api_account_id"]:
            raise ValueError("重授权环境或凭据归属不匹配")
        profile = self.data / "profiles" / account["name"]
        credentials_path = profile / ".credentials.json"
        credentials = _read_json(credentials_path)
        oauth = credentials.get("claudeAiOauth")
        if not isinstance(oauth, dict) or any(not isinstance(snapshot.get(key), str) or not snapshot[key]
            for key in ("access_token", "refresh_token")) or type(snapshot.get("expires_at")) is not int:
            raise ValueError("权威凭据不完整，重授权尚未完成")
        oauth.update(accessToken=snapshot["access_token"], refreshToken=snapshot["refresh_token"], expiresAt=snapshot["expires_at"])
        atomic_json(credentials_path, credentials)
        os.chown(credentials_path, 1000, 1000, follow_symlinks=False)
        home = self._root(row) / "home"
        identity = record["identity"]
        for top in (profile / ".claude.json", home / ".claude.json"):
            value = _read_json(top) if top.exists() else {}
            oauth_account = value.setdefault("oauthAccount", {})
            # 只更新经验证的登录身份，保留 userID 等原设备字段与本地配置。
            for source, target in (("email", "emailAddress"), ("account_uuid", "accountUuid"), ("organization_uuid", "organizationUuid")):
                if identity.get(source):
                    oauth_account[target] = identity[source]
            atomic_json(top, value)
            os.chown(top, 1000, 1000, follow_symlinks=False)
        self.sync_credentials(row, account)
        record["phase"] = "mirrored"
        atomic_json(self._root(row) / "runtime" / "login-commit.json", record)

    def begin_continue(self, account: dict, run: dict, sid: str, context: dict, flows: Path) -> tuple[str, str]:
        """在原工作目录领取续聊，不复制整个账号 HOME。

        :param account: 当前账号
        :param run: 原 run 快照
        :param sid: 续聊会话
        :param context: 被动额度上下文
        :param flows: 当前续聊证据目录
        :return: 当前执行 token 的兼容二元组
        """
        version = run.get("claude_code_version") or os.environ.get("CLAUDE_CODE_VERSION", "2.1.354")
        with self._cli_setup(account, context["QUOTA_SOURCE"], version) as (row, container, job):
            try:
                self.sync_credentials(row, account)
                cwd = self._project_view(row, run["id"])
                self._session_view(row, run["id"], cwd)
                handle = hashlib.sha256(context["QUOTA_SOURCE"].encode()).hexdigest()[:20]
                root = self._root(row)
                runtime_job = root / 'runtime/jobs' / handle
                runtime_job.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chown(runtime_job, 1000, 1000, follow_symlinks=False)
                flow_directory = self.execution_flows(account, context["QUOTA_SOURCE"], flows)
                flow_path = "/flows/" + str(flow_directory.relative_to(root / "flows"))
                control = root / "controls" / handle
                control.mkdir(parents=True, exist_ok=True, mode=0o750)
                self._link_directory(self.data / "quota-controls" / run["id"] / handle, control)
                context = dict(context, STATS_FILE=f"{flow_path}/stats.jsonl",
                    QUOTA_SIGNAL_FILE=f"/controls/{handle}/pause.json",
                    QUOTA_STATE_FILE=f"/quota-accounts/{account['id']}/state.json",
                    QUOTA_OBSERVATIONS_FILE=f"{flow_path}/passive-quota.jsonl",
                    QUOTA_CREDENTIALS_FILE="/run/v3/access/.credentials.json",
                    NETWORK_INSPECTION_MODE="capture" if run.get("capture_full_http") else "passthrough")
                if not run.get("capture_full_http"):
                    self._install_cli_quota(job, cwd, flow_directory, context.get("QUOTA_IDENTITY"))
                if run.get("capture_full_http"):
                    context.update(CAPTURE_FULL_HTTP="1", SAVE_FULL_FLOWS="1",
                        CAPTURE_FILE=f"{flow_path}/http_capture.jsonl", CAPTURE_INDEX_FILE=f"{flow_path}/capture_index.json")
                    context['CAPTURE_CONTEXT'] = capture_context_json(context['QUOTA_SOURCE'], version,
                        run_id=run['id'], version_source=run.get('claude_code_version_source'))
                atomic_json(self._network_runtime(row) / "context.json", context)
                self._configure_network_context(container, context)
                job.update(run_id=run["id"], handle=handle, version=version, cwd=cwd,
                    network_inspection_mode=context["NETWORK_INSPECTION_MODE"])
                self._save_execution(job)
                return job["token"], job["token"]
            except Exception:
                self.cleanup(job["token"])
                raise

    def reprofile_blocker(self, row: dict) -> str | None:
        """
        判断 legacy 环境是否可以安全旋转到 profile v2。

        :param row: account_environments 行
        :return: 可校正时为 None，否则返回稳定阻塞原因
        """
        if row.get("account_id") is None:
            return "未提交登录草稿不能校正正式账号画像"
        fingerprint = json.loads(row["fingerprint_json"])
        if int(fingerprint.get("profile_version") or 1) >= 2:
            return "账号已经使用固定 profile v2，禁止再次旋转设备画像"
        with self.lock:
            if self.environment_jobs(row["environment_id"]):
                return "环境仍有活动 CLI 作业"
        connection = self.database()
        try:
            account = connection.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
            if not account:
                return "环境没有可用正式账号"
            if account["cc2api_account_id"] is not None:
                return "账号已绑定 cc2api，请先解除绑定"
            tables = {item["name"] for item in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("tasks", "runs"):
                if table in tables and connection.execute(
                    f"SELECT 1 FROM {table} WHERE account_id=? LIMIT 1", (row["account_id"],)
                ).fetchone():
                    return "账号已有任务或运行历史，禁止旋转设备画像"
        finally:
            connection.close()
        root = self._root(row)
        if (root / "runtime" / "identity.json").exists():
            return "环境已经观测设备身份，禁止旋转"
        if any((root / "runtime" / name).exists() for name in ("login-commit.json", "execution.json")):
            return "环境仍有登录提交或执行记录"
        if (self.data / "login-drafts" / f"{row['environment_id']}.json").exists():
            return "环境仍有登录草稿"
        if row.get("container_id"):
            try:
                container = self._container(row)
                container.reload()
                if container.status == "running":
                    return "账号容器仍在运行，请先停止"
            except NotFound:
                pass
        return None

    def maintenance(self, environment_id: str, operation: str, expected_generation: int | None = None, *,
                    work_stop: str | None = None, recover_only: bool = False) -> None:
        """空闲维护本部署环境，保留 HOME 和已确认身份。

        :param environment_id: 不可变环境 ID
        :param operation: stop、rebuild、reprofile 或 reconcile
        :param expected_generation: 页面冻结代次；省略兼容既有内部调用。
        :param work_stop: 整体停用的原操作编号，仅用于本机工程账号。
        :param recover_only: 重新启用时只接续已登记的停机。
        :return: None；活动作业和 API 请求拒绝维护
        """
        if operation not in ("stop", "rebuild", "reprofile", "reconcile"):
            raise ValueError("维护操作不合法")
        with self.environment_lock(environment_id):
            connection = self.database()
            try:
                record = connection.execute("SELECT * FROM account_environments WHERE environment_id=?", (environment_id,)).fetchone()
                if not record or record['state'] == 'retired':
                    raise ValueError("环境不存在")
                row = dict(record)
                # 维护请求可能在删除前进入等待，只有锁内重新读取的原环境还能接受操作。
                if 'account_deletion' in json.loads(row['fingerprint_json']):
                    raise RuntimeBusy('原工程账号正在删除')
                if expected_generation is not None and (type(expected_generation) is not int or expected_generation!=row['generation']):
                    raise ValueError('环境代次已经变化，请重新读取')
                account = connection.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
            finally:
                connection.close()
            from agy_environment import lookup_environment, maintenance as agy_maintenance
            agy = lookup_environment(self, environment_id)
            if agy:
                agy_maintenance(self, agy, operation)
                return
            if pending_upgrade(self._root(row)):
                if operation != 'reconcile' or not account:
                    raise ValueError('历史内核维护待环境对账')
                reconcile_legacy(self, row, dict(account))
                return
            if account and account['cc2api_account_id']:
                validate_records(self._root(row), account['cc2api_account_id'])
            account = dict(account) if account else {"name": row["name"]}
            if operation == "reprofile":
                blocker = self.reprofile_blocker(row)
                if blocker:
                    raise ValueError(blocker)
                self._stop_environment(row, remove=True)
                fingerprint = self.fingerprint(account.get("timezone"))
                previous = json.loads(row["fingerprint_json"])
                if "system_profile" in previous:
                    fingerprint["system_profile"] = validate_system_profile(previous["system_profile"])
                if "computer_profile" in previous:
                    fingerprint["computer_profile"] = validate_computer_profile(previous["computer_profile"],
                        fingerprint.get("system_profile"))
                fingerprint["mem"] = previous.get("mem", default_account_memory())
                fingerprint["swap"] = previous.get("swap", "0")
                if "native_capture_enabled" in previous:
                    fingerprint["native_capture_enabled"] = previous["native_capture_enabled"]
                account_limits(str(fingerprint["mem"]), str(fingerprint["swap"]))
                root = self._root(row)
                shutil.rmtree(root / "ca", ignore_errors=True)
                (root / "ca").mkdir(parents=True, exist_ok=True, mode=0o700)
                for name in ("sender.json", "context.json", "context-ack.json", "network.pid", "mitm.pid",
                        "ready", "cli-unhealthy", "proxy-ip"):
                    (root / "runtime" / name).unlink(missing_ok=True)
                self._update(row, fingerprint_json=json.dumps(fingerprint), container_id=None, state="stopped")
                return
            if operation == "reconcile" and (self._root(row) / "runtime" / "login-commit.json").exists():
                self.reconcile(environment_id)
                if (self._root(row) / "runtime" / "login-commit.json").exists():
                    raise ValueError("重授权提交结果仍需对账，暂存和门禁已保留")
                return
            if self.environment_jobs(environment_id):
                if work_stop:
                    raise RuntimeBusy("环境正在执行工作")
                raise ValueError("环境正在执行工作")
            if work_stop:
                if operation != 'stop' or not re.fullmatch('[a-f0-9]{32}', work_stop) or not account.get('cc2api_account_id'):
                    raise ValueError('账号整体停用范围无效')
                # 本机 Docker 或网关响应丢失后，原执行记录仍在。只接续本次已经认领的停机。
                record = self._root(row) / 'runtime/execution.json'
                if record.exists() or record.is_symlink():
                    saved = _read_json(record)
                    lease = saved.get('lease') or {}
                    if (saved.get('source') != 'maintenance:' + work_stop or lease.get('owner') != saved['source']
                            or saved.get('exclusive') is not True or saved.get('generation') != row['generation']
                            or saved.get('account_id') != account['cc2api_account_id']
                            or saved.get('container_id') != row['container_id']):
                        raise ValueError('账号原停机登记与当前环境不一致')
                    snapshot = self.gateway._request('GET', f"/admin/runtime/accounts/{account['cc2api_account_id']}/lease")
                    holder = snapshot.get('lease')
                    if (snapshot.get('active') or snapshot.get('waiting') or self._running_sender_active(row)
                            or holder and (holder.get('owner'), holder.get('generation')) != (lease['owner'], lease['generation'])):
                        raise RuntimeBusy('等待原停机许可和请求收尾')
                    self.reconcile(environment_id)
                    if record.exists() or self._row(row['name'], row['account_id'])['state'] != 'stopped':
                        raise RuntimeBusy('原账号停机仍在核对')
                    return
                if recover_only or row['state'] == 'stopped':
                    return
            if operation == "reconcile" and row["state"] == "cli_reconcile":
                self.reconcile(environment_id)
                row = self._row(row["name"], row["account_id"])
                if row["state"] == "cli_reconcile" and row.get("isolation_version") == ISOLATION_VERSION:
                    self._recover_cli(row)
                if row["state"] == "cli_reconcile":
                    raise ValueError("CLI 对账未完成，独立 API 环境保持运行")
                return
            if operation == "reconcile" and row["state"] == "profile_reauth_reconcile":
                self.reconcile(environment_id)
                if self._row(row["name"], row["account_id"])["state"] in ("profile_reauth_reconcile", "reconcile", "cli_reconcile"):
                    raise ValueError("遗留执行对账未完成")
                return
            if operation == "stop" and account.get('cc2api_account_id') is not None:
                # 人工停止撤销此前切换的唤醒意图，避免失败退避随后重新启动环境。
                self.gateway._request('POST', f"/admin/accounts/{account['cc2api_account_id']}/native-preparation?cancel=true", {})
            job = None
            if operation != "reconcile":
                job = self.claim(row, account, f"maintenance:{work_stop or uuid.uuid4().hex}", idle_only=True, exclusive=True)
            else:
                account_id = account.get("cc2api_account_id")
                if account_id is not None:
                    snapshot = self.gateway._request("GET", f"/admin/runtime/accounts/{account_id}/lease")
                    if snapshot["active"] or self._running_sender_active(row):
                        raise ValueError("API 仍有活动请求，拒绝对账")
            if operation == "rebuild" and row.get("isolation_version") != ISOLATION_VERSION:
                self._prepare_isolation_upgrade(row)
            try:
                self._stop_environment(row, remove=operation == "rebuild")
                if job:
                    self._lease(job, "release")
            except Exception:
                if work_stop and job:
                    # 保留落盘许可供同号接续，撤下中断的内存作业，避免重试一直等待自身。
                    with self.lock:
                        self._remove_job(job)
                    self._update(row, state='reconcile')
                raise
            if job:
                with self.lock:
                    self._remove_job(job)
            elif account.get("cc2api_account_id") is not None and snapshot["lease"]:
                lease = snapshot["lease"]
                self.gateway._request("POST", f"/admin/runtime/accounts/{account['cc2api_account_id']}/lease",
                    {"operation": "release", "owner": lease["owner"], "generation": lease["generation"]})
            (self._root(row) / "runtime" / "execution.json").unlink(missing_ok=True)
            self._update(row, state="stopped", **({"isolation_version": ISOLATION_VERSION} if operation == "rebuild" else {}))

    def _prepare_isolation_upgrade(self, row: dict) -> None:
        # 迁移只由已排空的显式 rebuild 进入；恢复资料私有保存，绝不自动回写旧 RT。
        root = self._root(row)
        snapshot = root / "runtime" / "isolation-upgrade"
        if snapshot.is_symlink():
            raise ValueError("隔离迁移备份目录不能是链接")
        snapshot.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = snapshot / "record.json"
        if marker.exists():
            previous = _read_json(marker)
            if previous.get("environment_id") != row["environment_id"]:
                raise ValueError("隔离迁移记录归属不匹配")
            return
        connection = self.database()
        try:
            with sqlite3.connect(snapshot / "before.sqlite") as destination:
                connection.backup(destination)
            (snapshot / "before.sqlite").chmod(0o600)
        finally:
            connection.close()
        for source, name in ((root / "home/.claude.json", "identity.json"),
                (root / "runtime/sender.json", "sender.json")):
            if source.is_file():
                shutil.copy2(source, snapshot / name)
                (snapshot / name).chmod(0o600)
        atomic_json(marker, {"schema": 1, "environment_id": row["environment_id"],
            "previous": row, "target_isolation_version": ISOLATION_VERSION,
            "created_at": time.time(), "credential_restore": "禁止恢复历史凭据，沿用最新合法所有者"})

    def _recover_cli(self, row: dict) -> None:
        if self.reviews.serial_state(row):
            raise ValueError("评审资源交接未确认收口，禁止单独唤醒 CLI")
        if self.environment_jobs(row["environment_id"]) or (self._root(row) / "runtime/execution.json").exists():
            raise ValueError("CLI 执行尚未确认收口")
        roles = {role: role_container(self, row, role) for role in ROLE_COLUMNS}
        for current in roles.values():
            current.reload()
        if any(roles[role].status != "running" for role in ("network", "sender")):
            raise ValueError("公共网络或发送器异常，需要重建完整环境")
        self._wait_network(row)
        if roles["cli"].status != "running":
            roles["cli"].start()
        restore_cli_scratchpad(self, row, roles["cli"])
        self.check_system_profile(row, roles["cli"])
        result = roles["cli"].exec_run(["python3", "-I", "/usr/local/bin/v3-cli-control", "stop"])
        if result.exit_code:
            raise ValueError("CLI 子进程仍未收口，独立 API 保持运行")
        context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": ""}
        atomic_json(self._network_runtime(row) / "context.json", context)
        self._configure_network_context(roles["cli"], context)
        self._update(row, state="ready")

    def read_cli_identity(self, row: dict, version: str) -> dict:
        """只读核验官方 CLI 的本地身份及已有请求观察，不创建环境。

        :param row: 已登记的固定环境；调用方按 owner、profile、environment 顺序保护读取
        :param version: 目标 CLI 的精确版本
        :return: 无凭据的设备、账号和来源；缺失或冲突时抛出 ValueError
        """
        return read_cli_identity_at(self._root(row), self.data / "profiles" / row["name"], version)

    def identity_import(self, account: dict, version: str) -> dict:
        """导出已核验的 CLI 设备字段及可测量的基础环境。

        :param account: 新导入的 bench 账号
        :param version: 当前 CLI 基础版本
        :return: 无凭据的身份载荷；缺少证据时阻止导入
        """
        row, container = self.ensure(account, version, prepare_sender=False)
        return self.identity_import_current(row,container,version)

    def identity_import_current(self, row: dict, container, version: str) -> dict:
        """从已确认的原CLI实例导出实测身份，供所属Node复用。

        :param row: 当前实际环境行。
        :param container: 当前CLI实例。
        :param version: 原选定CLI版本。
        :return: 原Gateway创建接口所需的完整非秘密载荷。
        """
        with self.environment_lock(row["environment_id"]):
            identity = self.read_cli_identity(row, version)
        probe = '''const os=require('os');const fs=require('fs');const distro=Object.fromEntries(fs.readFileSync('/etc/os-release','utf8').split('\\n').filter(x=>x.includes('=')).map(x=>{const i=x.indexOf('=');return[x.slice(0,i),x.slice(i+1).replace(/^"|"$/g,'')]}));console.log(JSON.stringify({platform_raw:process.platform,arch:process.arch,node_version:process.version,linux_distro_id:distro.ID||'',linux_distro_version:distro.VERSION_ID||'',linux_kernel:os.release()}));'''
        result = container.exec_run(self.cli_command(["node", "-e", probe]))
        if result.exit_code:
            raise ValueError("实际基础环境读取失败")
        environment = json.loads(result.output)
        environment.update(platform="Linux", terminal="tmux", package_managers="npm", runtimes="node",
            version=version, version_base=version, build_time="", deployment_environment="", vcs="git")
        return {"device_id": identity["device_id"], "environment_id": row["environment_id"],
            "source": identity["source"], "canonical_env": environment, "canonical_process": self.process_import(row, container, version),
            "canonical_prompt": {"platform": "linux", "shell": "bash", "os_version": environment["linux_kernel"],
                "working_dir": "/home/node"}}

    def process_import(self, row: dict, container, version: str) -> dict:
        """读取 root 管理的实测指标，不启动模型或执行额外登录。

        :param row: 已确认环境行。
        :param container: 当前环境的 Docker 容器。
        :param version: 当前 CLI 版本。
        :return: 可导入的进程指标；损坏或预算不符时拒绝。
        """
        if row.get("isolation_version") == ISOLATION_VERSION:
            observed = self._sample_cli_metrics(row, container)
            sample = observed["versions"].get(version, {"sampled_at": None, "sample_count": 0,
                "rss_bytes": None, "rss_min_bytes": None, "rss_max_bytes": None})
            payload = {"constrained_memory": observed["constrained_memory"], "observation": {
                "source": PROCESS_SOURCE, "environment_id": row["environment_id"], "cli_version": version,
                "observed_at": observed["observed_at"], **sample}}
        else:
            result = container.exec_run(["python3", "/usr/local/bin/v3-process-metrics", "read", version])
            if result.exit_code:
                raise ValueError("实际进程指标读取失败，请检查环境采样状态")
            payload = json.loads(result.output)
        try:
            value = validate_process_metrics(payload, row["environment_id"], version)
            fingerprint = json.loads(row["fingerprint_json"])
            expected, _ = (isolated_account_limits(fingerprint["mem"], fingerprint.get("swap", "0"), fingerprint.get("native_sender_memory"))["cli"]
                if row.get("isolation_version") == ISOLATION_VERSION else account_limits(fingerprint["mem"], fingerprint.get("swap", "0")))
            if (self._root(row)/'runtime/project-review-layout.json').is_file():
                expected = self.reviews.check_layout(row,container)['limits']['cli'][0]
            if value["constrained_memory"] != expected:
                raise ValueError("实际容器内存限制与固化预算不一致")
            return value
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ValueError("进程指标响应损坏") from None

    def _sample_cli_metrics(self, row: dict, container) -> dict:
        result = container.exec_run(["env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "python3", "-I",
            "/usr/local/bin/v3-cli-control", "sample"])
        if result.exit_code:
            raise ValueError("实际 CLI 内核采样失败")
        try:
            sample = json.loads(result.output)
            fingerprint = json.loads(row["fingerprint_json"])
            expected = isolated_account_limits(fingerprint["mem"], fingerprint.get("swap", "0"), fingerprint.get("native_sender_memory"))["cli"][0]
            if (self._root(row)/'runtime/project-review-layout.json').is_file():
                expected = self.reviews.check_layout(row,container)['limits']['cli'][0]
            if sample["memory"] != expected:
                raise ValueError("实际 CLI 内存限制与角色预算不符")
            return merge_process_metrics(self._root(row) / "runtime", row["environment_id"], expected, sample["samples"])
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ValueError("实际 CLI 内核采样响应无效") from None

    def process_identity_import(self, account: dict, version: str) -> dict:
        """导出原绑定的指标和非秘密身份，不读取或刷新 OAuth 凭据。

        :param account: 当前已绑定账号。
        :param version: 当前官方 CLI 版本。
        :return: 独立进程导入载荷。
        """
        row, container = self.ensure(account, preserve_proxy=True, prepare_sender=False)
        return self.process_identity_import_current(row, container, version)

    def process_identity_import_current(self, row: dict, container, version: str) -> dict:
        """从所属宿主的当前CLI读取原进程指标载荷。

        :param row: 已核对的实际环境。
        :param container: 当前CLI容器。
        :param version: 原冻结CLI版本。
        :return: 原绑定进程导入接口所需的非秘密载荷。
        """
        with self.environment_lock(row["environment_id"]):
            identity = self.read_cli_identity(row, version)
            top = _read_json(self._root(row) / "home/.claude.json")
            email = top.get("oauthAccount", {}).get("emailAddress")
            if not isinstance(email, str) or not email.strip():
                raise ValueError("CLI 登录身份缺少邮箱，无法核对原关联账号")
            process = self.process_import(row, container, version)
        return {"device_id": identity["device_id"], "account_uuid": identity["account_uuid"],
            "email": email.strip(), "environment_id": row["environment_id"], "cli_version": version,
            "canonical_process": process}

    def _migrate_stopped_native(self, row: dict) -> None:
        # 停止环境只收口文件选择；下次唤醒时按目标镜像补齐安装表。
        if row['state'] != 'stopped' or self.environment_jobs(row['environment_id']) or self._execution_records(row):
            return
        root = self._root(row)
        if (root / 'runtime/execution.json').exists():
            return
        with self.database() as connection:
            account = connection.execute('SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL', (row['account_id'],)).fetchone()
            if not account or not account['cc2api_account_id']:
                return
            account_id = account['cc2api_account_id']
            count = connection.execute('SELECT COUNT(*) FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL', (account_id,)).fetchone()[0]
        if count != 1:
            raise ValueError('停止环境的历史内核选择缺少唯一账号绑定')
        for role, column in ROLE_COLUMNS.items():
            if row.get(column):
                container = role_container(self, row, role, allow_old_release=True)
                container.reload()
                if container.status == 'running':
                    return
        snapshot = self.gateway._request('GET', f'/admin/runtime/accounts/{account_id}/lease')
        if any(snapshot.get(key) for key in ('active', 'waiting', 'lease', 'holders')):
            return
        migrate_records(root, account_id)
        path = self._sender_config(row)
        if path.is_file():
            config = _read_json(path)
            native = config.get('native')
            if isinstance(native, dict):
                config['native'] = builtin_config(native, ('2.1.293',))
                if config['native'] != native:
                    self._write_sender_config(row, config)

    def reconcile(self, environment_id: str | None = None) -> None:
        """启动时按持久模式收口遗留执行，共享 CLI 保留独立 API。

        :param environment_id: 可选的单环境对账范围
        :return: None；未知门禁保持隔离
        """
        connection = self.database()
        try:
            rows = [dict(row) for row in connection.execute("SELECT * FROM account_environments")]
        finally:
            connection.close()
        for row in rows:
            if environment_id is not None and row["environment_id"] != environment_id:
                continue
            if not self.owns_environment(row):
                continue
            try:
                self._check_node_fence(row)
            except (ValueError, OSError):
                continue
            with self.environment_lock(row["environment_id"]):
                if environment_id is None and recover_interrupted(self._root(row)):
                    continue
                if pending_upgrade(self._root(row)):
                    continue
                try:
                    self._migrate_stopped_native(row)
                except (OSError, ValueError, DockerException):
                    self._update(row, state='reconcile')
                    continue
            record = self._root(row) / "runtime" / "execution.json"
            shared = row["state"] == "cli_reconcile"
            # 历史画像校正状态按正常对账收口，失败仍保留真实执行和提交门禁。
            settled_state = None
            try:
                container = self._container(row) if row["container_id"] else None
            except NotFound:
                container = None
            except (DockerException, ValueError):
                # 新批次启动时旧角色仍需显式收口；单环境异常不能使整个管理服务启动失败。
                self._update(row, state="cli_reconcile" if shared else "reconcile")
                continue
            try:
                if row.get('isolation_version')==ISOLATION_VERSION:
                    with self.environment_lock(row['environment_id']):
                        self.reviews.check_orphans(row)
                if (self._root(row) / "runtime/credential-handoff.json").exists():
                    raise ValueError("解绑凭据交接未完成，需要再次显式解绑")
                commit_path = self._root(row) / "runtime" / "login-commit.json"
                if commit_path.exists():
                    self._reconcile_login_import(row, container, commit_path)
                    continue
                shared_directory = self._root(row) / "runtime/executions"
                if shared_directory.exists() or shared_directory.is_symlink():
                    shared = True
                if self._execution_records(row):
                    self._reconcile_shared_executions(row, container)
                    continue
                if record.exists():
                    execution = _read_json(record)
                    shared = execution.get("exclusive") is False
                    if shared:
                        if execution.get("container_id") != row["container_id"] or execution.get("generation") != row["generation"]:
                            raise ValueError("遗留 CLI 记录与当前容器代次不一致")
                        lease = execution.get("lease")
                        if lease:
                            path = f"/admin/runtime/accounts/{execution['account_id']}/lease"
                            current = self.gateway._request("GET", path)["lease"]
                            if current and (current["owner"] != lease["owner"] or current["generation"] != lease["generation"] or current.get("exclusive", True)):
                                raise ValueError("遗留 CLI 记录与当前租约不一致")
                            lease = current
                        job = {"row": row, "account": {"cc2api_account_id": execution.get("account_id")},
                            "source": execution["source"], "lease": lease, "exclusive": False, "claimed": True,
                            "token": self.execution_token(row["container_id"] or row["environment_id"], execution["source"])}
                        for key in ("exec", "handle", "tmux", "tmux_socket", "hooks_before", "statusline_before", "statusline_command",
                                "process", "process_permitted", "run_id", "version", "execution_role", "review_container_id",
                                "private_relative", "review_intent", "review_phase", "resource_mode", "settings_override",
                                "network_inspection_mode", "capture_flows"):
                            if key in execution:
                                job[key] = execution[key]
                        with self.environment_lock(row["environment_id"]):
                            with self.lock:
                                if self.environment_jobs(row["environment_id"]):
                                    continue
                                self._register_job(job)
                            if container:
                                container.reload()
                            if job.get('execution_role') == 'project-review' or container and container.status == "running":
                                self.cleanup(job["token"])
                                self._update(row, state=settled_state or "ready")
                            else:
                                job["exec"] = None
                                if job.get('capture_flows'):
                                    self._finish_capture(job, container)
                                self.release(job)
                                self._update(row, state=settled_state or "stopped")
                        continue
                    self._stop_environment(row)
                    if execution.get("lease"):
                        lease = execution["lease"]
                        path = f"/admin/runtime/accounts/{execution['account_id']}/lease"
                        current = self.gateway._request("GET", path)
                        if current["lease"]:
                            self.gateway._request("POST", path, {"operation": "release", "owner": lease["owner"], "generation": lease["generation"]})
                    record.unlink()
                    self._update(row, state=settled_state or "stopped")
                else:
                    if self.reviews.serial_state(row):
                        raise ValueError("存在没有执行登记的评审资源交接，需定向对账")
                    # 管理服务重启不应截断账号内已接受的 API/SSE；只有遗留 CLI 执行才收口容器。
                    connection = self.database()
                    try:
                        account = connection.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
                    finally:
                        connection.close()
                    if account and account["cc2api_account_id"] is not None:
                        current = self.gateway._request("GET", f"/admin/runtime/accounts/{account['cc2api_account_id']}/lease")
                        if current["lease"]:
                            shared = current["lease"].get("exclusive") is False
                            raise ValueError("存在没有本地执行记录的门禁，需人工对账")
                    isolated_state = None
                    if row.get("isolation_version") == ISOLATION_VERSION and any(row.get(column) for column in ROLE_COLUMNS.values()):
                        roles = {role: role_container(self, row, role) for role in ROLE_COLUMNS}
                        for current in roles.values():
                            current.reload()
                        if any(current.status == "running" for current in roles.values()):
                            if any(roles[role].status != "running" for role in ("network", "sender")):
                                raise ValueError("账号公共角色状态不完整，需显式收口或重建")
                            self._wait_network(row)
                            self._sender_active(row)
                            if roles["cli"].status != "running":
                                shared, isolated_state = True, "cli_reconcile"
                    if container:
                        container.reload()
                        if shared and container.status == "running" and (self._network_runtime(row) / "cli-unhealthy").exists():
                            idle_context = {"NETWORK_INSPECTION_MODE": "passthrough", "QUOTA_SOURCE": ""}
                            atomic_json(self._network_runtime(row) / "context.json", idle_context)
                            self._configure_network_context(container, idle_context)
                    self._update(row, state=isolated_state or settled_state or (
                        "ready" if container and container.status == "running" else "stopped"))
            except Exception:
                state = "cli_reconcile" if shared else "reconcile"
                self._update(row, state=state)

    def _execution_records(self, row: dict) -> list[Path]:
        directory = self._root(row) / "runtime/executions"
        if directory.is_symlink():
            raise ValueError("逐执行登记目录不能为链接")
        paths = sorted(directory.glob("*.json"))
        if len(paths) > 2 or any(path.is_symlink() for path in paths):
            raise ValueError("逐执行登记数量或路径不合法")
        return paths

    def _reconcile_shared_executions(self, row: dict, container) -> None:
        with self.environment_lock(row["environment_id"]):
            if self.environment_jobs(row["environment_id"]):
                raise ValueError("当前 CLI 作业仍在本进程运行，不能作为遗留执行收口")
            if (self._root(row) / "runtime/execution.json").exists():
                raise ValueError("存在不兼容的单执行与多执行登记，需明确对账")
            connection = self.database()
            try:
                account = connection.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
            finally:
                connection.close()
            if not account:
                raise ValueError("遗留 CLI 的原账号不存在")
            account = dict(account)
            jobs = []
            for path in self._execution_records(row):
                execution = _read_json(path)
                source = execution.get("source")
                if (execution.get("schema") != 2 or execution.get("shared_cli") is not True
                        or not isinstance(source, str) or not source or len(source) > 160
                        or execution.get("exclusive") is not False
                        or execution.get("container_id") != row["container_id"]
                        or execution.get("generation") != row["generation"]
                        or execution.get("account_id") != account.get("cc2api_account_id")
                        or path.stem != hashlib.sha256(source.encode()).hexdigest()):
                    raise ValueError("遗留 CLI 登记与账号、来源或容器代次不符")
                lease = execution.get("lease")
                if lease:
                    snapshot = self.gateway._request("GET", f"/admin/runtime/accounts/{execution['account_id']}/lease")
                    current = self._owned_lease(snapshot, source)
                    if current and (current.get("generation") != lease.get("generation")
                            or current.get("exclusive") is not False or current.get("shared_cli") is not True):
                        raise ValueError("遗留共享 CLI 租约已被其他代次接管")
                    lease = current
                job = {"row": row, "account": account, "source": source, "lease": lease,
                    "shared_cli": True, "exclusive": False, "claimed": True,
                    "token": self.execution_token(row["container_id"] or row["environment_id"], source),
                    "lease_lock": threading.RLock()}
                for key in ("exec", "handle", "tmux", "tmux_socket", "process", "process_permitted",
                        "run_id", "version", "settings_override", "network_inspection_mode",
                        "execution_role", "review_container_id", "private_relative", "review_intent", "review_phase", "resource_mode"):
                    if key in execution:
                        job[key] = execution[key]
                jobs.append(job)
            with self.lock:
                for job in jobs:
                    self._register_job(job)
            if container:
                container.reload()
            errors = []
            for job in jobs:
                try:
                    if job.get('execution_role') == 'project-review' or container and container.status == "running":
                        self.cleanup(job["token"])
                    else:
                        job["exec"] = None
                        self.release(job)
                except Exception as error:
                    errors.append(type(error).__name__)
            if errors:
                raise ValueError("遗留共享 CLI 尚未完成定向收口：" + ",".join(errors))
            self._update(row, state="ready" if container and container.status == "running" else "cli_reconcile")

    def _reconcile_login_import(self, row: dict, container, path: Path) -> None:
        """撤销迟到提交权限后对账；结果未知时保持门禁和暂存。

        :param row: 固定环境
        :param container: 该环境原容器
        :param path: root 私有提交记录
        :return: None；不能确认时抛出异常并由调用方保留 reconcile
        """
        with self.environment_lock(row["environment_id"]):
            record = _read_json(path)
            if record.get("environment_id") != row["environment_id"] or not re.fullmatch(r"[a-f0-9]{12}", record.get("sid", "")):
                raise ValueError("重授权提交记录归属不合法")
            with self.lock:
                jobs = self.environment_jobs(row["environment_id"])
                if len(jobs) > 1:
                    raise ValueError("重授权对账发现多个在途 CLI，必须先收口")
                job = jobs[0] if jobs else None
                if job:
                    self._remove_job(job)
            if job:
                # 等待已经在途的心跳退出；移除作业后不会再启动新的续租。
                with job["lease_lock"]:
                    pass
            lease_path = f"/admin/runtime/accounts/{record['cc2api_account_id']}/lease"
            current = self.gateway._request("GET", lease_path)
            lease = current.get("lease")
            if lease:
                if lease["owner"] != record["lease"]["owner"] or lease["generation"] != record["lease"]["generation"]:
                    raise ValueError("重授权门禁已由其他代次接管")
            else:
                lease = self.gateway._request("POST", lease_path, {"operation": "prepare", "owner": f"login:{record['sid']}"})["lease"]
                record["lease"] = lease
                atomic_json(path, record)
            self.gateway._request("POST", lease_path, {"operation": "fence", "owner": lease["owner"], "generation": lease["generation"]})
            current = self.gateway._request("GET", lease_path)
            if current.get("active") or self._running_sender_active(row):
                raise ValueError("重授权对账等待现有 API 收口")
            self._stop_environment(row)
            snapshot = self.gateway.import_status(record["cc2api_account_id"], record["operation_id"])
            if snapshot is not None:
                self.finish_bound_login(record, snapshot)
            staged = self._root(row) / "home" / ".v3-login" / record["sid"]
            if staged.exists():
                shutil.rmtree(staged)
            self.gateway._request("POST", lease_path, {"operation": "release", "owner": lease["owner"], "generation": lease["generation"]})
            (self._root(row) / "runtime" / "execution.json").unlink(missing_ok=True)
            path.unlink()
            self._update(row, state="stopped")

    def start(self) -> None:
        """启动执行租约心跳。

        :return: None
        """
        self.heartbeat.start()
        self.capture_cleanup.start()
        if self.native_prewarm_account_id is not None:
            self.native_startup.start()

    def _prewarm_startup(self) -> None:
        """为显式启用的绑定账号预启动一次；控制面暂未就绪时限次补偿。"""
        account_id = self.native_prewarm_account_id
        logger = logging.getLogger(__name__)
        for delay in (0, 5, 15):
            if self.stopping.wait(delay) or not update_open():
                return
            try:
                connection = self.database()
                try:
                    rows = connection.execute(
                        "SELECT * FROM accounts WHERE cc2api_account_id=? AND deleted_at IS NULL",
                        (account_id,),
                    ).fetchall()
                finally:
                    connection.close()
                if len(rows) != 1 or not rows[0]["enabled"]:
                    return
                self.ensure(dict(rows[0]), preserve_proxy=True, require_quota_mount=False, startup_prewarm=True)
                logger.info("账号环境预启动就绪 account_id=%s", account_id)
                return
            except RuntimeBusy:
                logger.info("账号环境预启动已跳过 account_id=%s", account_id)
                return
            except Exception:
                # 异常可能携带代理或鉴权信息，只记录稳定的阶段和结果。
                logger.warning("账号环境预启动失败 account_id=%s", account_id)

    def stop(self) -> None:
        """停止调度时收口 CLI，保留独立 API 与持久环境。

        :return: None
        """
        self.stopping.set()
        if self.native_startup.is_alive():
            self.native_startup.join(timeout=6)
        if self.capture_cleanup.is_alive():
            self.capture_cleanup.join(timeout=6)
        if self.heartbeat.is_alive():
            self.heartbeat.join(timeout=6)
        self.heartbeat_pool.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            try:
                self.cleanup(job["token"])
            except Exception:
                # cleanup 已保存隔离状态；不能因单账号失联阻止其它 CLI 收口。
                pass
