"""固定部署的宿主动作适配器：实际镜像核验、维护切换及恢复。"""
from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from http.client import HTTPException, HTTPResponse
from pathlib import Path
from threading import Lock, Thread
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from agy_auth import (
    CANDIDATE_161_BINARY, CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_161_VERSION, CANDIDATE_LABEL,
    TUI_BACKEND,
)
from agy_kernel_release import PRESET_KERNELS
from cli_preload import (
    CLI_INSTALL_KILL_AFTER_SECONDS,
    CLI_INSTALL_TIMEOUT_SECONDS,
    CLI_LOCK_TIMEOUT_SECONDS,
    CLI_PRELOAD_DIRNAME,
    CLI_PRELOAD_LOCK_DIRNAME,
    CliVersionPrepareError,
    HOST_ENVIRONMENT_TIMEOUT_SECONDS,
    build_direct_versions_probe_script,
    build_readonly_verify_script,
    classify_cli_exit_code,
    parse_direct_versions_probe_output,
    valid_cli_version,
)
from manage import _check_local_reference, _local_image_matches, _container_image_matches, load_bundle, load_environment
from runtime_files import atomic_json, atomic_text, directory_fd, private_directory
from runtime_names import account_container_prefix, account_rebuild_required, deployment_network_names, image_reference
from system_update_contract import (BUILD_RE, DOWNLOAD_ROOT, PROJECT_LIBRARY_FINGERPRINT, PROJECT_LIBRARY_PREPARATION,
    PROJECT_LIBRARY_RECEIPT_LIMIT, ROLES, SHA_RE, ReleaseRedirect, compatible_scratchpad, fetch_bytes, project_library_receipt_name, safe_read,
    strict_json, validate_migration_plan, verify_prepared_metadata)
from system_update_download import pull_image
from system_update_gate import (CONTROL_HEALTH_TIMEOUT_SECONDS, INGRESS_UPSTREAM_FILE, ORCHESTRATOR_GATEWAY_WAIT_LABEL,
    STARTUP_DATABASE_RECORD, read_gate, read_ingress_upstream)
from system_update_bluegreen import (
    BLUE_DRAIN_GRACE_SECONDS,
    DEFAULT_BLUE_DRAIN_HOLD_MS,
    DEFAULT_INGRESS_HOLD_MS,
    FallbackToOfflinePath,
    ONLINE_DDL_CONTAINER_TIMEOUT_SECONDS,
    ONLINE_DDL_MAX_DURATION_MS,
    check_additive_schema_only,
    container_bridge_ip,
    describe_orchestrator_blockers,
    drain_retired_slot as _drain_retired_slot,
    has_only_transient_env_lock_blockers,
    ingress_container as _find_ingress_container,
    ingress_request as _send_ingress_request,
    inspect_bluegreen_migrations,
    online_backup_databases as _online_backup_databases,
    opposite_slot,
    orchestrator_has_long_tasks,
    read_sqlite_schema_snapshot,
    reconcile_bluegreen_commit as _reconcile_bluegreen_commit,
    refresh_local_account_firewall,
    slot_controls as _find_slot_controls,
    slot_request as _send_slot_request,
    supports_bluegreen_images,
    supports_online_ddl_image,
    verify_slot_health as _verify_slot_health,
    wait_slot_standby_ready,
    wait_source_orchestrator_quiesced as _wait_source_orchestrator_quiesced,
    write_ingress_upstream,
    zero_ddl_migrations_required,
)
from system_update_image_records import (ContainerInventoryUnavailable, PREFETCH_RECORD_LABEL, PREFETCH_RECORD_MOUNT,
    container_image_keys, container_inventory, container_labels, image_aliases, peer_node_image_keys, pinned_reference,
    protection_keys, shares_managed_daemon)
from system_update_rollout import read_rollout, rollout_path
from system_update_database import (assert_quiescent, check_snapshot_space, create_snapshot, restore_snapshot,
    rotate_snapshots, assert_gateway_platform_support)
from tui_kernel_catalog import DIRECTORY as TUI_KERNEL_DIRECTORY, SENDER_MOUNT as TUI_KERNEL_MOUNT
from tui_kernel_update import KERNEL_ROLLOUT_LABEL, KERNEL_TIMEOUT, image_kernel_identity, kernel_command, kernel_receipt, rollout_request, validate_kernel_identity

_LOG = logging.getLogger(__name__)

SOFTWARE_FIELDS = ('version', 'version_base', 'build_time', 'node_version')
ENVIRONMENT_IDENTITY = ('environment_id', 'name', 'account_id', 'fingerprint_json')
ENVIRONMENT_BINDINGS = ('generation', 'container_id', 'network_container_id', 'sender_container_id', 'state', 'isolation_version')
NODE_MAINTENANCE_JOURNAL_LIMIT = 8 * 1024 * 1024


class MigrationCleanupError(RuntimeError):
    """迁移容器未能确认停止或移除，必须保留操作归属进入对账，严禁静默释放维护权。"""


def _database_schema_sha256(connection: sqlite3.Connection) -> str:
    """计算数据库结构摘要，供原版验收和同计划升级复用。"""
    schema = connection.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name").fetchall()
    return hashlib.sha256(json.dumps(schema, separators=(',', ':')).encode()).hexdigest()


def _normalize_environment_fingerprint(raw: str | None) -> str | None:
    """剥离 AGY 首次自动预热完成后即删除的瞬态标记 `agy_initial_preparation_pending`，保留全部受保护身份字段。

    :param raw: `account_environments.fingerprint_json` 原值。
    :return: 规范化后的指纹字符串；非 JSON 字典原样返回。
    """
    if not isinstance(raw, str) or not raw:
        return raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(parsed, dict):
        return raw
    normalized = {key: value for key, value in parsed.items() if key != 'agy_initial_preparation_pending'}
    return json.dumps(normalized, sort_keys=True, separators=(',', ':'))


def _preserved_inactive_cc(before: dict, current: dict) -> bool:
    """核对新旧快照是否为同一停用绑定和同一组原角色。@param before 维护前快照。@param current 当前实测。@return 是否可保留原镜像。"""
    if (current.get('inactive_stopped') is not True or current.get('state') != 'stopped'
            or current.get('node_kind') != 'ssh' or before.get('state') not in ('ready', 'stopped')
            or any(type(current.get(key)) is not int or current[key] <= 0
                for key in ('node_id', 'assignment_revision', 'account_id', 'gateway_account_id', 'generation'))
            or any(before.get(key) != current[key] for key in
                ('node_kind', 'node_id', 'assignment_revision', 'account_id', 'gateway_account_id',
                 'environment_id', 'generation', 'origin'))):
        return False
    origin = current.get('origin') or {}
    old, roles = before.get('roles') or {}, current.get('roles') or {}
    if (origin.get('verified') is not True or not origin.get('image_id') or not origin.get('release')
            or not origin.get('reference') or set(roles) != {'network', 'cli', 'sender'} or set(old) != set(roles)):
        return False
    # 只允许从运行到停机的状态差异。替换任何角色或镜像都须走当前批次验收。
    return all(role.get('state') in ('exited', 'dead', 'created') and role.get('id')
        and role['id'] == old[key].get('id') and role.get('image_id') == old[key].get('image_id') == origin['image_id']
        for key, role in roles.items())


AGY_NODE_SYNC_LABEL = 'vibebench.agy-node-sync'
AGY_UNIFIED_OAUTH_LABEL = 'vibebench.agy-unified-oauth'


class ControlHealthTimeout(TimeoutError):
    """候选或恢复验收超时，持有可公开的双端探测摘要。"""

    def __init__(self, probes: dict) -> None:
        """保留实际探测。:param probes: 固定字段的双端摘要。:return: 无。"""
        super().__init__('控制服务健康验收超时')
        self.probes = probes


class DockerImageNotFound(RuntimeError):
    """当前 Docker daemon 明确报告原镜像不存在。"""


class DockerImageConflict(RuntimeError):
    """Docker 非强制删除时发现仍在使用的引用或父子依赖。"""


def docker(*arguments: str, timeout: int = 120) -> str:
    """执行固定 argv 的 Docker 命令，公开错误不包含原输出。

    :param arguments: 经合同核验的 Docker 参数。
    :param timeout: 执行期限。
    :return: 完整标准输出。
    """
    result = subprocess.run(['docker', *arguments], capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        if arguments[:2] in (('image', 'inspect'), ('image', 'rm')) and 'No such image' in result.stderr:
            raise DockerImageNotFound('原镜像已不存在')
        if arguments[:2] == ('image', 'rm') and 'conflict:' in result.stderr.lower():
            raise DockerImageConflict('镜像仍有 Docker 引用')
        raise RuntimeError('Docker 部署动作失败，请核对私有运行记录')
    return result.stdout


def _docker_read_json(path: str, *, missing_ok: bool = False) -> list | dict | None:
    # 复用 Docker CLI 的实际连接，包括管理员选定的 context 和 SSH/TLS 认证。
    request = f'GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n'.encode('ascii')
    try:
        result = subprocess.run(['docker', 'system', 'dial-stdio'], input=request,
            capture_output=True, check=True, timeout=10)
        with HTTPResponse(SimpleNamespace(makefile=lambda _: io.BytesIO(result.stdout))) as response:
            response.begin()
            if response.status == 404 and missing_ok:
                return None
            if response.status != 200:
                raise ContainerInventoryUnavailable('Docker 摘要或控制容器待核对')
            payload = json.load(response)
            if not isinstance(payload, (list, dict)):
                raise ContainerInventoryUnavailable('Docker 摘要或控制容器待核对')
            return payload
    except (OSError, HTTPException, ValueError, subprocess.SubprocessError):
        raise ContainerInventoryUnavailable('Docker 摘要或控制容器暂不可读') from None


class HostDeployment:
    """只操作首次接入固化的单一部署，所有路径来自宿主策略。"""

    def __init__(self, policy: dict) -> None:
        """绑定部署策略。

        :param policy: 已校验的宿主策略。
        :return: None。
        """
        self.policy = policy
        self.root = Path(policy['state_root'])
        self.data = Path(policy['data_root'])
        self.env = Path(policy['env_file'])
        self.gate = self.root / 'gate'
        self.opener = build_opener(ProxyHandler({}))

    def values(self) -> dict:
        """核对当前部署文件与数据根归属。

        :return: 私有环境值。
        """
        values = load_environment(self.env)
        marker = strict_json(safe_read(self.data / '.v3-deployment.json'))
        if (values.get('V3_DEPLOYMENT_ID') != self.policy['deployment']
                or values.get('V3_DATA_ROOT') != str(self.data)
                or marker.get('deployment') != self.policy['deployment']):
            raise ValueError('更新目标部署或数据目录归属已变化')
        if self.data != self.data.resolve() or not self.data.is_absolute():
            raise ValueError('更新数据目录必须为固化真实路径')
        return values

    def controls(self, require_both: bool = True) -> dict:
        """按精确标签和挂载读取两项控制服务；蓝绿排空双槽并存期自动限定为当前活跃槽。

        :param require_both: 普通操作要求双端完整，恢复允许部分创建。
        :return: gateway/orchestrator 的实际 inspect 对象。
        """
        if self.gate.is_dir():
            try:
                upstream = read_ingress_upstream(self.gate)
            except (OSError, ValueError):
                upstream = None
            if upstream:
                return _find_slot_controls(
                    docker, self.policy['deployment'], self.data,
                    slot=upstream['active_slot'], require_both=require_both,
                )
        records = docker('ps', '-a', '--no-trunc', '--filter', 'label=vibebench.product=v3',
            '--filter', 'label=vibebench.deployment=' + self.policy['deployment'],
            '--format', '{{.ID}} {{.Label "vibebench.role"}}')
        ids = [identifier for identifier, _, role in (line.partition(' ') for line in records.splitlines())
            if role in ('gateway', 'orchestrator')]
        objects = json.loads(docker('inspect', *ids)) if ids else []
        result = {}
        for item in objects:
            labels = item['Config'].get('Labels') or {}
            role = labels.get('vibebench.role')
            if role not in ('gateway', 'orchestrator'):
                continue
            if role in result:
                raise ValueError('部署控制服务角色不唯一')
            expected = self.data / ('gateway' if role == 'gateway' else 'bench')
            if not any(mount.get('Source') == str(expected) and mount.get('Destination') == '/data' for mount in item.get('Mounts', [])):
                raise ValueError('部署控制服务数据挂载不匹配')
            result[role] = item
        if require_both and set(result) != {'gateway', 'orchestrator'}:
            raise ValueError('部署控制服务缺失')
        return result

    def request(self, service: str, path: str, body: dict | None = None, timeout: float = 15, *, on_status=None) -> dict:
        """向本部署的实际控制服务发送受证管理请求。

        :param service: gateway 或 orchestrator。
        :param path: 固定内部路径。
        :param body: 有界协议载荷。
        :param timeout: 单次期限。
        :param on_status: 可选的 HTTP 状态观察回调。
        :return: 有界 JSON 对象。
        """
        values = self.values()
        if service == 'gateway':
            base = f'http://127.0.0.1:{int(values.get("V3_HOST_PORT", "18080"))}'
            token = values['V3_ADMIN_PASSWORD']
        else:
            control = self.controls()['orchestrator']
            networks = [name for name in deployment_network_names(self.policy['deployment'])
                if name in control['NetworkSettings']['Networks']]
            if len(networks) != 1:
                raise ValueError('控制服务的部署网络缺失或存在歧义')
            network = networks[0]
            address = str(ipaddress.IPv4Address(control['NetworkSettings']['Networks'][network]['IPAddress']))
            base = 'http://' + address + ':8000'
            token = values['V3_INTERNAL_TOKEN']
        headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
            'X-V3-Update-Token': safe_read(self.root / 'socket/token', 128, private=True).decode().strip()}
        if service == 'gateway' and path == '/admin/runtime/system-update/cutover':
            headers['X-V3-Service-Token'] = values['V3_INTERNAL_TOKEN']
        request = Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        with self.opener.open(request, timeout=timeout) as response:
            if on_status is not None:
                on_status(response.status)
            return strict_json(response.read(131073))

    def metadata(self) -> dict:
        """只保存身份摘要和明确可逆的软件字段，不复制数据库或凭据。

        :return: 受保护身份摘要与软件字段前值。
        """
        with closing(sqlite3.connect('file:' + quote(str(self.data / 'bench/db.sqlite'), safe='/') + '?mode=ro', uri=True)) as connection, connection:
            rows = [
                (env_id, env_name, acc_id, _normalize_environment_fingerprint(fp))
                for env_id, env_name, acc_id, fp in connection.execute(
                    'SELECT environment_id,name,account_id,fingerprint_json FROM account_environments ORDER BY environment_id'
                ).fetchall()
            ]
            bench_accounts = connection.execute('SELECT id,name,profile_path,cc2api_account_id FROM accounts ORDER BY id').fetchall()
            ownership = {'bench': connection.execute('SELECT account_id,record_json FROM account_credential_ownerships ORDER BY account_id').fetchall(),
                'local': connection.execute('SELECT account_id,record_json FROM local_credential_authorizations ORDER BY account_id').fetchall()}
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='platform_api_environments'").fetchone():
                mapping=connection.execute('SELECT gateway_account_id,environment_id,platform FROM platform_api_environments ORDER BY gateway_account_id').fetchall()
                if mapping:
                    ownership['platform_api_environments']=mapping
            bench_schema = _database_schema_sha256(connection)
        gateway = []
        software = {}
        with closing(sqlite3.connect('file:' + quote(str(self.data / 'gateway/gateway.sqlite'), safe='/') + '?mode=ro', uri=True)) as connection, connection:
            gateway_schema = _database_schema_sha256(connection)
            gateway_accounts = connection.execute('SELECT id,email,device_id,account_uuid,organization_uuid FROM accounts ORDER BY id').fetchall()
            ownership['gateway'] = connection.execute('SELECT account_id,record_json FROM oauth_account_ownerships ORDER BY account_id').fetchall()
            for account_id, raw in connection.execute('SELECT id,canonical_env FROM accounts ORDER BY id'):
                environment = json.loads(raw) if raw else None
                if isinstance(environment, dict):
                    software[str(account_id)] = {key: {'present': key in environment, 'value': environment.get(key)} for key in SOFTWARE_FIELDS}
                    environment = {key: value for key, value in environment.items() if key not in SOFTWARE_FIELDS}
                gateway.append((account_id, environment))
        digest = hashlib.sha256(json.dumps({'bench': rows, 'gateway': gateway, 'bench_accounts': bench_accounts,
            'gateway_accounts': gateway_accounts, 'ownership': ownership}, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return {'identity_sha256': digest, 'software': software,
            'database_schema': {'bench': bench_schema, 'gateway': gateway_schema}}

    def restore_software(self, before: dict, observed: dict) -> None:
        """仅在明确前后值一致时恢复四项软件字段，保留所有其他字段。

        :param before: 明确原软件字段。
        :param observed: 本次启动后已观察的软件字段。
        :return: None；并发漂移立即拒绝。
        """
        with closing(sqlite3.connect(self.data / 'gateway/gateway.sqlite')) as connection, connection:
            for identity, fields in before.items():
                row = connection.execute('SELECT canonical_env FROM accounts WHERE id=?', (int(identity),)).fetchone()
                if not row or not row[0]:
                    raise ValueError('账号软件字段恢复来源缺失')
                value = json.loads(row[0])
                current = {key: {'present': key in value, 'value': value.get(key)} for key in SOFTWARE_FIELDS}
                if current != observed.get(identity):
                    raise ValueError('账号软件字段恢复遇到并发变化')
                for key, previous in fields.items():
                    if previous['present']:
                        value[key] = previous['value']
                    else:
                        value.pop(key, None)
                changed = connection.execute('UPDATE accounts SET canonical_env=? WHERE id=? AND canonical_env=?',
                    (json.dumps(value, ensure_ascii=False, separators=(',', ':')), int(identity), row[0]))
                if changed.rowcount != 1:
                    raise ValueError('账号软件字段恢复条件已变化')

    def verify_images(self, selection: dict, require_local: bool = True) -> dict:
        """逐组件核对真实镜像身份及来源标签，允许声明过的混合组合。

        :param selection: 精确组件选择。
        :param require_local: 是否要求本地镜像存在。
        :return: 实际镜像 inspect。
        """
        result = {}
        for role in ROLES:
            entry = selection[role]
            try:
                image = json.loads(docker('image', 'inspect', entry['reference']))[0]
            except RuntimeError:
                if require_local:
                    raise
                continue
            labels = image['Config'].get('Labels') or {}
            if (not _local_image_matches(entry['reference'], image, {**entry, 'digest': entry['config_digest']})
                    or image.get('Os') + '/' + image.get('Architecture') != 'linux/amd64'
                    or labels.get('vibebench.product') != 'v3' or labels.get('vibebench.role') != role
                    or labels.get('vibebench.release') != entry['release']
                    or labels.get('vibebench.parent-revision') != entry['revision']
                    or labels.get('vibebench.system-update-protocol') != '1'
                    or labels.get('vibebench.credential-ownership-protocol') != '1'
                    or labels.get('vibebench.isolation-version') != '2'
                    or (role == 'account' and (labels.get('vibebench.account-runtime-protocol') != '1'
                        or labels.get('vibebench.cli-install-version') != '2'))):
                raise ValueError('更新镜像的真实内容或来源不符')
            result[role] = image
        database=self.data/'bench/db.sqlite'
        if database.is_file():
            with closing(sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)) as connection:
                mapped=connection.execute("SELECT 1 FROM sqlite_master WHERE name='platform_api_environments'").fetchone()
                if mapped and connection.execute('SELECT 1 FROM platform_api_environments LIMIT 1').fetchone():
                    if any(image['Config'].get('Labels',{}).get('vibebench.agy-runtime-protocol')!='1' for image in result.values()):
                        raise ValueError('已有AGY环境，目标镜像需要支持同一平台运行协议')
        return result

    def prepare(self, release: dict, selection: dict, folder: Path, report=lambda _: None, *,
            original_control: dict | None = None, record_image=None) -> dict[str, str]:
        """按签名固定来源拉取组件，原版持续运行。

        :param release: 已验签完整发行。
        :param selection: 实际拟使用组合。
        :param folder: 受控发行缓存目录。
        :param report: 记录当前下载单位的进度。
        :param original_control: 本次操作冻结的原已安装控制镜像。
        :param record_image: 镜像写入前意图和实际镜像的持久回调。
        :return: 已完成发行材料和镜像内制品校验的角色镜像 ID。
        """
        paired_kernel = self._verify_build_manifests(release, folder, download=True)
        existing = self.verify_images(selection, require_local=False)
        progress = None
        progress_lock = Lock()

        def publish(value):
            nonlocal progress
            with progress_lock:
                progress = value
                report(value)

        missing = [role for role in ROLES if role not in existing]
        endpoint = ''
        if missing:
            if not os.environ.get('DOCKER_CONTEXT') and os.environ.get('DOCKER_HOST'):
                endpoint = os.environ['DOCKER_HOST']
            else:
                try:
                    endpoint = docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}').strip()
                except RuntimeError:
                    # 仍由旧 CLI 解析自定义 Docker 连接。
                    pass
        def pull(role):
            entry = selection[role]
            expected = {**entry, 'digest': entry['config_digest']}
            _check_local_reference(entry['reference'], expected)
            pinned = pinned_reference(entry)
            if record_image is not None:
                existed = self._image_exists(entry)
                record_image(role, entry, 'registry', existed, None)
            try:
                try:
                    pull_image(endpoint, pinned, role, publish, timeout=1800)
                except ValueError:
                    publish({'source': 'registry', 'component': role, 'state': 'downloading',
                        'downloaded_bytes': None, 'total_bytes': None})
                    docker('pull', pinned, timeout=1800)
            except RuntimeError:
                return False
            image = json.loads(docker('image', 'inspect', pinned))[0]
            if not _local_image_matches(pinned, image, expected):
                raise ValueError('拉取镜像内容不匹配')
            docker('tag', pinned, entry['reference'])
            if record_image is not None:
                record_image(role, entry, 'registry', existed, image['Id'])
            return True

        if ROLES[0] in existing:
            publish({'source': 'registry', 'component': ROLES[0], 'state': 'cached',
                'downloaded_bytes': 0, 'total_bytes': None})
        if missing:
            # 两路拉取全部收口后再启用签名包，避免同时写入同一组本地镜像标签。
            with ThreadPoolExecutor(max_workers=len(missing)) as executor:
                pulled = list(executor.map(pull, missing))
            if not all(pulled):
                self._load_release_bundle(release, folder, publish, **({'record_image': record_image} if record_image else {}))
        if progress is not None:
            publish({**progress, 'state': 'verifying'})
        images = self.verify_images(selection)
        self._verify_tui_kernel(release, selection, images['account'], paired_kernel)
        control = images['control']
        binding = self._project_library_binding(selection['control'], control)
        if binding:
            fingerprint = (control['Config'].get('Labels') or {}).get(PROJECT_LIBRARY_FINGERPRINT)
            self._prepare_project_library(binding, control['Id'], fingerprint=fingerprint,
                original_control=original_control)
        label_owner = release.get('release') or (selection.get('control') or {}).get('release') or 'local-prepare'
        self._ensure_local_cli_preloaded(images, label_owner=label_owner)
        return {role: images[role]['Id'] for role in ROLES}

    def verify_prepared(self, release: dict, selection: dict, folder: Path, *,
            prepared_images: dict[str, str] | None = None) -> None:
        """在关闭准入前核对已下载候选。

        :param release: 已验签发行。
        :param selection: 冻结组件。
        :param folder: 本地缓存。
        :param prepared_images: 原下载操作校验通过的角色镜像 ID。
        :return: 材料仍有效时返回。
        """
        try:
            images = self.verify_images(selection)
            if prepared_images is None:
                # 历史下载回执没有镜像校验证据，仍需核对原始材料。
                paired_kernel = self._verify_build_manifests(release, folder, download=False)
                self._verify_tui_kernel(release, selection, images['account'], paired_kernel)
            elif prepared_images != {role: images[role]['Id'] for role in ROLES}:
                raise ValueError('候选镜像已偏离下载时校验的身份')
            binding = self._project_library_binding(selection['control'], images['control'])
            if binding:
                self._prepared_project_library(binding)
            label_owner = release.get('release') or (selection.get('control') or {}).get('release') or 'local-prepare'
            self._ensure_local_cli_preloaded(images, label_owner=label_owner)
        except CliVersionPrepareError:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            raise ValueError('本地准备材料已失效，请重新下载更新') from error

    def _local_required_cli_versions(self, images: dict) -> dict[str, str | None]:
        """只读扫描本机活跃 Claude 账号并从已验签候选控制镜像提取所需预下载 CLI 版本集合。

        :param images: 已核验的 ``control`` 与 ``account`` 镜像字典。
        :return: ``{version: expected_sha256_or_None}`` 映射；无本机活跃 Claude 账号返回空字典。
        """
        account_labels = (images['account'].get('Config') or {}).get('Labels') or {}
        if account_labels.get('vibebench.cli-install-version') != '2':
            return {}
        db_path = self.data / 'bench/db.sqlite'
        if db_path.is_symlink() or not db_path.is_file():
            return {}
        try:
            with closing(sqlite3.connect('file:' + quote(str(db_path), safe='/') + '?mode=ro', uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA query_only=ON')
                has_nodes = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cluster_nodes'"
                ).fetchone() is not None
                if has_nodes:
                    rows = conn.execute(
                        "SELECT a.claude_code_version FROM accounts a "
                        "JOIN account_node_assignments b ON b.account_id=a.id "
                        "JOIN cluster_nodes n ON n.id=b.node_id "
                        "JOIN account_environments e ON e.account_id=a.id "
                        "WHERE n.kind='local' AND n.deleted_at IS NULL AND a.deleted_at IS NULL AND e.state='ready'"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT a.claude_code_version FROM accounts a "
                        "JOIN account_environments e ON e.account_id=a.id "
                        "WHERE a.deleted_at IS NULL AND e.state='ready'"
                    ).fetchall()
                if not rows:
                    return {}
                setting = conn.execute(
                    "SELECT value FROM app_settings WHERE key='claude_code_version'"
                ).fetchone()
        except sqlite3.Error:
            return {}
        versions: dict[str, str | None] = {'2.1.293': None}
        if account_labels.get('vibebench.tui-direct-protocol') == '1':
            try:
                raw = docker(
                    'run', '--rm', '--network', 'none', '--read-only',
                    '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                    '--tmpfs', '/tmp:rw,nosuid,nodev,size=8m',
                    '--entrypoint', 'python3', images['control']['Id'], '-I', '-c',
                    build_direct_versions_probe_script(),
                    timeout=20,
                )
            except RuntimeError as error:
                raise CliVersionPrepareError('receipt_failed', '', detail='候选控制镜像直发 CLI 清单读取失败') from error
            versions.update(parse_direct_versions_probe_output(raw))
        global_ver = valid_cli_version(setting['value']) if setting else None
        if global_ver and global_ver not in versions:
            versions[global_ver] = None
        for row in rows:
            acc_ver = valid_cli_version(row['claude_code_version'])
            if acc_ver and acc_ver not in versions:
                versions[acc_ver] = None
        return versions

    def _check_local_preloaded_cli(self, account_image_id: str, preload_root: Path,
                                   versions: dict[str, str | None]) -> dict[str, str]:
        """以只读无网候选账号镜像核验本机 ``cli-preload`` 内各版本完整性。

        :param account_image_id: 已验签目标账号镜像 ID。
        :param preload_root: 本机 ``<data>/bench/cli-preload`` 目录。
        :param versions: 待校验版本与可选摘要映射。
        :return: ``{version: 'ok' | 错误码}``。
        """
        if not preload_root.is_dir():
            return {ver: 'missing' for ver in versions}
        try:
            raw = docker(
                'run', '--rm', '--network', 'none', '--read-only',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                '--mount', f'type=bind,src={preload_root},dst=/cli,readonly',
                '--tmpfs', '/tmp:rw,nosuid,nodev,size=16m',
                '--entrypoint', 'python3', account_image_id, '-I', '-c',
                build_readonly_verify_script(), json.dumps(versions, separators=(',', ':')),
                timeout=30,
            )
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {ver: str(parsed.get(ver, 'missing')) for ver in versions}
        except (RuntimeError, ValueError):
            pass
        return {ver: 'missing' for ver in versions}

    def _ensure_local_cli_preloaded(self, images: dict, *, label_owner: str) -> list[str]:
        """在本机进入停机/阻断门禁前预下载并核验缺失的受管 CLI 版本，失败零停服中止。

        :param images: 已验签候选 ``control``/``account`` 镜像字典。
        :param label_owner: 短命容器归属标识。
        :return: 本次新下载完成的 CLI 版本列表。
        """
        versions = self._local_required_cli_versions(images)
        if not versions:
            return []
        bench = self.data / 'bench'
        preload_root = bench / CLI_PRELOAD_DIRNAME
        lock_root = bench / CLI_PRELOAD_LOCK_DIRNAME
        preload_root.mkdir(mode=0o755, parents=True, exist_ok=True)
        lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        account_image_id = images['account']['Id']
        checked = self._check_local_preloaded_cli(account_image_id, preload_root, versions)
        missing = [ver for ver in sorted(versions) if checked.get(ver) != 'ok']
        if not missing:
            return []
        downloaded: list[str] = []
        proxy_args: list[str] = ['-e', f'V3_CLI_LOCK_TIMEOUT={CLI_LOCK_TIMEOUT_SECONDS}']
        for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy'):
            if os.environ.get(key):
                proxy_args.extend(['-e', key])
        for ver in missing:
            cname = f'flower-cli-preload-{uuid.uuid4().hex[:16]}'
            command = [
                'docker', 'run', '--rm', '--name', cname,
                '--label', f'vibebench.cli-preload-owner={label_owner}',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                '--mount', f'type=bind,src={preload_root},dst=/cli',
                '--mount', f'type=bind,src={lock_root},dst=/run/v3',
                '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m',
                '--tmpfs', '/root:rw,nosuid,nodev,size=64m',
                '--tmpfs', '/var/log:rw,nosuid,nodev,size=32m',
                *proxy_args,
                '--entrypoint', '/usr/bin/timeout', account_image_id,
                f'--kill-after={CLI_INSTALL_KILL_AFTER_SECONDS}', str(CLI_INSTALL_TIMEOUT_SECONDS),
                '/usr/local/bin/v3-cli-version', ver,
            ]
            try:
                proc = subprocess.run(
                    command, capture_output=True, text=True,
                    timeout=CLI_INSTALL_TIMEOUT_SECONDS + CLI_INSTALL_KILL_AFTER_SECONDS + 15,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                try:
                    docker('rm', '-f', cname, timeout=20)
                except RuntimeError:
                    pass
                raise CliVersionPrepareError('timeout', ver) from error
            if proc.returncode != 0:
                raise classify_cli_exit_code(proc.returncode, ver)
            verified = self._check_local_preloaded_cli(account_image_id, preload_root, {ver: versions[ver]})
            ver_status = verified.get(ver, 'receipt_failed')
            if ver_status != 'ok':
                raise CliVersionPrepareError(ver_status, ver)
            downloaded.append(ver)
        return downloaded

    def _verify_build_manifests(self, release: dict, folder: Path, *, download: bool) -> dict | None:
        # 原始联合清单也逐字节核对，外层签名不能替代构建来源证据。
        paired_kernel = None
        for role in ROLES:
            asset = release['build_manifests'][role]
            path = folder / asset['name']
            if download and not path.exists():
                raw = fetch_bytes(f'{DOWNLOAD_ROOT}/{release["release"]}/{asset["name"]}', asset['size'])
                if len(raw) != asset['size'] or hashlib.sha256(raw).hexdigest() != asset['sha256']:
                    raise ValueError('原始构建清单摘要不符')
                atomic_text(path, raw.decode())
            raw = safe_read(path)
            if len(raw) != asset['size'] or hashlib.sha256(raw).hexdigest() != asset['sha256']:
                raise ValueError('缓存构建清单摘要不符')
            source = strict_json(raw)
            entry = release[role]
            if (source.get('schema') != 3 or source.get('release') != entry['release']
                    or source.get('parent_revision') != entry['revision']
                    or any(source['images'][role].get(key) != entry[key] for key in ('reference', 'registry_digest', 'config_digest'))):
                raise ValueError('平台组件与原始构建清单不一致')
            if role == 'account' and 'tui_kernel' in source['images'][role]:
                paired_kernel = validate_kernel_identity(source['images'][role]['tui_kernel'])
        return paired_kernel

    def _verify_tui_kernel(self, release: dict, selection: dict, image: dict, paired_kernel: dict | None) -> None:
        actual = image_kernel_identity(image)
        # 控制单独换版时，复用账号镜像的标签由该镜像自身的已签名配置摘要绑定。
        if selection['account'] == release['account'] and actual != paired_kernel:
            raise ValueError('签名构建清单与实际账号镜像的 V2 内核制品不一致')
        if actual is not None:
            self._run_tui_kernel(image['Id'], 'verify', {'kernel': actual})

    def plan_tui_kernel(self, operation: dict) -> dict | None:
        """冻结中央节点的原版与目标制品。@param operation 原系统更新。@return 制品切换意图。"""
        before, after = operation['original']['selection'], operation['selected']['selection']
        original = self.verify_images(before)['account']
        # 完整来源选择相同就复用本次观察，最终健康仍核对实际运行来源。
        target = original if before['account'] == after['account'] else self.verify_images(after)['account']
        return rollout_request(original, target, operation['operation_id'])

    def _run_tui_kernel(self, image: str, action: str, request: dict) -> dict:
        directory = None
        if action != 'verify':
            self.values()
            directory = self.data / 'bench' / TUI_KERNEL_DIRECTORY
            if directory.resolve() != directory:
                raise ValueError('节点 V2 内核目录必须为真实路径')
        try:
            result = subprocess.run(kernel_command(image, action, directory), input=json.dumps(request).encode(),
                capture_output=True, timeout=KERNEL_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError('中央 V2 内核操作超时，请核对更新状态') from error
        if result.returncode:
            raise ValueError({'verify': '中央账号镜像的配套 V2 内核校验失败',
                'stage': '中央配套 V2 内核入库失败',
                'apply': '中央配套 V2 内核激活失败，请核对活动版本和原更新',
                'restore': '中央原 V2 内核恢复失败，请核对活动版本和原更新'}[action])
        return kernel_receipt(action, request, result.stdout)

    def update_tui_kernel(self, plan: dict, action: str) -> dict:
        """登记、激活或恢复冻结的中央内核。@param plan 原作业意图。@param action 制品操作。@return 实测内核选择。"""
        return self._run_tui_kernel(plan['image'], action, plan['request'])

    def tui_kernel_rollout_blockers(self, plan: dict) -> list[str]:
        """核对原 sender 对中央内核目录的实际占用。@param plan 原内核切换意图。@return 尚未停止或换版的环境。"""
        target = plan['request']['target_image']
        directory = str(self.data / 'bench' / TUI_KERNEL_DIRECTORY)
        labels = {'vibebench.product': 'v3', 'vibebench.deployment': self.policy['deployment'],
            'vibebench.role': 'account-sender'}
        # 环境快照可能因占锁而省略角色，也可能还未登记 Docker 已创建的容器。
        filters = [f'--filter=label={key}={value}' for key, value in labels.items()]
        ids = docker('ps', '-aq', '--no-trunc', *filters).split()
        senders = json.loads(docker('inspect', '--type', 'container', *ids)) if ids else []
        if {sender['Id'] for sender in senders} != set(ids):
            raise ValueError('中央 sender 容器状态待核对')
        blockers = set()
        for sender in senders:
            actual = sender['Config'].get('Labels') or {}
            if any(actual.get(key) != value for key, value in labels.items()):
                raise ValueError('中央 sender 容器归属待核对')
            # 只有挂载同一目录的发送器会观察到这次变更，独立节点有自己的目录。
            if sender['Image'] == target or not any(
                    mount.get('Source') == directory and mount.get('Destination') == TUI_KERNEL_MOUNT
                    for mount in sender['Mounts']):
                continue
            state = sender['State']
            if state['Running'] is not False or state['Restarting'] is not False or state['Pid'] != 0:
                blockers.add(actual['vibebench.environment'])
        return sorted(blockers)

    def _project_library_binding(self, control: dict, image: dict) -> dict | None:
        config = image['Config']
        if (config.get('Labels') or {}).get(PROJECT_LIBRARY_PREPARATION) != '1':
            return None
        source = next((item.partition('=')[2] for item in (config.get('Env') or [])
            if item.startswith('PROJECT_LIBRARY_DIR=')), '/repo/project_library')
        return {'deployment': self.policy['deployment'], 'release': control['release'],
            'image_digest': control['config_digest'], 'reference': control['reference'], 'source': source}

    def _prepared_project_library(self, binding: dict, fingerprint: str | None = None) -> dict:
        path = self.root / 'socket' / project_library_receipt_name(binding['release'])
        receipt = strict_json(safe_read(path, PROJECT_LIBRARY_RECEIPT_LIMIT, private=True), PROJECT_LIBRARY_RECEIPT_LIMIT)
        entry = receipt.get('entry')
        if (receipt.get('binding') != binding or not isinstance(entry, dict)
                or entry.get('source') != binding['source']
                or (fingerprint is not None and receipt.get('fingerprint') != fingerprint)):
            raise ValueError('项目库准备记录与候选镜像不符')
        verify_prepared_metadata(self.data / 'bench', entry)
        return receipt

    def _prepare_project_library(self, binding: dict, image_id: str, *, fingerprint: str | None = None,
            original_control: dict | None = None) -> None:
        self.values()
        try:
            self._prepared_project_library(binding)
            return
        except (ValueError, OSError):
            # 准备记录丢失或冻结目录变化时，用已核验的镜像重新校验。
            pass
        path = self.root / 'socket' / project_library_receipt_name(binding['release'])
        receipt = {'binding': binding}
        if isinstance(fingerprint, str) and SHA_RE.fullmatch(fingerprint) and binding['source'] == '/repo/project_library':
            # 摘要来自已核对的镜像配置。只承接已安装来源对应的本机回执，候选仍持有独立绑定。
            receipt['fingerprint'] = fingerprint
            if original_control is not None:
                original_binding = {**binding, 'release': original_control['release'],
                    'image_digest': original_control['config_digest'], 'reference': original_control['reference']}
                try:
                    original = self._prepared_project_library(original_binding, fingerprint)
                except (ValueError, OSError):
                    pass
                else:
                    atomic_json(path, {**receipt, 'entry': original['entry']})
                    return
        bench = self.data / 'bench'
        mounts = []
        for relative in ('project-library', 'project-artifacts/objects'):
            host = bench / relative
            host.mkdir(parents=True, exist_ok=True, mode=0o700)
            if host.resolve() != host:
                raise ValueError('项目库准备数据目录必须为真实路径')
            mounts.extend(('--mount', f'type=bind,src={host},dst=/data/{relative}'))
        name = f"{binding['deployment']}-project-library-{binding['release']}"
        label = 'vibebench.project-library-owner=' + name

        def remove_interrupted():
            ids = docker('ps', '-aq', '--filter', 'label=' + label).split()
            if not ids:
                return
            containers = json.loads(docker('inspect', *ids))
            for item in containers:
                if (item['Name'] == '/' + name and item['Image'] == image_id
                        and (item['Config'].get('Labels') or {}).get('vibebench.project-library-owner') == name):
                    docker('stop', item['Id'], timeout=20)

        remove_interrupted()
        try:
            raw = docker('run', '--rm', '--name', name, '--label', label, '--network', 'none',
                '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', *mounts,
                '--entrypoint', 'python3', image_id, '-m', 'project_library_preparation', binding['source'], '/data', timeout=1800)
        except subprocess.TimeoutExpired as error:
            remove_interrupted()
            raise TimeoutError('候选项目库准备超时，原版继续接单') from error
        except RuntimeError as error:
            raise ValueError('候选项目库完整校验或注册失败，原版继续接单') from error
        entry = strict_json(raw.encode(), PROJECT_LIBRARY_RECEIPT_LIMIT)
        if entry.get('source') != binding['source']:
            raise ValueError('项目库准备来源与候选镜像不符')
        verify_prepared_metadata(bench, entry)
        atomic_json(path, {**receipt, 'entry': entry})

    def _load_release_bundle(self, release: dict, folder: Path, report, *, record_image=None) -> None:
        if release['build_manifests']['control'] != release['build_manifests']['account']:
            raise ValueError('混合来源需按各自镜像摘要获取')
        bundle = release['bundle']
        destination = folder / bundle['name']

        def publish(state, total):
            report({'source': 'bundle', 'component': 'bundle', 'state': state,
                'downloaded_bytes': total, 'total_bytes': bundle['size'] if state != 'cached' else None})

        if not destination.exists():
            temporary = folder / (bundle['name'] + '.partial')
            temporary.unlink(missing_ok=True)
            # 仅为实际新增的离线文件预留空间；Docker 自行处理共享层和镜像存储的容量。
            available = shutil.disk_usage(folder).free
            if available < bundle['size']:
                raise ValueError(f'离线镜像包缓存空间不足：需要 {bundle["size"]} 字节，可用 {available} 字节')
            opener = build_opener(ProxyHandler({}), ReleaseRedirect())
            request = Request(f'{DOWNLOAD_ROOT}/{release["release"]}/{bundle["name"]}', headers={'User-Agent': 'vibebench-system-updater/1'})
            digest, total, deadline = hashlib.sha256(), 0, time.monotonic() + 1800
            publish('downloading', total)
            try:
                with opener.open(request, timeout=15) as response, temporary.open('xb') as output:
                    os.fchmod(output.fileno(), 0o600)
                    while chunk := response.read1(1024 * 1024):
                        total += len(chunk)
                        if total > bundle['size'] or time.monotonic() > deadline:
                            raise ValueError('镜像包下载超过大小或时间限制')
                        digest.update(chunk)
                        output.write(chunk)
                        publish('downloading', total)
                    output.flush()
                    os.fsync(output.fileno())
                if total != bundle['size'] or digest.hexdigest() != bundle['sha256']:
                    raise ValueError('镜像包下载摘要不符')
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
            publish('loading', total)
        else:
            publish('cached', 0)
        if record_image is not None:
            # 同批离线包可能导入未进入实际组合的账号镜像，两个写入意图分别登记。
            existing = {role: self._image_exists(release[role]) for role in ROLES}
            for role in ROLES:
                record_image(role, release[role], 'bundle', existing[role], None)
        load_bundle(folder / release['build_manifests']['control']['name'], destination)
        if record_image is not None:
            for role in ROLES:
                image = self._image_inspect(release[role]['reference'])
                if image is not None:
                    record_image(role, release[role], 'bundle', existing[role], image['Id'])

    def fast_transition(self, original: dict, selected: dict) -> bool:
        """核对原程序与候选同具中央快速换版能力。:param original: 原组合。:param selected: 候选组合。:return: 能力可用。"""
        before, after = (self.verify_images(entry['selection']) for entry in (original, selected))
        for images in (before, after):
            if any((image['Config'].get('Labels') or {}).get('vibebench.fast-system-update') != '1' for image in images.values()):
                return False
        if not self._supports_kernel_rollout(before, after):
            return False
        return self.request('gateway', '/admin/runtime/system-update/status').get('inference_cutover') is True

    def supports_local_rollout(self, original: dict, selected: dict) -> bool:
        """核对双端控制能解释账号后台记录。@param original 原组合。@param selected 候选组合。@return 可分步切换。"""
        before, after = (self.verify_images(value['selection']) for value in (original, selected))
        return (all((images['control']['Config'].get('Labels') or {}).get('vibebench.local-account-rollout') == '1'
                    for images in (before, after))
                and self._supports_kernel_rollout(before, after)
                and self._supports_agy_account_rollout(before, after))

    @staticmethod
    def _supports_agy_account_rollout(before: dict, after: dict) -> bool:
        """校验来源与目标账号镜像的 AGY 能力标签是否允许控制面先切换、本机账号后台滚动。

        :param before: 当前已安装双镜像 inspect 元数据。
        :param after: 目标候选双镜像 inspect 元数据。
        :return: 允许本机账号后台滚动时为 True；须同步重建后再开放准入时为 False。
        """
        # 阶段 2 纯 1.6.1 账号镜像已移除 1520 能力标签；若经历史「安装」切回仍含 1520 标签的旧双执行体目标
        # （如 v1.68.0），旧控制端会在后台重建完成前因缺少 1520 标签对本机 AGY 账号返回 503，须降级为同步重建。
        before_labels = before['account']['Config'].get('Labels') or {}
        after_labels = after['account']['Config'].get('Labels') or {}
        before_has_1520 = TUI_BACKEND in (before_labels.get(CANDIDATE_LABEL) or '').split(',')
        after_has_1520 = TUI_BACKEND in (after_labels.get(CANDIDATE_LABEL) or '').split(',')
        return before_has_1520 or not after_has_1520

    @staticmethod
    def _supports_kernel_rollout(before: dict, after: dict) -> bool:
        # 缺少内核配套能力的历史控制端，需要原控制端在节点排空后恢复内核。
        return (before['account']['Id'] == after['account']['Id']
                or image_kernel_identity(before['account']) is None
                or (after['control']['Config'].get('Labels') or {}).get(KERNEL_ROLLOUT_LABEL) == '1')

    def _runtime_snapshot(self, central_only: bool = False, timeout: float = 15, *, on_status=None,
                          control_only: bool = False) -> dict:
        """读取实际证据。:param central_only: 中央范围。:param timeout: 调用期限。:param on_status: 状态观察。:return: 快照。"""
        body = {'central_only': True} if central_only else {}
        if control_only:
            body['control_only'] = True
        options = {} if on_status is None else {'on_status': on_status}
        evidence = self.request('orchestrator', '/internal/v3/system-updates/snapshot', body, timeout=timeout, **options)
        if central_only and evidence.get('scope') != ('control' if control_only else 'central'):
            raise ValueError('编排服务没有返回中央快速换版证据')
        return evidence

    def capture(self, current: dict, central_only: bool = False, *, control_only: bool = False) -> dict:
        """冻结当前实际部署及身份，后续动作逐项对照。

        :param current: 当前安装记录。
        :return: 私有维护前证据。
        """
        self.values()
        images = self.verify_images(current['selection'])
        controls = self.controls()
        for item in controls.values():
            if not _container_image_matches(item['Image'], images['control']['Id'],
                    {**current['selection']['control'], 'digest': current['selection']['control']['config_digest']}):
                raise ValueError('实际控制服务与当前安装记录不符')
        evidence = self._runtime_snapshot(central_only, control_only=True) if control_only else self._runtime_snapshot(central_only)
        if control_only and evidence.get('phase') != 'blocked':
            # P1-07：首次 control_only 采集若与更新页只读轮询撞锁，做 1.5s 有界重读以确保写入 operation['before']
            # 的环境角色与镜像归属完整，避免蓝绿放行后 stage_local_rollout 误判 needs_check。
            lock_deadline = time.monotonic() + 1.5
            while has_only_transient_env_lock_blockers(evidence) and time.monotonic() < lock_deadline:
                time.sleep(0.15)
                evidence = self._runtime_snapshot(central_only, control_only=True)
        if evidence.get('agy_update_blockers'):
            raise ValueError('。'.join(evidence['agy_update_blockers']))
        if evidence.get('phase') != 'blocked' and not control_only:
            self._require_v2_tools_complete(self.request('gateway', '/admin/runtime/system-update/status'))
        deadline = time.monotonic() + 5
        while evidence.get('phase') == 'blocked' and (evidence.get('ready') is not True
                or control_only and any(not item.get('roles')
                    and '环境正在维护，镜像归属待核对' in item.get('blockers', [])
                    for item in evidence['environments'])):
            # 已排空后的冻结必须使用完整快照；历史程序的只读占锁不能变成缺失角色来源。
            if time.monotonic() >= deadline:
                raise ValueError('维护冻结快照仍有未收口活动或未知证据')
            time.sleep(0.1)
            evidence = self._runtime_snapshot(central_only, control_only=True) if control_only else self._runtime_snapshot(central_only)
        if control_only and evidence.get('phase') == 'blocked':
            gateway = self.request('gateway', '/admin/runtime/system-update/status')
            if (gateway.get('phase') != 'blocked' or gateway.get('epoch') != evidence.get('epoch')
                    or gateway.get('operation_id') != evidence.get('operation_id') or gateway.get('active') != 0):
                raise ValueError('控制切换前网关活动或维护代次发生变化')
        network = deployment_network_names(self.policy['deployment'])[0] if control_only else None
        return {'controls': {role: {'id': item['Id'], 'image_id': item['Image'],
            **({'management_address': item['NetworkSettings']['Networks'].get(network, {}).get('IPAddress')} if network else {})}
            for role, item in controls.items()},
            'env_sha256': hashlib.sha256(safe_read(self.env, private=True)).hexdigest(),
            'metadata': self.metadata(), 'environments': evidence['environments'], 'nodes': evidence.get('nodes', []),
            **({'stopped_gate_nodes': evidence['stopped_gate_nodes']} if evidence.get('stopped_gate_nodes') else {})}

    def block(self, operation: dict) -> None:
        """原子发布本次维护门禁。

        :param operation: 已持久化的原操作及 epoch。
        :return: None。
        """
        current = read_gate(self.gate, self.policy['deployment'])
        if current['phase'] != 'idle' and (current['operation_id'] != operation['operation_id'] or current['epoch'] != operation['epoch']):
            raise ValueError('已有其他维护操作占有部署')
        atomic_json(self.gate / 'admission.json', {'schema_version': 1, 'deployment': self.policy['deployment'],
            'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'phase': 'blocked',
            'target_release': operation['target']['release'], 'revision': operation['revision'], 'created_at': operation['created_at']})

    def _stopped_node_gate(self, operation: dict, peer: dict, action: str) -> bool:
        """转发本次操作并核对节点回执。@param operation 原操作。@param peer 原节点。@param action 冻结或释放。@return 是否完成。"""
        scope = {key: operation[key] for key in ('operation_id', 'epoch')}
        reply = self.request('orchestrator', '/internal/v3/system-updates/stopped-node-gate',
            {**scope, 'peer': peer, 'action': action})
        if (any(reply.get(key) != value for key, value in scope.items())
                or reply.get('node_key') != peer['node_key'] or type(reply.get('done')) is not bool):
            raise ValueError('历史环境节点门禁回执与原维护操作不符')
        return reply['done']

    def freeze_stopped_nodes(self, operation: dict, save) -> bool:
        """在自然排空期间接管实际参与停机核验的节点。

        :param operation: 已持有中央门禁的安装或回退操作。
        :param save: 将节点意图写入原操作日志。
        :return: 需要的远端门禁均已接管时为真。
        """
        gateway = self._cutover_status(operation)
        self._require_v2_tools_complete(gateway)
        central = self._runtime_snapshot(True, control_only=True)
        if (central.get('phase') != 'blocked' or central.get('epoch') != operation['epoch']
                or central.get('operation_id') != operation['operation_id']):
            raise ValueError('原编排尚未接管本次节点维护门禁')
        # 已经领到的中央作业可能还要访问 SSH，待其正常结束再冻结原节点。
        if gateway.get('active') != 0 or central.get('active') != 0:
            return False
        issued = operation.setdefault('stopped_gate_intents', [])
        for peer in operation['before']['stopped_gate_nodes']:
            if peer not in issued:
                # 远端可能已经落盘而回复丢失。先写本地意图，恢复时才能找到应当释放的原节点。
                issued.append(peer)
                save()
            if not self._stopped_node_gate(operation, peer, 'freeze'):
                return False
        return True

    def drained(self, operation: dict) -> dict:
        """取得同一 epoch 的双端接管和真实排空证明。

        :param operation: 本次冻结操作。
        :return: ready、阻塞项及环境快照。
        """
        rolling = operation.get('rolling_accounts') is True
        runtime = self._runtime_snapshot(True, control_only=True) if rolling else self._runtime_snapshot(operation.get('fast_transition', False))
        if runtime.get('agy_update_blockers'):
            raise ValueError('。'.join(runtime['agy_update_blockers']))
        gateway = self.request('gateway', '/admin/runtime/system-update/status')
        if not rolling:
            self._require_v2_tools_complete(gateway)
        if any(value.get('phase') != 'blocked' or value.get('epoch') != operation['epoch'] for value in (gateway, runtime)):
            raise ValueError('部署维护接管代次不一致')
        if runtime.get('stopped_gate_nodes', []) != operation.get('before', {}).get('stopped_gate_nodes', []):
            raise ValueError('排空期间历史环境的参与节点已变化')
        node_removals = [] if rolling else runtime.get('node_removals', [])
        removal_retries = [item['name'] for item in node_removals if item['state'] == 'needs_check']
        if removal_retries:
            raise ValueError('请在节点管理重试移除后再更新平台：' + '、'.join(removal_retries[:3]))
        if node_removals and runtime.get('active') == 0:
            raise ValueError('节点移除等待续接，请等待节点移除完成后再更新平台')
        return {'ready': gateway.get('active') == 0 and runtime.get('ready') is True,
            'blockers': (['网关仍有在途活动'] if gateway.get('active') else []) + runtime.get('blockers', []),
            'environments': runtime['environments']}

    @staticmethod
    def _require_v2_tools_complete(gateway: dict) -> None:
        if gateway.get('tui_tool_pending') is True:
            raise ValueError('请先完成原 V2 工具轮，再更新或回退服务')

    def _cutover_status(self, operation: dict) -> dict:
        status = self.request('gateway', '/admin/runtime/system-update/status')
        if (status.get('phase') != 'blocked' or status.get('operation_id') != operation['operation_id']
                or status.get('epoch') != operation['epoch']):
            raise ValueError('网关维护接管代次不一致')
        return status

    def cancel_inference(self, operation: dict) -> bool:
        """通知原网关关闭推理，或保留待回执并等待实际流量排空。
        :param operation: 冻结的更新操作。
        :return: 已接受取消全部当前生成时为真，旧 V2 保护轮沿原排空期限。
        """
        rolling = operation.get('rolling_accounts') is True
        status = self._cutover_status(operation)
        if not operation.get('fast_transition') and not (rolling
                and status.get('inference_cutover') is True and status.get('tui_receipt_cutover') is True):
            return False
        scoped = rolling and status.get('tui_receipt_cutover') is True
        # 旧网关只有全局取消。账号环境由滚动流程保留时，沿已关闭的准入自然排空。
        if not scoped and status.get('tui_tool_pending') is True:
            return False
        body = {key: operation[key] for key in ('operation_id', 'epoch')}
        if scoped:
            body['preserve_tui'] = True
            if status.get('tui_inference_cutover') is True:
                # 原已保存工具组继续保全，当前生成按同一维护信号持久取消。
                body['cancel_tui_inference'] = True
        try:
            receipt = self.request('gateway', '/admin/runtime/system-update/cutover', body, timeout=5)
        except HTTPError as error:
            # 发起取消前可能刚登记回执。只有旧网关的精确拒绝及同代门禁才能转入自然排空。
            if not rolling or scoped or error.code != 503:
                raise
            with error:
                rejection = strict_json(error.read(4097), 4096)
            if rejection.get('error') != 'service unavailable: 请先完成原 V2 工具轮，再切换服务':
                raise
            self._cutover_status(operation)
            return False
        if receipt.get('accepted') is not True or any(receipt.get(key) != value for key, value in body.items()):
            raise ValueError('网关推理取消回执归属无效')
        return not scoped or body.get('cancel_tui_inference') is True

    def _archive_restored_node_jobs(self, operation: dict) -> None:
        """归档旧编排器不能重用的已恢复节点记录。"""
        for node in operation['before'].get('nodes', []):
            node_key = node.get('node_key', '')
            preparation = node.get('preparation') or {}
            if (node.get('kind') != 'ssh' or not isinstance(node_key, str)
                    or not re.fullmatch('[a-f0-9]{32}', node_key) or preparation.get('state') != 'prepared'):
                continue
            current = self.data / 'bench' / 'cluster-private' / node_key / 'maintenance/current.json'
            try:
                raw = safe_read(current, NODE_MAINTENANCE_JOURNAL_LIMIT, private=True)
            except FileNotFoundError:
                continue
            job = strict_json(raw, NODE_MAINTENANCE_JOURNAL_LIMIT)
            if job.get('phase') != 'platform_restored':
                continue
            prior_id = job.get('platform_operation', '')
            job_id = job.get('job_id', '')
            try:
                if str(uuid.UUID(prior_id)) != prior_id or prior_id == operation['operation_id']:
                    raise ValueError('旧节点恢复记录操作身份无效')
            except (TypeError, AttributeError) as error:
                raise ValueError('旧节点恢复记录操作身份无效') from error
            previous = self.root / 'operations' / prior_id / 'operation.json'
            try:
                prior = strict_json(safe_read(previous, NODE_MAINTENANCE_JOURNAL_LIMIT, private=True), NODE_MAINTENANCE_JOURNAL_LIMIT)
            except (OSError, ValueError) as error:
                raise ValueError('旧节点恢复记录缺少可核对的宿主回执') from error
            restored_nodes = (prior.get('cluster_nodes') or {}).get('nodes', [])
            if (prior.get('phase') != 'restored' or prior.get('operation_id') != prior_id or prior.get('epoch') != job.get('platform_epoch')
                    or job.get('node_id') != node['id'] or job.get('node_key') != node_key
                    or job.get('old_release') != preparation.get('release') or not isinstance(job_id, str)
                    or not re.fullmatch('[a-f0-9]{32}', job_id)
                    or not any(item.get('node_id') == node['id'] and item.get('node_key') == node_key
                        and item.get('job_id') == job_id and item.get('phase') == 'platform_restored' for item in restored_nodes)):
                raise ValueError('旧节点恢复归属需要核对')
            archive = current.with_name(job_id + '.json')
            if archive.exists() and safe_read(archive, NODE_MAINTENANCE_JOURNAL_LIMIT, private=True) != raw:
                raise ValueError('旧节点维护归档与恢复记录不一致')
            # 旧版仍会读取 current.json。只移动已恢复记录，保留原字节供后续核对。
            directory = directory_fd(current.parent)
            try:
                os.replace(current.name, archive.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                os.close(directory)

    def prepare_nodes(self, operation: dict, selected: dict, save, cancelled) -> None:
        """冻结并收齐同代Node备份，长备份在原后台操作中等待。

        :param operation: 原宿主维护操作。
        :param selected: 已验证目标来源。
        :param save: 原持久回调。
        :param cancelled: 原取消读取器。
        :return: None；取消后由原abandon恢复已停止节点。
        """
        expected = {row['id'] for row in operation['before'].get('nodes', [])}
        if not expected:
            return
        self._archive_restored_node_jobs(operation)
        body = {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'prepare',
            'target_release': selected['release']['release'], 'control_release': selected['selection']['control']['release'], 'control_image': selected['selection']['control']['reference'],
            'account_image': selected['selection']['account']['reference'], 'account_release': selected['selection']['account']['release']}
        # 排空因节点移除结束时，只收口本次实际提交过的节点备份。
        operation['node_backup_requested'] = True
        save()
        self.request('orchestrator', '/internal/v3/system-updates/nodes', body, timeout=30)
        cancel_sent = False
        while True:
            if cancelled() and not cancel_sent:
                self.request('orchestrator', '/internal/v3/system-updates/nodes',
                    {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'cancel-preparation'})
                cancel_sent = True
            status = self.request('orchestrator', '/internal/v3/system-updates/nodes',
                {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'status'})
            nodes = [row for row in status['nodes'] if row['node_id'] in expected]
            operation['cluster_nodes'] = {'phase': 'backing_up', 'nodes': nodes}
            save()
            if any(row.get('preparation', {}).get('state') == 'failed' and not row['running'] for row in nodes):
                raise ValueError('节点完整备份未完成，原节点维护记录已保留')
            if cancelled() and not any(row['running'] for row in nodes):
                return
            if expected == {row['node_id'] for row in nodes if row['phase'] == 'backed_up' and not row['running']}:
                operation['cluster_nodes']['phase'] = 'backed_up'
                operation['cluster_backups'] = nodes
                save()
                return
            if (not cancelled() and any(not row['running'] and row.get('preparation', {}).get('phase') == 'waiting'
                    and row.get('preparation', {}).get('retry_at', 0) <= time.time() for row in nodes)):
                self.request('orchestrator', '/internal/v3/system-updates/nodes', body, timeout=30)
            time.sleep(1)

    def _managed_ssh_nodes_readonly(self) -> list[dict]:
        """以只读方式查询中央库中全部已安装受管 SSH 节点（含暂停接单节点），供兼容全停门禁核对完整性。

        :return: ``[{'node_id': int, 'name': str}]`` 列表；库或表缺失时返回空列表。
        """
        database = self.data / 'bench/db.sqlite'
        if not database.is_file():
            return []
        try:
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute('PRAGMA query_only=ON')
                rows = connection.execute(
                    "SELECT id,name,preparation_json FROM cluster_nodes "
                    "WHERE kind='ssh' AND deleted_at IS NULL ORDER BY id"
                ).fetchall()
        except sqlite3.Error:
            return []
        managed = []
        for row in rows:
            try:
                saved = json.loads(row['preparation_json'] or '{}')
            except ValueError:
                saved = {}
            if saved.get('release') or saved.get('current_release'):
                managed.append({'node_id': int(row['id']), 'name': str(row['name'] or f"节点 {row['id']}")[:64]})
        return managed

    @staticmethod
    def _read_ssh_node_fingerprints(db_path: Path) -> dict[int, tuple[str, int, str]]:
        """只读采集当前受管 SSH 节点的关键身份，用于识别预取窗口内的节点配置漂移。

        @param db_path 中央 bench SQLite 文件路径。
        @return ``{node_id: (node_key, revision, config_json)}`` 映射；缺表或缺列时返回空字典。
        """
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA busy_timeout=5000')
            cols = {row[1] for row in db.execute('PRAGMA table_info(cluster_nodes)')}
            if not {'id', 'node_key', 'revision', 'config_json', 'kind', 'deleted_at'} <= cols:
                return {}
            return {
                int(row[0]): (row[1], int(row[2]), row[3])
                for row in db.execute(
                    "SELECT id, node_key, revision, config_json FROM cluster_nodes WHERE kind='ssh' AND deleted_at IS NULL"
                )
            }

    def prefetch_nodes(self, operation: dict, selected: dict, save, cancelled, *, emit=None,
                       include_disabled: bool = False) -> None:
        """在原版接单时用可信候选预取节点材料，取消只收口本维护容器。

        @param operation 原操作。@param selected 已验证目标。@param save 持久回调。
        @param cancelled 本次取消状态。@param emit 可选脱敏进度事件回调。
        @param include_disabled 兼容全停模式纳入已暂停接单的受管节点一并核验。@return 无；离线节点继续原独立同步。
        """
        image = self.verify_images(selected['selection'])['control']
        if (image['Config'].get('Labels') or {}).get('vibebench.node-image-prefetch') != '1':
            if include_disabled:
                missing = self._managed_ssh_nodes_readonly()
                if missing:
                    operation['cluster_nodes'] = {
                        'phase': 'partial',
                        'nodes': [
                            {'node_id': item['node_id'], 'name': item['name'], 'phase': 'failed', 'running': False,
                             'preparation': {'state': 'failed', 'phase': 'failed',
                                             'reason': '候选版本不支持停机前节点材料预取'}}
                            for item in missing
                        ],
                    }
                    save()
            return
        bench = self.data / 'bench'
        folder = self.root / 'operations' / operation['operation_id']
        if bench.resolve() != bench:
            raise ValueError('节点材料准备资料根必须为真实路径')
        name = 'flower-node-prefetch-' + operation['operation_id']
        label = 'vibebench.node-prefetch-owner=' + operation['operation_id']

        if operation.get('node_prefetch_image', image['Id']) != image['Id']:
            raise ValueError('节点材料准备的候选镜像已变化')
        # 意图先落盘，执行器掉电后仍可精确收口本次维护容器。
        operation['node_prefetch_image'] = image['Id']
        request = {key: operation[key] for key in ('operation_id', 'epoch', 'target_release')}
        request.update(deployment=self.policy['deployment'], selection=selected['selection'],
                       include_disabled=bool(include_disabled))
        operation['cluster_nodes'] = {'phase': 'prefetching', 'nodes': []}
        save()
        if cancelled():
            self.cancel_node_prefetch(operation, save)
            operation['cluster_nodes']['phase'] = 'cancelled'
            save()
            return
        bench_db = bench / 'db.sqlite'
        if bench_db.is_symlink():
            raise ValueError('节点材料准备数据库不能为链接')
        staging_dir: Path | None = None
        pre_nodes: dict[int, tuple[str, int, str]] | None = None
        data_mounts = ['--mount', f'type=bind,src={bench},dst=/data,readonly']
        try:
            if bench_db.is_file():
                # bench/db.sqlite 启用了 WAL 模式，直接按 readonly 挂载会导致容器内 SQLite 无法建/映射 -shm；
                # 在宿主经 SQLite 在线备份生成独立 DELETE 模式副本供容器只读消费，cluster-private 仍直挂只读不复制私钥。
                private_root = bench / 'cluster-private'
                if private_root.is_symlink():
                    raise ValueError('节点材料准备凭据目录不能为链接')
                staging_dir = folder / f'.prefetch-data-{uuid.uuid4().hex[:12]}'
                private_directory(staging_dir)
                snapshot_db = staging_dir / 'db.sqlite'
                with closing(sqlite3.connect(bench_db.as_uri() + '?mode=ro', uri=True)) as source_db:
                    source_db.execute('PRAGMA busy_timeout=5000')
                    with closing(sqlite3.connect(snapshot_db)) as target_db:
                        source_db.backup(target_db)
                        target_db.execute('PRAGMA journal_mode=DELETE')
                os.chmod(snapshot_db, 0o600)
                pre_nodes = self._read_ssh_node_fingerprints(snapshot_db)
                data_mounts = ['--mount', f'type=bind,src={staging_dir},dst=/data,readonly']
                if private_root.is_dir():
                    (staging_dir / 'cluster-private').mkdir(mode=0o700)
                    data_mounts.extend(['--mount', f'type=bind,src={private_root},dst=/data/cluster-private,readonly'])
            command = ['docker', 'run', '--rm', '-i', '--name', name, '--label', label,
                '--network', 'host', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                *data_mounts,
                '--mount', f'type=bind,src={folder},dst=/operation,readonly',
                '--mount', 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
                '--tmpfs', '/run/node-prefetch:mode=0700', '--tmpfs', '/tmp:mode=1777',
                '--entrypoint', 'python3', image['Id'], '-m', 'system_update_prefetch']
            if (image['Config'].get('Labels') or {}).get(PREFETCH_RECORD_LABEL) == '1':
                receipts = folder / 'prefetch-records'
                private_directory(receipts)
                operation['node_prefetch_records'] = True
                save()
                # 只有逐角色回执目录可写，节点库、SSH 凭据与原操作撤销凭证保持只读。
                command[2:2] = ['--mount', f'type=bind,src={receipts},dst={PREFETCH_RECORD_MOUNT}']
            payload = json.dumps(request).encode()
            stopping = False
            live_lock = Lock()
            live_nodes: dict[int, dict] = {}

            def handle_progress_line(raw_line: bytes) -> None:
                if not raw_line or len(raw_line) > 4096:
                    return
                try:
                    event = json.loads(raw_line.decode('utf-8', errors='strict'))
                except (ValueError, UnicodeError):
                    return
                if (not isinstance(event, dict) or event.get('type') != 'node_progress'
                        or type(event.get('node_id')) is not int):
                    return
                node_id = event['node_id']
                node_name = str(event.get('name') or f'节点 {node_id}')[:64]
                event_phase = event.get('phase')
                role = event.get('role')
                strategy = event.get('strategy')
                duration_ms = event.get('duration_ms')
                reason = event.get('reason')
                node_phase = ('prepared' if event_phase == 'ready' and role is None
                    else 'waiting' if event_phase == 'waiting'
                    else 'failed' if event_phase == 'failed'
                    else 'prefetching_cli' if event_phase == 'prefetching_cli'
                    else 'prefetching')
                prep_phase = ('prefetched' if node_phase == 'prepared' else node_phase)
                prep_state = ('prepared' if node_phase == 'prepared'
                    else 'failed' if node_phase == 'failed' else 'preparing')
                with live_lock:
                    entry = live_nodes.setdefault(node_id, {
                        'node_id': node_id, 'name': node_name, 'phase': node_phase, 'running': False,
                        'preparation': {'state': prep_state, 'phase': prep_phase},
                    })
                    entry['name'] = node_name
                    entry['phase'] = node_phase
                    entry['preparation'] = {'state': prep_state, 'phase': prep_phase,
                        **({'reason': str(reason)[:160]} if isinstance(reason, str) and reason else {})}
                    if strategy in ('cached', 'registry', 'ssh', 'ssh_fallback'):
                        entry['strategy'] = strategy
                    operation['cluster_nodes'] = {'phase': 'prefetching', 'nodes': [
                        dict(item) for _, item in sorted(live_nodes.items())]}
                    save()
                if emit is not None:
                    role_label = {'control': '控制镜像', 'account': '账号镜像'}.get(role, '')
                    strategy_label = {'cached': '命中缓存', 'registry': 'GHCR 增量拉取',
                        'ssh': 'SSH 传输', 'ssh_fallback': '降级 SSH 传输'}.get(strategy, '')
                    seconds = f' ({duration_ms / 1000:.1f}s)' if isinstance(duration_ms, int) and duration_ms >= 0 else ''
                    if event_phase == 'starting':
                        emit('node', 'info', f'节点 {node_name} 开始准备目标镜像')
                    elif event_phase == 'pulling' and role_label:
                        emit('node', 'info', f'节点 {node_name} {role_label}：{strategy_label or "准备中"}')
                    elif event_phase == 'fallback_ssh' and role_label:
                        emit('node', 'warning', f'节点 {node_name} {role_label} 仓库拉取失败，降级 SSH 传输')
                    elif event_phase == 'ready' and role_label:
                        emit('node', 'info', f'节点 {node_name} {role_label} 已就绪（{strategy_label}）{seconds}')
                    elif event_phase == 'ready':
                        emit('node', 'success', f'节点 {node_name} 目标镜像准备完成')
                    elif event_phase == 'waiting':
                        emit('node', 'warning', f'节点 {node_name} 暂未连通，待安装后自动同步')
                    elif event_phase == 'failed':
                        emit('node', 'warning', f'节点 {node_name} 镜像预取未完成，安装后将独立重试')

            def read_stderr(stream) -> None:
                try:
                    while True:
                        line = stream.readline(4097)
                        if not line:
                            break
                        handle_progress_line(line)
                finally:
                    try:
                        stream.close()
                    except OSError:
                        pass

            stderr_thread = None
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                # 具备真实可读 stderr 管道时在独立线程实时消费进度行，保持 communicate(timeout=0.2) 仅处理 stdin/stdout 无死锁。
                if isinstance(getattr(process, 'stderr', None), io.IOBase):
                    stderr_stream = process.stderr
                    process.stderr = None
                    stderr_thread = Thread(target=read_stderr, args=(stderr_stream,), daemon=True, name='v3-node-prefetch-stderr')
                    stderr_thread.start()
                try:
                    while True:
                        try:
                            raw, _ = process.communicate(payload, timeout=0.2)
                            break
                        except subprocess.TimeoutExpired:
                            payload = None
                            if cancelled():
                                stopping = True
                                # create可能尚未完成。撤销先落盘，并继续等原CLI实际结束及精确清理。
                                self.cancel_node_prefetch(operation, save)
                except BaseException:
                    self.cancel_node_prefetch(operation, save)
                    while True:
                        try:
                            process.communicate(timeout=0.2)
                            break
                        except subprocess.TimeoutExpired:
                            self.cancel_node_prefetch(operation, save)
                    raise
                finally:
                    if stderr_thread is not None:
                        stderr_thread.join(timeout=2)
        finally:
            if staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)
        if stopping or cancelled():
            self.cancel_node_prefetch(operation, save)
            operation['cluster_nodes']['phase'] = 'cancelled'
            save()
            return
        if process.returncode:
            raise ValueError('节点材料准备入口失败，原版继续接单')
        receipt = strict_json(raw, NODE_MAINTENANCE_JOURNAL_LIMIT)
        if any(receipt.get(key) != request[key] for key in ('operation_id', 'epoch', 'target_release')):
            raise ValueError('节点材料准备回执归属无效')
        nodes = list(receipt['nodes'])
        if pre_nodes is not None:
            # 预取容器消费的是静态备份副本；宿主在落盘前对活库复核节点配置漂移，维持原一致性边界。
            live_after = self._read_ssh_node_fingerprints(bench_db)
            for item in nodes:
                if not isinstance(item, dict) or type(item.get('node_id')) is not int:
                    continue
                node_id = item['node_id']
                if node_id in pre_nodes and live_after.get(node_id) != pre_nodes[node_id]:
                    item['phase'] = 'waiting'
                    prep = item.setdefault('preparation', {})
                    if isinstance(prep, dict):
                        prep.update(state='preparing', phase='waiting', reason='节点配置已变化，安装时重新准备')
                    item.pop('images', None)
        if include_disabled:
            # 历史候选镜像可能忽略 include_disabled 并漏报已暂停受管节点；宿主按只读中央库补齐缺失集合以防绕过停机门禁。
            reported_ids = {item.get('node_id') for item in nodes if isinstance(item, dict)}
            for item in self._managed_ssh_nodes_readonly():
                if item['node_id'] not in reported_ids:
                    nodes.append({
                        'node_id': item['node_id'],
                        'name': item['name'],
                        'phase': 'failed',
                        'running': False,
                        'preparation': {
                            'state': 'failed',
                            'phase': 'failed',
                            'reason': '候选版本预取未覆盖已暂停受管节点',
                        },
                    })
        # 目标来源已由verify_images核对。单节点问题继续原独立换版，保留具体原因供该节点重试。
        partial = any(node.get('phase') != 'prepared' for node in nodes)
        operation['cluster_nodes'] = {'phase': 'partial' if partial else 'prefetched', 'nodes': nodes}
        save()

    def cancel_node_prefetch(self, operation: dict, save) -> None:
        """按已保存意图收口本次节点预取，供取消及重启恢复共用。

        @param operation 原维护操作与冻结镜像ID。@param save 原操作持久回调。
        @return 无；外来容器保持待核对。
        """
        image = operation.get('node_prefetch_image')
        if not image:
            return
        if operation.get('node_prefetch_cancelled') is not True:
            operation['node_prefetch_cancelled'] = True
            save()
        name = 'flower-node-prefetch-' + operation['operation_id']
        label = 'vibebench.node-prefetch-owner=' + operation['operation_id']
        ids = docker('ps', '-aq', '--filter', 'label=' + label).split()
        for identifier in ids:
            try:
                item = json.loads(docker('inspect', identifier))[0]
            except RuntimeError:
                # --rm可在枚举后完成；只在原ID确已消失时视为收口。
                if docker('ps', '-aq', '--no-trunc', '--filter', 'id=' + identifier).strip():
                    raise
                continue
            if (item['Name'] != '/' + name or item['Image'] != image
                    or (item['Config'].get('Labels') or {}).get('vibebench.node-prefetch-owner') != operation['operation_id']):
                raise ValueError('节点材料准备容器归属需要核对')
            # 此容器仅做本次不可变材料I/O；一并回收尚处于created的迟到实例。
            try:
                docker('rm', '-f', item['Id'], timeout=20)
            except RuntimeError:
                if docker('ps', '-aq', '--no-trunc', '--filter', 'id=' + item['Id']).strip():
                    raise
        # 宿主异常重启后经 resume 调起本清理时，同步回收可能遗留的预取只读库临时副本。
        op_folder = self.root / 'operations' / operation['operation_id']
        if op_folder.is_dir() and not op_folder.is_symlink():
            for leftover in op_folder.glob('.prefetch-data-*'):
                if not leftover.is_symlink() and leftover.is_dir():
                    shutil.rmtree(leftover, ignore_errors=True)

    def resume_nodes(self, operation: dict, selected: dict, save) -> None:
        """等待新中央沿同一操作恢复托管Node。

        :param operation: 原维护及Node备份引用。
        :param selected: 当前已验证组合。
        :param save: 持久回调。
        :return: None；明确失败进入原组合恢复。
        """
        expected = {row['id'] for row in operation['before'].get('nodes', [])}
        if not expected:
            return
        while True:
            status = self.request('orchestrator', '/internal/v3/system-updates/nodes',
                {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'resume',
                    'target_release': selected['release']['release'], 'control_release': selected['selection']['control']['release']})
            nodes = [row for row in status['nodes'] if row['node_id'] in expected]
            operation['cluster_nodes'] = {'phase': 'synchronizing', 'nodes': nodes}
            save()
            if any((row.get('preparation', {}).get('state') == 'failed' or row['phase'] == 'rolled_back')
                    and not row['running'] for row in nodes):
                raise ValueError('节点换批未通过核验，正在保留原恢复范围')
            if expected == {row['node_id'] for row in nodes if row['phase'] == 'completed' and not row['running']
                    and row.get('preparation', {}).get('state') == 'prepared'
                    and row.get('preparation', {}).get('release') == selected['selection']['control']['release']}:
                operation['cluster_nodes']['phase'] = 'completed'
                save()
                return
            time.sleep(1)

    def restore_nodes(self, operation: dict, save, *, tui_kernel_only: bool = False) -> None:
        """恢复原Node范围；已重新接单的操作保留当前资料。

        :param operation: 原宿主操作及冻结Node引用。
        :param save: 持久回调。
        :param tui_kernel_only: 在原控制端不支持时先收口已激活的节点内核。
        :return: None；未知结果保留原平台维护。
        """
        if operation.get('fast_transition') or operation.get('rolling_accounts'):
            # 独立节点作业从当前中央已提交版本获取目标，切换前无需恢复节点进程。
            return
        expected = {row['id'] for row in operation['before'].get('nodes', [])}
        if not expected:
            return
        body = {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'restore',
            'preserve_data': bool(operation.get('release_started')) and not tui_kernel_only}
        if tui_kernel_only:
            body['tui_kernel_only'] = True
        self.request('orchestrator', '/internal/v3/system-updates/nodes', body)
        while True:
            status = self.request('orchestrator', '/internal/v3/system-updates/nodes',
                {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'status'})
            nodes = [row for row in status['nodes'] if row['node_id'] in expected]
            operation['cluster_nodes'] = {'phase': 'restoring', 'nodes': nodes}
            save()
            completed = {row['node_id'] for row in nodes if not row['running'] and
                (row.get('tui_kernel_restored') is True if tui_kernel_only else row['phase'] == 'platform_restored')}
            if expected == completed:
                operation['cluster_nodes']['phase'] = 'restored'
                save()
                return
            if any(row.get('preparation', {}).get('state') == 'failed' and not row['running'] for row in nodes):
                raise ValueError('节点恢复尚未完整核验，原快照和后来资料继续保留')
            if any(not row['running'] and row.get('preparation', {}).get('retry_at', 0) <= time.time() for row in nodes
                    if row['node_id'] not in completed):
                self.request('orchestrator', '/internal/v3/system-updates/nodes', body)
            time.sleep(1)

    def _compose(self, *arguments: str) -> None:
        self._compose_with_env(self.env, *arguments)

    def _compose_with_env(self, env_file: Path, *arguments: str) -> None:
        """核对受信模板摘要后按指定 env 文件执行 Docker Compose 命令。

        :param env_file: 本次使用的环境文件路径（蓝绿待机预热传 `candidate.env` 不触碰原 `self.env`）。
        :param arguments: 透传给 `docker compose` 的固定子命令参数。
        :return: None。
        """
        for name in ('compose_file', 'override_file'):
            path = Path(self.policy[name])
            if hashlib.sha256(safe_read(path)).hexdigest() != self.policy[name + '_sha256']:
                raise ValueError('受信 Compose 模板已经变化')
        docker('compose', '--env-file', str(env_file), '-f', self.policy['compose_file'],
            '-f', self.policy['override_file'], *arguments, timeout=240)

    def slot_controls(self, slot: str | None = None, *, require_both: bool = True) -> dict:
        """按部署与可选槽位标签定位双控制容器。

        :param slot: `'blue'` / `'green'` 或 `None`。
        :param require_both: 是否要求双容器齐全。
        :return: `{'gateway': ..., 'orchestrator': ...}`。
        """
        return _find_slot_controls(docker, self.policy['deployment'], self.data, slot=slot, require_both=require_both)

    def ingress_container(self, *, include_stopped: bool = False) -> dict | None:
        """查找本部署的内置 `v3-ingress` 容器。

        :param include_stopped: 为 True 时包含未启动容器，供首次蓝绿接管失败回滚清理。
        :return: inspect 对象或 None。
        """
        return _find_ingress_container(docker, self.policy['deployment'], include_stopped=include_stopped)

    def active_slot(self) -> str | None:
        """读取当前活跃蓝绿槽位名（`blue` / `green`）；单槽部署返回 None。:return: 槽位名或 None。"""
        if self.gate.is_dir():
            try:
                upstream = read_ingress_upstream(self.gate)
            except (OSError, ValueError):
                upstream = None
            if upstream:
                return upstream['active_slot']
        try:
            controls = self.controls(require_both=True)
        except Exception:
            return None
        slots = {((item.get('Config') or {}).get('Labels') or {}).get('vibebench.slot') for item in controls.values()}
        if len(slots) == 1:
            slot = next(iter(slots))
            if slot in ('blue', 'green'):
                return slot
        return None

    def slot_request(self, slot: str, service: str, path: str, body: dict | None = None, timeout: float = 15.0) -> dict:
        """直连指定槽位容器网桥 IP 发送内部控制请求。

        :param slot: `'blue'` 或 `'green'`。
        :param service: `'gateway'` 或 `'orchestrator'`。
        :param path: 内部端点路径。
        :param body: 可选 JSON 载荷。
        :param timeout: 超时秒数。
        :return: 响应 JSON 对象。
        """
        container = self.slot_controls(slot, require_both=False).get(service)
        if not container or not (container.get('State') or {}).get('Running'):
            raise RuntimeError(f'槽位 {slot} 的 {service} 容器未运行')
        return _send_slot_request(
            self.opener, self.root, self.values(), container,
            self.policy['deployment'], service, path, body=body, timeout=timeout,
        )

    def ingress_request(self, path: str, body: dict | None = None, timeout: float = 10.0) -> dict:
        """直连 `v3-ingress` 内部管理端口（`:5675`）。

        :param path: 管理路径（如 `/_ingress/status`）。
        :param body: 可选 JSON 载荷。
        :param timeout: 超时秒数。
        :return: 响应 JSON 对象。
        """
        ingress = self.ingress_container()
        if ingress is None:
            raise RuntimeError('内置 v3-ingress 容器未运行')
        return _send_ingress_request(
            self.opener, self.root, self.values(), ingress,
            self.policy['deployment'], path, body=body, timeout=timeout,
        )

    def refresh_account_firewall(self, control_containers: list[dict], *, timeout: int = 10) -> set[str]:
        """刷新本机运行中 `account-network` 容器的 `v3-network-guard` 管理白名单。

        :param control_containers: 需要放行的控制容器 inspect 列表。
        :param timeout: 单容器执行超时秒数。
        :return: 已生效的管理 IP 集合。
        """
        return refresh_local_account_firewall(
            docker, self.policy['deployment'], self.data, control_containers, timeout=timeout,
        )

    def can_bluegreen_cutover(self, operation: dict, selected: dict, plan: dict | None) -> dict:
        """切前只读三态判定本次更新路径：蓝绿热切、合法离线降级或安全中止保持在线。

        仅结构性非蓝绿（非安装、非滚动账号、未接入蓝绿单槽、镜像缺蓝绿能力标签）或不满足在线条件的 DDL 迁移
        才返回 `offline`；已确认属于蓝绿部署且非离线 DDL 时，遇运行期长任务、旧槽排空竞争、持续环境阻断或
        任何探针异常均严格返回 `abort`，绝不静默降级停服砍流。
        :param operation: 当前更新操作。
        :param selected: 目标选择记录。
        :param plan: schema 2 迁移计划或 None。
        :return: 三态决策字典（含 `decision`、`source_slot`、`reason` 及蓝绿模式下的 `migration_mode`/`pending_migrations`）。
        """
        if operation.get('action') != 'install':
            return {'decision': 'offline', 'source_slot': None, 'reason': '非安装操作须走离线路径'}
        if operation.get('rolling_accounts') is not True:
            return {'decision': 'offline', 'source_slot': None, 'reason': '当前版本组合不支持账号滚动，须走离线路径'}
        try:
            source_slot = self.active_slot()
            has_ingress = self.ingress_container() is not None
        except Exception as error:
            _LOG.warning('蓝绿拓扑探测异常，安全中止保持在线 error_type=%s', type(error).__name__)
            return {
                'decision': 'abort',
                'source_slot': None,
                'reason': f'蓝绿拓扑探测异常（{type(error).__name__}），已安全中止并保持原服务在线',
            }
        if source_slot not in ('blue', 'green'):
            if not has_ingress:
                return {'decision': 'offline', 'source_slot': None, 'reason': '当前部署尚未接入蓝绿拓扑，沿用离线切换路径'}
            _LOG.warning('检测到 v3-ingress 在线但缺少有效活跃槽位，安全中止保持在线')
            return {'decision': 'abort', 'source_slot': None, 'reason': '蓝绿入口在线但活跃槽位归属缺失，已安全中止并保持原服务在线'}
        try:
            images = self.verify_images(selected['selection'])
            before_image = self._image_inspect(operation['original']['selection']['control']['reference'])
        except Exception as error:
            _LOG.warning('蓝绿镜像元数据校验异常，安全中止保持在线 slot=%s error_type=%s', source_slot, type(error).__name__)
            return {
                'decision': 'abort',
                'source_slot': source_slot,
                'reason': f'控制镜像能力校验异常（{type(error).__name__}），已安全中止并保持原槽在线',
            }
        if not before_image:
            _LOG.warning('当前运行控制镜像元数据缺失，安全中止保持在线 slot=%s', source_slot)
            return {'decision': 'abort', 'source_slot': source_slot, 'reason': '当前运行控制镜像元数据不可读，已安全中止并保持原槽在线'}
        before_labels = (before_image.get('Config') or {}).get('Labels') or {}
        after_labels = (images['control'].get('Config') or {}).get('Labels') or {}
        if not supports_bluegreen_images(before_labels, after_labels):
            reason = '当前或目标控制镜像未声明蓝绿能力（vibebench.control-bluegreen=1），转入离线切换路径'
            _LOG.info('蓝绿准入转离线 slot=%s reason=%s', source_slot, reason)
            return {'decision': 'offline', 'source_slot': source_slot, 'reason': reason}

        # 已确认为蓝绿双端镜像：优先核对数据库迁移静态合同，只有明确不适合在线的 DDL 才走离线迁移。
        migration_check = inspect_bluegreen_migrations(
            self.data,
            operation,
            selected,
            plan,
            online_ddl_supported=supports_online_ddl_image(after_labels),
        )
        if migration_check['mode'] == 'abort':
            _LOG.warning('蓝绿准入因台账探针异常安全中止 slot=%s reason=%s', source_slot, migration_check['reason'])
            return {'decision': 'abort', 'source_slot': source_slot, 'reason': migration_check['reason']}
        if migration_check['mode'] == 'offline':
            _LOG.info('蓝绿准入因数据库迁移转离线 slot=%s reason=%s', source_slot, migration_check['reason'])
            return {'decision': 'offline', 'source_slot': source_slot, 'reason': migration_check['reason']}

        # 以下均为蓝绿运行态与探针校验：任何失败一律 abort 保持原槽 100% 在线，绝不静默降级停服。
        try:
            upstream = read_ingress_upstream(self.gate)
            if isinstance(upstream, dict) and upstream.get('draining_slot'):
                reason = f"上一轮蓝绿切流旧槽（{upstream['draining_slot']}）仍在排空，原槽保持在线，请稍后重试"
                _LOG.warning('蓝绿准入安全中止 slot=%s reason=%s', source_slot, reason)
                return {'decision': 'abort', 'source_slot': source_slot, 'reason': reason}
            if not has_ingress:
                reason = '内置 v3-ingress 容器未运行，蓝绿切流已安全中止，原槽保持在线'
                _LOG.warning('蓝绿准入安全中止 slot=%s reason=%s', source_slot, reason)
                return {'decision': 'abort', 'source_slot': source_slot, 'reason': reason}
            status = self.ingress_request('/_ingress/status', timeout=5.0)
            if not isinstance(status, dict) or not status.get('active_upstream'):
                reason = 'v3-ingress 状态缺少活跃上游，蓝绿切流已安全中止，原槽保持在线'
                _LOG.warning('蓝绿准入安全中止 slot=%s reason=%s', source_slot, reason)
                return {'decision': 'abort', 'source_slot': source_slot, 'reason': reason}
            # 若首次 capture 经有界重读后仍留下环境阻断（roles/origin 缺项），安全中止保持在线，避免误判 needs_check。
            env_blockers = [
                f"{env.get('name') or env.get('environment_id') or 'unknown'}: {'；'.join(str(b) for b in env['blockers'])}"
                for env in (operation.get('before') or {}).get('environments') or ()
                if isinstance(env, dict) and env.get('blockers')
            ]
            if env_blockers:
                reason = f"本机账号环境存在阻断（{'；'.join(env_blockers[:3])}），蓝绿切流已安全中止，原槽保持在线"
                _LOG.warning('蓝绿准入安全中止 slot=%s reason=%s', source_slot, reason)
                return {'decision': 'abort', 'source_slot': source_slot, 'reason': reason}
            # 蓝组编排不得有活跃长任务或写管理请求；5 类自动短周期后台活动允许进入蓝绿并由 Step 2.5 slot-drain 实证等零。
            # 若仅命中瞬时环境锁竞争，执行 1.5s 有界短重读复判，避免瞬时锁误中止。
            snapshot = self._runtime_snapshot(central_only=True, timeout=5.0, control_only=True)
            retry_deadline = time.monotonic() + 1.5
            while has_only_transient_env_lock_blockers(snapshot) and time.monotonic() < retry_deadline:
                time.sleep(0.15)
                snapshot = self._runtime_snapshot(central_only=True, timeout=5.0, control_only=True)
            blockers = describe_orchestrator_blockers(snapshot)
            if blockers:
                reason = f"原槽编排存在活跃任务或阻塞（{'；'.join(blockers[:4])}），蓝绿切流已安全中止，原槽保持在线，请待完成后重试"
                _LOG.warning('蓝绿准入安全中止 slot=%s blockers=%s', source_slot, blockers)
                return {'decision': 'abort', 'source_slot': source_slot, 'reason': reason}
        except Exception as error:
            reason = f'蓝绿切前运行态探针异常（{type(error).__name__}），已安全中止并保持原槽在线，请稍后重试'
            _LOG.warning('蓝绿准入探针异常安全中止 slot=%s error_type=%s', source_slot, type(error).__name__)
            return {'decision': 'abort', 'source_slot': source_slot, 'reason': reason}
        _LOG.info('蓝绿准入通过 slot=%s migration_mode=%s', source_slot, migration_check['mode'])
        return {
            'decision': 'bluegreen',
            'source_slot': source_slot,
            'reason': migration_check['reason'],
            'migration_mode': migration_check['mode'],
            'pending_migrations': migration_check['pending'],
        }

    def online_backup_databases(self, operation: dict) -> dict:
        """在蓝组全程在线状态下执行非冻结双库 WAL 热备并写入独立 `online-backup` 目录。

        :param operation: 持久更新操作。
        :return: 在线热备清单。
        """
        return _online_backup_databases(self, operation)

    def inspect_online_migrations(
        self,
        operation: dict,
        selected: dict,
        plan: dict | None,
        *,
        database_dir: Path | None = None,
    ) -> dict:
        """复核当前实时库或在线热备目录与迁移计划，返回 `zero` / `online_candidate` / `offline` 判定。

        :param operation: 持久更新操作。
        :param selected: 目标选择记录。
        :param plan: 迁移计划。
        :param database_dir: 可选在线热备目录。
        :return: 迁移判定字典（含 `mode`、`reason`、`pending`）。
        """
        after_labels = (self.verify_images(selected['selection'])['control'].get('Config') or {}).get('Labels') or {}
        return inspect_bluegreen_migrations(
            self.data,
            operation,
            selected,
            plan,
            database_dir=database_dir,
            online_ddl_supported=supports_online_ddl_image(after_labels),
        )

    def zero_ddl_migrations_ok(self, operation: dict, selected: dict, plan: dict | None, *, database_dir: Path | None = None) -> bool:
        """复核当前实时库或在线热备目录与迁移计划是否零待执行迁移步骤。

        :param operation: 持久更新操作。
        :param selected: 目标选择记录。
        :param plan: 迁移计划。
        :param database_dir: 可选在线热备目录。
        :return: 零待执行步骤时为 True。
        """
        return zero_ddl_migrations_required(self.data, operation, selected, plan, database_dir=database_dir)

    def refresh_bluegreen_environments(self, operation: dict) -> list[dict]:
        """在 Step 2.5 原编排实证静止后重读新鲜本机环境快照，避免切前自动活动改变账号状态导致滚动漏登。

        :param operation: 当前蓝绿更新操作记录。
        :return: 经校验无阻断的新鲜环境快照列表。
        """
        evidence = self._runtime_snapshot(central_only=True, timeout=5.0, control_only=True)
        retry_deadline = time.monotonic() + 1.5
        while has_only_transient_env_lock_blockers(evidence) and time.monotonic() < retry_deadline:
            time.sleep(0.15)
            evidence = self._runtime_snapshot(central_only=True, timeout=5.0, control_only=True)
        if evidence.get('agy_update_blockers'):
            raise ValueError('。'.join(evidence['agy_update_blockers']))
        env_blockers = [
            f"{env.get('name') or env.get('environment_id') or 'unknown'}: {'；'.join(str(b) for b in env['blockers'])}"
            for env in evidence.get('environments') or ()
            if isinstance(env, dict) and env.get('blockers')
        ]
        if env_blockers:
            raise ValueError(f"切前静止后核验环境存在阻断（{'；'.join(env_blockers[:3])}），原槽保持在线")
        return evidence['environments']

    def cleanup_online_migration_artifacts(self, operation: dict, *, include_backup: bool = False) -> None:
        """按先确认容器收口、再清理预演目录的严格顺序回收在线 DDL 产物；容器收口失败直接抛错阻止静默放行。

        :param operation: 当前更新操作记录。
        :param include_backup: 为 True 时一并清理本次 `online-backup` 目录（用于降级离线前释放磁盘）。
        :return: None；迁移容器无法确认停止/移除时向上抛错。
        """
        op_dir = self.root / 'operations' / operation['operation_id']
        dryrun_root = op_dir / 'online-migration-dryrun'
        # 严禁吞掉容器清理异常：唯有确认所有迁移容器退出并移除后，方可删除预演目录或释放操作归属。
        self.stop_database_jobs(operation)
        if dryrun_root.exists():
            shutil.rmtree(dryrun_root)
        if include_backup:
            backup_dir = op_dir / 'online-backup'
            if backup_dir.exists():
                shutil.rmtree(backup_dir)

    def offline_snapshot_space_ok(self, operation: dict) -> tuple[bool, str | None]:
        """复用离线双库快照公式预检剩余空间，避免降级离线后先停服砍流才发现空间不足。

        :param operation: 当前更新操作记录。
        :return: `(空间是否足够, 不足或探针异常时的中文原因或 None)`。
        """
        folder = self.root / 'operations' / operation['operation_id'] / 'database-snapshot'
        try:
            check_snapshot_space(self.data, folder)
        except (ValueError, OSError, sqlite3.Error) as error:
            return False, str(error)
        return True, None

    def prepare_standby_slot(self, operation: dict, selected: dict, source_slot: str, target_slot: str) -> str:
        """校验目标镜像兼容性、生成独立 `candidate.env` 并以待机模式拉起候选槽双容器。

        注意：此步骤绝不修改 `self.env`，确保切前任一步失败时蓝组配置零污染。
        :param operation: 持久更新操作。
        :param selected: 目标选择记录。
        :param source_slot: 当前活跃蓝组槽位。
        :param target_slot: 待预热绿组槽位。
        :return: 候选配置文本（仅在提交点才原子写入 `self.env`）。
        """
        image = json.loads(docker('image', 'inspect', selected['selection']['control']['reference']))[0]
        assert_gateway_platform_support(self.data, image['Config'].get('Labels') or {})
        self._require_remote_agy_target_support(selected, image=image)
        verified_envs = operation.get('agy_161_verified_environments')
        if verified_envs is None:
            verified_envs = (operation.get('before') or {}).get('environments')
        self._require_agy_161_target_support(
            selected, inspect_local=True, environments=verified_envs, control_image=image,
        )
        candidate = self._stage_selection(operation, selected, image, freeze=False)
        if read_ingress_upstream(self.gate) is None:
            write_ingress_upstream(
                self.gate,
                active_slot=source_slot,
                draining_slot=None,
                draining_gateway_url=None,
                activation_epoch=1,
            )
        candidate_env = self.root / 'operations' / operation['operation_id'] / 'candidate.env'
        self._compose_with_env(
            candidate_env, '--profile', 'bluegreen', 'up', '-d', '--no-deps',
            f'gateway-{target_slot}', f'orchestrator-{target_slot}',
        )
        return candidate

    def wait_standby_ready(self, slot: str, deadline: float) -> dict:
        """轮询目标候选槽双容器直至进入待机就绪态。

        :param slot: 候选槽位名。
        :param deadline: 单调时钟截止时刻。
        :return: 双端就绪回执。
        """
        return wait_slot_standby_ready(self, slot, deadline)

    def verify_slot_health(self, slot: str, operation: dict, selected: dict, plan: dict | None = None) -> dict:
        """执行独立蓝绿槽位健康验收（校验镜像、只读身份/库结构、迁移台账及 serving 就绪）。

        :param slot: 待验收槽位名。
        :param operation: 持久更新操作。
        :param selected: 目标选择记录。
        :param plan: 已验签迁移计划。
        :return: 双端槽位状态回执。
        """
        return _verify_slot_health(self, slot, operation, selected, plan)

    def destroy_slot(self, slot: str, *, graceful_seconds: int = 15) -> None:
        """优雅停止并移除指定槽位的双控制容器，绝不波及对偶槽与账号容器。

        :param slot: 待销毁槽位名。
        :param graceful_seconds: 发送 SIGTERM 后的优雅等待秒数。
        :return: None。
        """
        controls = self.slot_controls(slot, require_both=False)
        running = [item['Id'] for item in controls.values() if (item.get('State') or {}).get('Running')]
        if running:
            with ThreadPoolExecutor(max_workers=len(running)) as executor:
                futures = [executor.submit(docker, 'stop', '-t', str(int(graceful_seconds)), cid) for cid in running]
                for future in futures:
                    try:
                        future.result()
                    except Exception:
                        pass
        for item in controls.values():
            try:
                docker('rm', '-f', item['Id'])
            except Exception:
                pass

    def remove_containers(self, container_ids: list[str]) -> None:
        """按精确容器 ID 移除已停机的旧控制容器。:param container_ids: 容器 ID 列表。:return: None。"""
        for cid in container_ids:
            try:
                docker('rm', '-f', cid)
            except Exception:
                pass

    def start_containers(self, container_ids: list[str]) -> None:
        """按精确容器 ID 重新拉起原控制容器（用于首次蓝绿接管失败回滚）。:param container_ids: 容器 ID 列表。:return: None。"""
        for cid in container_ids:
            docker('start', cid)

    def commit_bluegreen_env_and_upstream(self, candidate: str, *, source_slot: str, target_slot: str) -> dict:
        """在提交点原子落盘 `self.env` 与 `gate/ingress-upstream.json`（登记 `draining_gateway_url` 防跨网关双发）。

        :param candidate: 已验收的候选 env 文本。
        :param source_slot: 退居排空的原活跃槽。
        :param target_slot: 晋升活跃的新槽。
        :return: 写入后的 `ingress-upstream.json` 对象。
        """
        source_gw = self.slot_controls(source_slot, require_both=False).get('gateway')
        draining_url = (
            f'http://{container_bridge_ip(source_gw, self.policy["deployment"])}:5674'
            if source_gw and (source_gw.get('State') or {}).get('Running')
            else None
        )
        current = read_ingress_upstream(self.gate)
        next_epoch = int((current or {}).get('activation_epoch') or 0) + 1
        atomic_text(self.env, candidate)
        return write_ingress_upstream(
            self.gate,
            active_slot=target_slot,
            draining_slot=source_slot,
            draining_gateway_url=draining_url,
            activation_epoch=next_epoch,
        )

    def _start_controls_for_topology(self) -> None:
        """按当前实际拓扑拉起控制服务：已接管蓝绿时拉起 `ingress` 与对应活跃槽，避免与旧 `gateway` 争抢宿主端口。

        :return: None。
        """
        slot = self.active_slot()
        has_bluegreen = slot in ('blue', 'green') or self.ingress_container() is not None
        if not has_bluegreen:
            self._compose('up', '-d', '--no-deps', 'gateway', 'orchestrator')
            return
        target_slot = slot if slot in ('blue', 'green') else 'blue'
        current = read_ingress_upstream(self.gate) if self.gate.is_dir() else None
        next_epoch = int((current or {}).get('activation_epoch') or 0) + 1
        write_ingress_upstream(
            self.gate,
            active_slot=target_slot,
            draining_slot=None,
            draining_gateway_url=None,
            activation_epoch=next_epoch,
        )
        self._compose(
            '--profile', 'bluegreen', 'up', '-d', '--no-deps',
            'ingress', f'gateway-{target_slot}', f'orchestrator-{target_slot}',
        )

    def wait_source_orchestrator_quiesced(self, source_slot: str, *, timeout: float = 5.0) -> None:
        """实证等待原槽位编排新调度完全静止。:param source_slot: 原槽位名。:param timeout: 最长等待秒数。"""
        _wait_source_orchestrator_quiesced(self, source_slot, timeout=timeout)

    def reconcile_bluegreen_commit(self, operation: dict, selected: dict) -> tuple[str, str]:
        """对跨过提交边界中断的蓝绿升级执行幂等前向恢复。

        :param operation: 持久蓝绿操作记录。
        :param selected: 目标选择记录。
        :return: `(source_slot, target_slot)`。
        """
        return _reconcile_bluegreen_commit(self, operation, selected)

    def drain_retired_slot(
        self,
        source_slot: str,
        target_slot: str,
        *,
        grace_seconds: float = BLUE_DRAIN_GRACE_SECONDS,
        poll_interval: float = 1.0,
        on_active_accounts=None,
        stop_event=None,
    ) -> dict:
        """后台观测排空中的旧槽位并在连接归零或超时后优雅退场。

        :param source_slot: 旧槽位名。
        :param target_slot: 新活跃槽位名。
        :param grace_seconds: 宽限上限秒数。
        :param poll_interval: 轮询间隔秒数。
        :param on_active_accounts: 活跃账号集合更新回调。
        :param stop_event: 可选停止事件。
        :return: 排空收敛摘要。
        """
        return _drain_retired_slot(
            self,
            source_slot,
            target_slot,
            grace_seconds=grace_seconds,
            poll_interval=poll_interval,
            on_active_accounts=on_active_accounts,
            stop_event=stop_event,
        )

    def _settled(self, operation: dict) -> dict:
        """有界等待切换后的完整排空证明，兼容历史更新页的短暂只读占锁。

        :param operation: 仍持有维护门禁的冻结操作。
        :return: 新鲜排空证明；期限内仍有阻塞时保留最终阻塞事实。
        """
        deadline = time.monotonic() + 5
        while True:
            evidence = self.drained(operation)
            if evidence['ready'] or time.monotonic() >= deadline:
                return evidence
            time.sleep(0.1)

    def _environment_request(self, body: dict, central_only: bool = False) -> dict:
        """仅重试服务明确在副作用前拒绝的排空冲突，沿用原身份和代次。

        :param body: 原操作、环境、代次和动作的冻结请求。
        :return: 实际维护回执；其它错误直接保留原失败路径。
        """
        deadline = time.monotonic() + 5
        if central_only:
            body = {**body, 'central_only': True}
        while True:
            try:
                return self.request('orchestrator', '/internal/v3/system-updates/environment', body, timeout=HOST_ENVIRONMENT_TIMEOUT_SECONDS)
            except HTTPError as error:
                if error.code != 409:
                    raise
                try:
                    reply = strict_json(error.read(4096), 4096)
                except (ValueError, UnicodeError):
                    raise error
                if (not isinstance(reply, dict) or reply.get('detail') not in (
                        '平台在途工作尚未排空', '其他环境仍有在途工作或未知证据')
                        or time.monotonic() >= deadline):
                    raise
                error.close()
                time.sleep(0.1)

    def _stop_controls(self) -> None:
        """按已核对的实际 ID 并行停止控制角色，兼容 Compose 项目改名。@return None。"""
        controls = self.controls(require_both=False)
        running = [controls[role]['Id'] for role in ('orchestrator', 'gateway')
            if controls.get(role) and controls[role]['State']['Running']]
        if not running:
            return
        if len(running) == 1:
            docker('stop', '-t', '30', running[0])
            return
        # 双控制容器均在排空后独立停机，并行执行可缩短 1~2s 停服时间，等两路均收口再统一校验/抛错。
        with ThreadPoolExecutor(max_workers=len(running)) as executor:
            futures = [executor.submit(docker, 'stop', '-t', '30', identifier) for identifier in running]
            errors = []
            for future in futures:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
            if errors:
                raise errors[0]

    def _retire_legacy_controls(self, operation: dict) -> None:
        """收口原项目的精确控制角色，避免新项目与原端口并存。

        :param operation: 含维护代次与原控制 ID 的持久操作。
        :return: None；归属或生命周期变化时拒绝删除。
        """
        gate = read_gate(self.gate, self.policy['deployment'])
        if gate['phase'] != 'blocked' or gate['epoch'] != operation['epoch'] or gate['operation_id'] != operation['operation_id']:
            raise ValueError('控制角色改名的维护归属失效')
        current, legacy = deployment_network_names(self.policy['deployment'])
        for role, item in self.controls(require_both=False).items():
            project = item['Config']['Labels'].get('com.docker.compose.project')
            if project == current:
                continue
            before = operation['before']['controls'].get(role, {})
            if (project != legacy or item['Id'] != before.get('id') or item['Image'] != before.get('image_id')
                    or item['State']['Running']):
                raise ValueError('原项目控制角色的归属或停止状态不符')
            docker('rm', item['Id'])

    def _connect_legacy_environments(self, operation: dict) -> None:
        """让新控制网络临时访问已登记的原账号，逐项重建沿原 owner 执行。

        :param operation: 原环境快照及候选来源已冻结的维护操作。
        :return: None；未知角色或来源不参与网络连接。
        """
        target, legacy = deployment_network_names(self.policy['deployment'])
        network = json.loads(docker('network', 'inspect', target))[0]
        labels = network.get('Labels') or {}
        if labels.get('vibebench.product') != 'v3' or labels.get('vibebench.deployment') != self.policy['deployment']:
            raise ValueError('目标网络归属无效')
        managers = {str(ipaddress.IPv4Address(item['Gateway'])) for item in network.get('IPAM', {}).get('Config') or []
            if item.get('Gateway')}
        control_addresses = set()
        for control in self.controls().values():
            address = control['NetworkSettings']['Networks'].get(target, {}).get('IPAddress')
            if not control['State']['Running'] or not address:
                raise ValueError('新控制角色的管理地址尚未就绪')
            control_addresses.add(str(ipaddress.IPv4Address(address)))
        managers.update(control_addresses)
        rolling = operation.get('rolling_accounts') is True
        if rolling and control_addresses == {item.get('management_address') for item in operation['before']['controls'].values()}:
            # 同一网络及管理 IP 集合保留原防火墙授权，无需逐账号进入网络容器。
            return
        if not managers:
            raise ValueError('新网络管理地址缺失')
        frozen = {item['environment_id']: item for item in operation['before']['environments']}
        with closing(sqlite3.connect((self.data / 'bench/db.sqlite').as_uri() + '?mode=ro', uri=True)) as connection:
            rows = connection.execute('SELECT environment_id,network_container_id FROM account_environments').fetchall()
        candidate = self.verify_images(operation['selected']['selection'])['account']['Id']
        for environment_id, identifier in rows:
            if environment_id not in frozen or not identifier or frozen[environment_id].get('node_kind') == 'ssh':
                continue
            # 部分角色重建可能已移除原网络，恢复路径继续由既有环境意图核对其余角色。
            present = docker('ps', '-aq', '--filter', 'id=' + identifier).split()
            if not present:
                if rolling or environment_id in operation.get('environment_intents', {}):
                    continue
                raise ValueError('原账号网络角色缺失')
            item = json.loads(docker('inspect', identifier))[0]
            labels = item['Config'].get('Labels') or {}
            original = frozen[environment_id].get('roles', {}).get('network', {})
            expected = {'vibebench.product': 'v3', 'vibebench.deployment': self.policy['deployment'],
                'vibebench.environment': environment_id, 'vibebench.role': 'account-network'}
            names = {account_container_prefix(self.policy['deployment'], legacy=old) + environment_id for old in (False, True)}
            if (item['Id'] != identifier or item['Image'] not in (original.get('image_id'), candidate)
                    or any(labels.get(key) != value for key, value in expected.items())
                    or item['Name'].lstrip('/') not in names):
                if rolling:
                    continue
                raise ValueError('账号网络角色的来源或名称不符')
            if not item['State']['Running']:
                # 原停止环境保持停止，后续由原生命周期按候选配置唤醒。
                continue
            attached = item['NetworkSettings']['Networks']
            if target not in attached:
                if legacy not in attached:
                    raise ValueError('原账号网络挂载不符')
                # 次级网络不能接管默认网关；账号出口继续由原 tun0 与代理链持有。
                docker('network', 'connect', '--gw-priority=-1', '--alias', item['Name'].lstrip('/'), target, identifier)
            # 新网段的控制 IP 必须经原默认拒绝入口授权，单纯接网不能穿过旧管理白名单。
            try:
                docker('exec', '--env', 'V3_MANAGEMENT_ADDRESSES=' + json.dumps(sorted(managers)), identifier,
                    'python3', '/usr/local/bin/v3-network-guard', timeout=5 if rolling else 120)
            except (RuntimeError, TimeoutError):
                if not rolling:
                    raise

    def _remote_agy_accounts(self) -> list[int]:
        """只读核对仍归属远程 SSH 节点的活跃 AGY 网关账号，供旧版回退门禁使用。@return 最多三个账号 ID。"""
        database = self.data / 'bench/db.sqlite'
        if not database.is_file():
            return []
        with closing(sqlite3.connect('file:' + quote(str(database), safe='/') + '?mode=ro', uri=True)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agy_node_assignments'").fetchone() is None:
                return []
            return [int(row[0]) for row in connection.execute(
                'SELECT b.account_id FROM agy_node_assignments b JOIN cluster_nodes n ON n.id=b.node_id '
                "WHERE n.kind='ssh' AND b.phase<>'retired' ORDER BY b.account_id LIMIT 3")]

    def _require_remote_agy_target_support(self, selected: dict, image: dict | None = None) -> None:
        """回退或切换到不支持远程 AGY 原地同步的旧版控制镜像前，拦截仍留在 SSH 节点的活跃 AGY 账号。

        :param selected: 目标安装组合。
        :param image: 已核验的控制镜像对象，省略时按选择读取。
        :return: None。
        """
        remote_agy = self._remote_agy_accounts()
        if not remote_agy:
            return
        control_image = image if image is not None else self.verify_images(selected['selection'])['control']
        if (control_image['Config'].get('Labels') or {}).get(AGY_NODE_SYNC_LABEL) != '1':
            raise ValueError('。'.join(
                f'AGY 账号 #{account_id} 仍归属远程节点，目标版本不支持远程节点 AGY 原地同步，请迁回本机后再回退平台'
                for account_id in remote_agy))

    def _remote_agy_account_ids(self) -> set[int]:
        """只读读取当前全部归属远程 SSH 节点的活跃 AGY 网关账号 ID 集合。@return 远程 AGY 账号 ID 集合。"""
        database = self.data / 'bench/db.sqlite'
        if not database.is_file() or database.is_symlink():
            return set()
        try:
            with closing(sqlite3.connect('file:' + quote(str(database), safe='/') + '?mode=ro', uri=True)) as connection:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agy_node_assignments'").fetchone() is None:
                    return set()
                return {int(row[0]) for row in connection.execute(
                    'SELECT b.account_id FROM agy_node_assignments b JOIN cluster_nodes n ON n.id=b.node_id '
                    "WHERE n.kind='ssh' AND b.phase<>'retired'")}
        except sqlite3.Error:
            return set()

    def _agy_gateway_usage_flags(self) -> tuple[set[int], set[int], set[int]]:
        """只读读取网关库中持有 Unified OAuth 凭据、声明 1.6.1-v2 初始预设或存在未收口凭据操作的 AGY 账号集合。
        @return (oauth_unified 账号 ID 集合, initial_kernel_preset='1.6.1-v2' 账号 ID 集合, 未收口凭据操作账号 ID 集合)。
        """
        database = self.data / 'gateway/gateway.sqlite'
        if not database.exists() and not database.is_symlink():
            return set(), set(), set()
        if database.is_symlink() or not database.is_file():
            raise ValueError('网关 AGY 账号凭据状态读取失败，无法确认回滚兼容性')
        unified_ids: set[int] = set()
        initial_161_ids: set[int] = set()
        pending_cred_ids: set[int] = set()
        try:
            with closing(sqlite3.connect('file:' + quote(str(database), safe='/') + '?mode=ro', uri=True)) as connection:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone() is None:
                    return set(), set(), set()
                # 历史 v1-v4 网关库尚未经第 5 步迁移追加 platform 列，不会存在 AGY 账号，须放行迁移前升级检查。
                columns = {row[1] for row in connection.execute('PRAGMA table_info(accounts)')}
                if 'platform' not in columns or 'usage_data' not in columns:
                    return set(), set(), set()
                for account_id, raw_usage in connection.execute(
                        "SELECT id, usage_data FROM accounts WHERE platform='antigravity'"):
                    if not isinstance(account_id, int):
                        raise ValueError('网关 AGY 账号凭据状态读取失败，无法确认回滚兼容性')
                    if raw_usage is None or (isinstance(raw_usage, str) and not raw_usage.strip()):
                        continue
                    if not isinstance(raw_usage, str):
                        raise ValueError('网关 AGY 账号凭据状态读取失败，无法确认回滚兼容性')
                    try:
                        usage = json.loads(raw_usage)
                    except ValueError:
                        raise ValueError('网关 AGY 账号凭据状态读取失败，无法确认回滚兼容性') from None
                    if not isinstance(usage, dict):
                        raise ValueError('网关 AGY 账号凭据状态读取失败，无法确认回滚兼容性')
                    if usage.get('oauth_unified') is True:
                        unified_ids.add(account_id)
                    if usage.get('initial_kernel_preset') == '1.6.1-v2':
                        initial_161_ids.add(account_id)
                if connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_credential_states'").fetchone():
                    for (account_id,) in connection.execute(
                            "SELECT s.account_id FROM account_credential_states s "
                            "JOIN accounts a ON a.id=s.account_id "
                            "WHERE a.platform='antigravity' AND s.phase IN ('reauth','reconcile','refresh_pending')"):
                        if isinstance(account_id, int):
                            pending_cred_ids.add(account_id)
        except sqlite3.Error:
            raise ValueError('网关 AGY 账号凭据状态读取失败，无法确认回滚兼容性') from None
        return unified_ids, initial_161_ids, pending_cred_ids

    def _agy_161_blocked_accounts(self, environments: list[dict] | None = None, *,
                                  initial_161_ids: set[int] | None = None) -> list[str]:
        """只读扫描所有本地与远程 AGY 环境（含运行中、已停机、首启配置、待切/错误记录及未落盘的 1.6.1 初始预设）中仍指向 1.6.1 的账号。
        @param environments 排空或采集快照中的环境列表（含远程 SSH 节点的 agy_effective_kernel）。
        @param initial_161_ids 可选预读的网关 initial_kernel_preset='1.6.1-v2' 账号 ID 集合，避免重复打开网关库。
        @return 命中账号或环境描述列表（已去重排序）。
        """
        bench = self.data / 'bench'
        kernel_161 = PRESET_KERNELS['1.6.1-v2']
        blocked: set[str] = set()
        observed_kernel_accounts: set[int] = set()
        remote_agy_ids = self._remote_agy_account_ids()

        def is_161_kernel_id(env_dir: Path, module_root: object) -> bool:
            if not isinstance(module_root, str) or not module_root.startswith('/run/v3/agy-kernels/'):
                return False
            identifier = module_root[len('/run/v3/agy-kernels/'):]
            if identifier == kernel_161:
                return True
            receipt = env_dir / 'runtime/sender/agy-kernels' / identifier / 'kernel.json'
            if receipt.is_file() and not receipt.is_symlink():
                try:
                    meta = json.loads(receipt.read_bytes())
                    return meta.get('source_version') == CANDIDATE_161_VERSION or meta.get('source_sha256') == CANDIDATE_161_SHA256
                except (OSError, ValueError):
                    return False
            return False

        # 0. 读取本地环境当前代次与归属账号，供跳过已迁往远程节点的本机遗留副本及校验首启代次。
        env_generations: dict[str, int] = {}
        env_accounts: dict[str, int] = {}
        database = bench / 'db.sqlite'
        if database.is_file() and not database.is_symlink():
            try:
                with closing(sqlite3.connect('file:' + quote(str(database), safe='/') + '?mode=ro', uri=True)) as con:
                    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_environments'").fetchone():
                        for env_id, gen in con.execute('SELECT environment_id, generation FROM account_environments'):
                            if isinstance(env_id, str) and isinstance(gen, int):
                                env_generations[env_id] = gen
                    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='platform_api_environments'").fetchone():
                        for env_id, acc_id in con.execute('SELECT environment_id, gateway_account_id FROM platform_api_environments'):
                            if isinstance(env_id, str) and isinstance(acc_id, int):
                                env_accounts[env_id] = acc_id
            except sqlite3.Error:
                pass

        # 1. 扫描持久化内核待切/错误记录：旧编排器不识别 1.6.1-v2 预设，回滚后会导致管理页拒读锁死。
        selections_dir = bench / 'agy-kernel-selections'
        if selections_dir.is_dir() and not selections_dir.is_symlink():
            for path in sorted(selections_dir.glob('*.json')):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    record = json.loads(path.read_bytes())
                except (OSError, ValueError):
                    continue
                if isinstance(record, dict) and record.get('preset') == '1.6.1-v2':
                    account_id = record.get('account_id')
                    blocked.add(f'#{account_id}' if isinstance(account_id, int) else path.stem)

        # 2. 扫描本地环境目录（严格遵循 agy_kernel.selection 优先级：存在 sender.json 时以其为准，
        #    并按当前节点归属跳过已迁往 SSH 节点的本机历史残留目录）。
        env_root = bench / 'environments'
        if env_root.is_dir() and not env_root.is_symlink():
            for env_dir in sorted(env_root.iterdir()):
                if env_dir.is_symlink() or not env_dir.is_dir():
                    continue
                mapped_account = env_accounts.get(env_dir.name)
                if mapped_account is not None and mapped_account in remote_agy_ids:
                    continue
                sender_cfg = env_dir / 'runtime/sender/sender.json'
                if sender_cfg.is_file() and not sender_cfg.is_symlink():
                    try:
                        cfg = json.loads(sender_cfg.read_bytes())
                    except (OSError, ValueError):
                        cfg = None
                    if isinstance(cfg, dict) and isinstance(cfg.get('agy'), dict):
                        account_id = (cfg.get('binding') or {}).get('account_id')
                        if isinstance(account_id, int) and account_id in remote_agy_ids:
                            continue
                        if isinstance(account_id, int):
                            observed_kernel_accounts.add(account_id)
                        elif isinstance(mapped_account, int):
                            observed_kernel_accounts.add(mapped_account)
                        agy = cfg['agy']
                        if (agy.get('source_sha256') == CANDIDATE_161_SHA256
                                or agy.get('binary_path') == CANDIDATE_161_BINARY
                                or is_161_kernel_id(env_dir, agy.get('module_root'))):
                            blocked.add(f'#{account_id}' if isinstance(account_id, int) else env_dir.name)
                    continue
                startup_cfg = env_dir / 'runtime/agy-kernel-startup.json'
                if startup_cfg.is_file() and not startup_cfg.is_symlink():
                    try:
                        saved = json.loads(startup_cfg.read_bytes())
                    except (OSError, ValueError):
                        saved = None
                    if not isinstance(saved, dict):
                        continue
                    account_id = saved.get('account_id')
                    if isinstance(account_id, int) and account_id in remote_agy_ids:
                        continue
                    current_gen = env_generations.get(env_dir.name)
                    if current_gen is not None and saved.get('generation') != current_gen:
                        continue
                    if isinstance(account_id, int):
                        observed_kernel_accounts.add(account_id)
                    elif isinstance(mapped_account, int):
                        observed_kernel_accounts.add(mapped_account)
                    if is_161_kernel_id(env_dir, saved.get('module_root')):
                        blocked.add(f'#{account_id}' if isinstance(account_id, int) else env_dir.name)

        # 3. 扫描排空/维护快照中的远程 SSH 节点 AGY 环境实际生效内核（防止远端已切 1.6.1 漏检）。
        for item in environments or ():
            if not isinstance(item, dict):
                continue
            effective = item.get('agy_effective_kernel')
            if not isinstance(effective, dict):
                continue
            account_id = item.get('gateway_account_id')
            if isinstance(account_id, int):
                observed_kernel_accounts.add(account_id)
            if (effective.get('source_version') == CANDIDATE_161_VERSION
                    or effective.get('preset') == '1.6.1-v2'
                    or effective.get('kernel') == kernel_161):
                blocked.add(f'#{account_id}' if isinstance(account_id, int) else str(item.get('environment_id') or 'remote'))

        # 4. 尚未写入有效 sender.json / agy-kernel-startup.json 且无远端观测的新建 1.6.1-v2 账号，
        #    在首次唤醒前仍会按 initial_kernel_preset='1.6.1-v2' 启动，须在回滚不含 1.6.1 执行体的镜像前拦截。
        if initial_161_ids is None:
            _, initial_161_ids, _ = self._agy_gateway_usage_flags()
        for account_id in initial_161_ids:
            if account_id not in observed_kernel_accounts:
                blocked.add(f'#{account_id}')
        return sorted(blocked)

    def _require_agy_161_target_support(self, selected: dict, *, inspect_local: bool = False,
                                        environments: list[dict] | None = None,
                                        original: dict | None = None,
                                        control_image: dict | None = None) -> list[dict] | None:
        """回退或切换至旧版账号/控制镜像前，拦截所有仍绑定 1.6.1 内核、持有 Unified OAuth 凭据或存在未收口重授操作的账号。

        :param selected: 目标安装组合。
        :param inspect_local: 切换阶段是否直接读取已拉取的本机镜像。
        :param environments: 可选维护快照环境列表（含远程节点生效内核）。
        :param original: 原版本信息；当快速回滚跳过远程环境且目标不含 1.6.1 时用于补拉全量快照核验远端账号。
        :param control_image: 可选已核验的控制镜像对象，复用避免重复 inspect。
        :return: 若触发了远端全量快照补拉则返回该环境列表供最终切换复用，否则返回 None。
        """
        unified_ids, initial_161_ids, pending_cred_ids = self._agy_gateway_usage_flags()
        blocked = self._agy_161_blocked_accounts(environments=environments, initial_161_ids=initial_161_ids)
        remote_ids = self._remote_agy_account_ids()
        seen_remote = {
            item.get('gateway_account_id') for item in (environments or ())
            if isinstance(item, dict) and item.get('node_kind') == 'ssh'
            and isinstance(item.get('agy_effective_kernel'), dict)
        }
        missing_remote = bool(remote_ids - seen_remote) and original is not None
        if not blocked and not unified_ids and not pending_cred_ids and not missing_remote:
            return None
        need_control = bool(unified_ids or pending_cred_ids)
        if inspect_local:
            selection_map = selected.get('selection') or {}
            account_entry = selection_map.get('account')
            account_target = (json.loads(docker('image', 'inspect', account_entry['reference']))[0]
                              if isinstance(account_entry, dict) and account_entry.get('reference') else None)
            if control_image is not None:
                control_target = control_image
            else:
                control_entry = selection_map.get('control')
                control_target = (json.loads(docker('image', 'inspect', control_entry['reference']))[0]
                                  if need_control and isinstance(control_entry, dict) and control_entry.get('reference') else None)
        else:
            verified = self.verify_images(selected['selection']) or {}
            account_target = verified.get('account')
            control_target = control_image if control_image is not None else verified.get('control')
        account_labels = ((account_target.get('Config') or {}).get('Labels') or {}) if isinstance(account_target, dict) else {}
        control_labels = ((control_target.get('Config') or {}).get('Labels') or {}) if isinstance(control_target, dict) else {}
        account_has_161 = TUI_BACKEND in (account_labels.get(CANDIDATE_161_LABEL) or '').split(',')
        control_has_unified = control_labels.get(AGY_UNIFIED_OAUTH_LABEL) == '1'
        if unified_ids and (not account_has_161 or not control_has_unified):
            listed = '、'.join(f'#{acc_id}' for acc_id in sorted(unified_ids)[:10]) + (
                f' 等 {len(unified_ids)} 个' if len(unified_ids) > 10 else ''
            )
            missing_parts = []
            if not account_has_161:
                missing_parts.append('目标账号镜像不含 AGY 1.6.1 执行体')
            if not control_has_unified:
                missing_parts.append('目标控制镜像不支持 AGY 1.6.1 Unified OAuth 凭据管理')
            raise ValueError(
                f'AGY 账号 {listed} 当前持有 1.6.1 Unified OAuth 凭据，{"且".join(missing_parts)}，'
                '禁止回滚至不含 1.6.1 能力的旧版发行')
        if pending_cred_ids and not control_has_unified:
            listed = '、'.join(f'#{acc_id}' for acc_id in sorted(pending_cred_ids)[:10]) + (
                f' 等 {len(pending_cred_ids)} 个' if len(pending_cred_ids) > 10 else ''
            )
            raise ValueError(
                f'AGY 账号 {listed} 存在未收口的重授或凭据操作，目标控制镜像不支持 AGY 1.6.1 Unified OAuth 对账，'
                '请先完成对账或取消后再执行整批回滚')
        if account_has_161:
            return None
        # 目标镜像不含 1.6.1 且当前快照未覆盖全部远程 AGY 节点（如 fast/central_only 回滚），补拉含远端的完整快照核验。
        verified_envs: list[dict] | None = None
        if missing_remote and original is not None:
            verified_envs = (self.capture(original, False) or {}).get('environments') or []
            blocked = self._agy_161_blocked_accounts(environments=verified_envs, initial_161_ids=initial_161_ids)
        if blocked:
            listed = '、'.join(blocked[:10]) + (f' 等 {len(blocked)} 个' if len(blocked) > 10 else '')
            raise ValueError(
                f'AGY 账号 {listed} 当前已选或存在 1.6.1 V2 切换记录，目标账号镜像不含 AGY 1.6.1 执行体，'
                '禁止回滚至不含 1.6.1 能力的旧版发行')
        return verified_envs

    def prepare_switch(self, operation: dict, selected: dict) -> None:
        """在准备阶段写好候选配置，安装在原版接单时复用。

        :param operation: 已记录当前部署的安装操作。
        :param selected: 已验证的目标组合。
        :return: None。
        """
        if operation.get('action') != 'prepare':
            self._require_remote_agy_target_support(selected)
            verified_envs = self._require_agy_161_target_support(
                selected,
                environments=(operation.get('before') or {}).get('environments'),
                original=operation.get('original'),
            )
            if verified_envs is not None:
                operation['agy_161_verified_environments'] = verified_envs
        self._stage_selection(operation, selected, freeze=False)

    def validate_settled_switch(self, operation: dict, selected: dict) -> None:
        """在门禁排空完成、控制服务停机与数据库快照之前，以最终静止快照复检目标镜像能力，避免停服后再拒回滚。

        :param operation: 已更新排空后 before 快照的维护操作。
        :param selected: 已验证的目标组合。
        :return: None。
        """
        self._require_remote_agy_target_support(selected)
        verified_envs = self._require_agy_161_target_support(
            selected,
            environments=(operation.get('before') or {}).get('environments'),
            original=operation.get('original'),
        )
        if verified_envs is not None:
            operation['agy_161_verified_environments'] = verified_envs

    def _stage_selection(self, operation: dict, selected: dict, image: dict | None = None, *, freeze: bool = True) -> str:
        """生成或复用候选配置，实际开始切换时固化原配置。

        :param operation: 已持久操作。
        :param selected: 目标安装记录。
        :param image: 切换阶段已读取的控制镜像。
        :param freeze: 是否正在冻结当前服务以开始切换。
        :return: 已核验的候选配置。
        """
        folder = self.root / 'operations' / operation['operation_id']
        folder.mkdir(mode=0o700, exist_ok=True)
        original = safe_read(self.env, private=True)
        original_sha256 = hashlib.sha256(original).hexdigest()
        if 'before' in operation and original_sha256 != operation['before']['env_sha256']:
            raise ValueError('维护期间部署配置已经变化')
        if freeze:
            actual = self.controls()
            if any(actual[role]['Id'] != old['id'] or actual[role]['Image'] != old['image_id']
                    for role, old in operation['before']['controls'].items()):
                raise ValueError('维护期间控制容器身份已经变化')
        control = selected['selection']['control']
        if image is not None and not _local_image_matches(
                control['reference'], image, {**control, 'digest': control['config_digest']}):
            raise ValueError('切换前控制镜像身份已变化')
        path = folder / 'candidate.env'
        staged = operation.get('candidate_configuration') or {}
        if staged.get('original_sha256') == original_sha256:
            raw = safe_read(path, private=True)
            if hashlib.sha256(raw).hexdigest() != staged['candidate_sha256']:
                raise ValueError('候选部署配置已变化')
            candidate = raw.decode()
        else:
            candidate = None
            prepared = operation.get('prepared_configuration') or {}
            if prepared.get('original_sha256') == original_sha256:
                prepared_folder = folder.parent / operation['request']['prepared_operation_id']
                try:
                    raw = safe_read(prepared_folder / 'candidate.env', private=True)
                    if hashlib.sha256(raw).hexdigest() == prepared['candidate_sha256']:
                        candidate = raw.decode()
                except (OSError, ValueError):
                    # 准备文件已失效时，从当前配置重建安装自己的候选文件。
                    pass
            if candidate is None:
                candidate = self._candidate_configuration(original, selected, image)
            atomic_text(path, candidate)
            operation['candidate_configuration'] = {'original_sha256': original_sha256,
                'candidate_sha256': hashlib.sha256(candidate.encode()).hexdigest()}
        # 恢复以 before.env 的存在为界，先保存可用于恢复的完整候选配置。
        if freeze and not (folder / 'before.env').exists():
            atomic_text(folder / 'before.env', original.decode())
        return candidate

    def _candidate_configuration(self, original: bytes, selected: dict, image: dict | None) -> str:
        """按已验证镜像和原有配置生成候选部署内容。"""
        control = selected['selection']['control']
        if image is None:
            image = json.loads(docker('image', 'inspect', control['reference']))[0]
            if not _local_image_matches(control['reference'], image, {**control, 'digest': control['config_digest']}):
                raise ValueError('切换前控制镜像身份已变化')
        binding = self._project_library_binding(control, image)
        gateway_dependency = ('service_started' if (image['Config'].get('Labels') or {}).get(
            ORCHESTRATOR_GATEWAY_WAIT_LABEL) == '1' else 'service_healthy')
        updates = {'V3_RELEASE': selected['selection']['control']['release'],
            'V3_CONTROL_IMAGE': selected['selection']['control']['reference'],
            'V3_PREPARED_PROJECT_LIBRARY_IMAGE': binding['image_digest'] if binding else '',
            'V3_ORCHESTRATOR_GATEWAY_DEPENDENCY': gateway_dependency,
            'V3_ACCOUNT_IMAGE': selected['selection']['account']['reference'],
            'V3_ACCOUNT_RELEASE': selected['selection']['account']['release'],
            'V3_SYSTEM_RELEASE': selected['release']['release'], 'V3_UPDATE_ROOT': str(self.root),
            'V3_RELEASE_MANIFEST': str(self.root / 'releases' / selected['release']['release'] / selected['release']['build_manifests']['control']['name'])}
        lines = []
        for line in original.decode().splitlines():
            key = line.partition('=')[0].strip()
            if key in updates:
                lines.append(key + '=' + shlex.quote(updates.pop(key)))
            else:
                lines.append(line)
        lines.extend(key + '=' + shlex.quote(value) for key, value in updates.items())
        return '\n'.join(lines) + '\n'

    def switch(self, operation: dict, selected: dict) -> None:
        """按冻结来源切换两个控制服务。:param operation: 持久操作。:param selected: 目标组合。:return: None。"""
        image = json.loads(docker('image', 'inspect', selected['selection']['control']['reference']))[0]
        assert_gateway_platform_support(self.data, image['Config'].get('Labels') or {})
        self._require_remote_agy_target_support(selected, image=image)
        verified_envs = operation.get('agy_161_verified_environments')
        if verified_envs is None:
            verified_envs = (operation.get('before') or {}).get('environments')
        self._require_agy_161_target_support(
            selected, inspect_local=True, environments=verified_envs, control_image=image)
        candidate = self._stage_selection(operation, selected, image)
        # 原门禁和排空证明仍被持有；通用 stop 会影响账号容器，所以仅指定控制服务。
        self._stop_controls()
        self._retire_legacy_controls(operation)
        atomic_text(self.env, candidate)
        self._start_controls_for_topology()
        self._connect_legacy_environments(operation)

    def wait_controls(self, deadline: float, central_only: bool = False, *, control_only: bool = False) -> dict:
        """等待实际双端服务可读，跳过已就绪角色并缩短初期探测间隔以压缩停服窗口。

        :param deadline: 单调截止。
        :param central_only: 中央快速换版时只探测中央。
        :param control_only: 滚动安装只读取中央控制范围，复用最终验收的口径。
        :return: 两端最后一次探测的受控摘要。
        """
        probes = {role: {'state': 'pending', 'attempts': 0} for role in ('gateway', 'orchestrator')}
        while time.monotonic() < deadline:
            for role, previous in probes.items():
                # 已经探测就绪的一端不重复占用探测往返，加快等另一端冷启动就绪。
                if previous['state'] == 'ready':
                    continue
                started = time.monotonic()
                if started >= deadline:
                    break
                probe = {'state': 'ready', 'attempts': previous['attempts'] + 1}
                def record_status(status):
                    probe['http_status'] = status
                try:
                    timeout = min(5, deadline - started)
                    if role == 'gateway':
                        self.request(role, '/admin/runtime/system-update/status', timeout=timeout, on_status=record_status)
                    else:
                        self._runtime_snapshot(central_only, timeout=timeout, on_status=record_status, control_only=control_only)
                except HTTPError as error:
                    probe.update(state='http_error', http_status=error.code)
                    error.close()
                except (OSError, ValueError, RuntimeError, KeyError, HTTPException, subprocess.TimeoutExpired) as error:
                    cause = error.reason if isinstance(error, URLError) else error
                    if isinstance(cause, (TimeoutError, subprocess.TimeoutExpired)):
                        probe['state'] = 'timeout'
                    elif isinstance(error, OSError):
                        probe['state'] = 'connection_failed'
                    elif isinstance(error, (ValueError, KeyError, HTTPException)):
                        probe['state'] = 'invalid_response'
                    else:
                        probe['state'] = 'request_failed'
                probe['duration_ms'] = int((time.monotonic() - started) * 1000)
                probes[role] = probe
            else:
                if all(probe['state'] == 'ready' for probe in probes.values()):
                    return probes
            # 按探测轮次采用初期 150ms 短间隔、后续 500ms，不增加额外时钟调用。
            interval = 0.15 if max(probe['attempts'] for probe in probes.values()) <= 15 else 0.5
            time.sleep(max(0, min(interval, deadline - time.monotonic())))
        raise ControlHealthTimeout(probes)

    def snapshot_databases(self, operation: dict, selected: dict, save) -> None:
        """停止写入服务后保存同组双库快照。

        :param operation: 持久维护操作。
        :param selected: 已验证目标组合。
        :param save: 原子持久回调。
        :return: None。
        """
        self._stage_selection(operation, selected)
        self._retire_rollback_environments(operation, selected, save)
        self._stop_controls()
        if any(item['State']['Running'] for item in self.controls().values()):
            raise ValueError('数据库快照前控制服务仍在运行')
        gate = read_gate(self.gate, self.policy['deployment'])
        if gate['phase'] != 'blocked' or gate['epoch'] != operation['epoch'] or gate['operation_id'] != operation['operation_id']:
            raise ValueError('数据库快照维护归属失效')
        assert_quiescent(self.data)
        folder = self.root / 'operations' / operation['operation_id'] / 'database-snapshot'
        sources = {}
        snapshot = create_snapshot(self.data, folder, self.policy['deployment'], operation, frozen_sources=sources)
        operation['database_snapshot'] = {'state': 'verified', 'completed_at': snapshot['completed_at'],
            'bytes': sum(item['size'] for item in snapshot['databases'].values())}
        operation['database_frozen_sources'] = sources
        save()

    def _retire_rollback_environments(self, operation: dict, selected: dict, save) -> None:
        """由当前所有者收口新包角色，供历史旧解析器按原来源重建。

        :param operation: 冻结的原环境、维护代次和可恢复意图。
        :param selected: 历史目标组合。
        :param save: 副作用前后的持久回调。
        :return: None；在途或归属不符时沿原恢复路径收口。
        """
        before, target = operation['original']['selection']['account'], selected['selection']['account']
        if (before['reference'] != image_reference('account', before['release'], namespace='ghcr.io/silentflower')
                or target['reference'] != image_reference('account', target['release'], namespace='ghcr.io/silentflower', legacy=True)):
            return
        for original in operation['before']['environments']:
            if original.get('node_kind') == 'ssh':
                continue
            identifier = original['environment_id']
            if identifier in operation.get('environment_retired', {}):
                continue
            evidence = self._settled(operation)
            if not evidence['ready']:
                raise ValueError('历史回退收口前仍有在途活动')
            current = next(item for item in evidence['environments'] if item['environment_id'] == identifier)
            if current['generation'] != original['generation'] or current.get('roles') != original.get('roles'):
                raise ValueError('历史回退前环境身份已变化')
            if current.get('roles'):
                frozen = self.environment_cpu(current)
                if all(value >= 10_000_000 for value in frozen.values()):
                    operation.setdefault('environment_cpu_before', {})[identifier] = frozen
                elif (self.data / 'bench/environments' / identifier / 'runtime/cpu-resources.json').exists():
                    raise ValueError('历史回退前的CPU策略需要对账')
            operation.setdefault('environment_intents', {})[identifier] = {
                'generation': current['generation'], 'allowed_image_ids': list({
                    *[item['image_id'] for item in original['roles'].values()],
                    self.verify_images(selected['selection'])['account']['Id']})}
            save()
            result = self._environment_request({'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                    'environment_id': identifier, 'generation': current['generation'], 'action': 'retire',
                    'allowed_image_ids': operation['environment_intents'][identifier]['allowed_image_ids']})
            operation.setdefault('environment_retired', {})[identifier] = result
            save()

    def _matches_completed_migrations(self, operation: dict, plan: dict) -> bool:
        """核对同一签名计划与本次已验证快照中的迁移证据。"""
        if operation.get('action') != 'install' or (operation.get('database_snapshot') or {}).get('state') != 'verified':
            return False
        original = operation['original']
        previous_release, candidate_release = original['release'], operation['selected']['release']
        previous_plan = previous_release.get('migrations', {}).get('plan')
        candidate_plan = candidate_release['migrations']['plan']
        if previous_plan != candidate_plan:
            return False
        contracts = {name: entry['contract'] for name, entry in plan['databases'].items()}
        # 回退允许列表会随签名目录轮换。当前库合同与计划一致即可核对本次快照。
        if any(release['data_compatibility'][name]['contract'] != contract
                for release in (previous_release, candidate_release) for name, contract in contracts.items()):
            return False
        verified = original.get('data_versions') or {}
        schemas = verified.get('database_schema') or {}
        if set(schemas) != set(contracts) or verified.get('data_contracts') != contracts:
            return False
        folder = self.root / 'operations' / operation['operation_id'] / 'database-snapshot'
        # 计划相同仍需核对实际库。快照已完成完整性校验，这里只读结构与完整台账。
        for name, entry in plan['databases'].items():
            expected = [(step['id'], step['version'], step['checksum']) for step in entry['steps']]
            try:
                path = folder / (name + '.sqlite')
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as connection:
                    rows = connection.execute('SELECT migration_id,version,checksum FROM system_schema_migrations ORDER BY version').fetchall()
                    if rows != expected or _database_schema_sha256(connection) != schemas[name]:
                        return False
            except sqlite3.Error:
                return False
        return True

    def _require_migration_gate(self, operation: dict) -> None:
        """确认本次迁移或证据复用仍持有原维护代次。"""
        gate = read_gate(self.gate, self.policy['deployment'])
        if gate['phase'] != 'blocked' or gate['epoch'] != operation['epoch'] or gate['operation_id'] != operation['operation_id']:
            raise ValueError('数据库迁移维护归属失效')

    def _run_database_migration_container(
        self,
        operation: dict,
        image: str,
        name: str,
        entry: dict,
        mount_dir: Path,
        save,
        *,
        online: bool = False,
        dryrun: bool = False,
        timeout: int = 300,
    ) -> dict:
        """在最小权限离线隔离容器内执行单库迁移并核验 JSON 回执。

        :param operation: 持久更新操作。
        :param image: 已验签候选控制镜像 ID。
        :param name: 数据库名（`bench` 或 `gateway`）。
        :param entry: 迁移计划中该库的目标定义。
        :param mount_dir: 挂载至容器 `/data` 的宿主目录（真库或本操作私有预演目录）。
        :param save: 操作持久回调。
        :param online: 是否附加 `--online` 蓝绿在线模式标志。
        :param dryrun: 是否为 `online-backup` 临时副本预演。
        :param timeout: 单库迁移超时秒数。
        :return: 经完整步骤链核验后的回执 JSON。
        """
        if name == 'bench':
            command = ['python3', '-m', 'database_migrations', 'apply']
            environment = []
        else:
            command = ['/app/claude-code-gateway', 'database-migrations', 'apply']
            environment = ['--env', 'DATABASE_DRIVER=sqlite', '--env', 'DATABASE_DSN=/data/gateway.sqlite']
        prefix = 'bench-database-dryrun-' if dryrun else 'bench-database-'
        container_name = prefix + operation['operation_id'] + '-' + name
        if not dryrun:
            operation.setdefault('database_containers', {})[name] = container_name
            save()
        extra_args = ['--online'] if online else []
        identifier = docker(
            'create', '--name', container_name, '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--tmpfs', '/tmp:rw,noexec,nosuid,size=64m',
            '--security-opt', 'no-new-privileges', '--pids-limit', '64', '--memory', '512m',
            '--label', 'vibebench.product=v3', '--label', 'vibebench.deployment=' + self.policy['deployment'],
            '--label', 'vibebench.role=database-migration', '--label', 'vibebench.operation=' + operation['operation_id'],
            '--mount', f'type=bind,source={mount_dir},target=/data',
            '--entrypoint', command[0], *environment, image, *command[1:],
            '--operation-id', operation['operation_id'], '--target-version', str(entry['version']), *extra_args,
        ).strip()
        try:
            try:
                output = docker('start', '--attach', identifier, timeout=timeout)
            except subprocess.TimeoutExpired as error:
                raise TimeoutError(f'{name} 数据库迁移执行超时（>{timeout}s）') from error
            except RuntimeError as error:
                raise ValueError(f'{name} 数据库迁移进程执行失败') from error
            actual = json.loads(docker('inspect', identifier))[0]
            if actual['State']['Running'] or actual['State']['ExitCode'] != 0:
                raise ValueError(f'{name} 数据库迁移进程退出异常')
        finally:
            try:
                self.stop_database_jobs(operation)
            except Exception as cleanup_error:
                raise MigrationCleanupError(
                    f'{name} 数据库迁移容器未能确认收口（{type(cleanup_error).__name__}），保留操作归属待对账'
                ) from cleanup_error
        result = strict_json(output.encode())
        if (result.get('database') != name or type(result.get('current_version')) is not int or result['current_version'] < entry['version']
                or result.get('target_version') != entry['version']
                or [(step.get('id'), step.get('checksum'), step.get('state')) for step in result.get('steps', [])]
                != [(step['id'], step['checksum'], 'completed') for step in entry['steps']]):
            raise ValueError('数据库迁移实际回执与目标不符')
        if online and (type(result.get('ddl_duration_ms')) is not int or result['ddl_duration_ms'] < 0):
            raise ValueError(f'{name} 在线迁移回执缺少有效写锁耗时（ddl_duration_ms）')
        return result

    def execute_online_migrations(
        self,
        operation: dict,
        selected: dict,
        plan: dict,
        pending: dict[str, list[dict]],
        save,
    ) -> dict:
        """基于 `online-backup` 临时副本预演（耗时与只增校验）智能判定并在蓝绿路径中执行在线轻量 DDL。

        - 预演检出重型耗时（`ddl_duration_ms > 1500ms`）、超时、非只增结构变更或预演空间不足时，
          抛出 `FallbackToOfflinePath` 交由外层清理热备并无损转入离线迁移路径；
        - 预演中迁移脚本自身在有效副本上报数据/结构错误时，直接抛 `ValueError` 安全中止并保持在线；
        - 仅在全部待迁移库预演通过后才对真库执行 `--online` 增量迁移；真库执行失败由 SQLite 单步事务回滚，
          绝不降级离线也绝不覆写真库。
        :param operation: 持久更新操作。
        :param selected: 目标选择记录。
        :param plan: 已验签的迁移计划。
        :param pending: 各库待执行步骤字典。
        :param save: 操作持久回调。
        :return: 各库预演与真库在线迁移摘要。
        """
        targets = [name for name in ('bench', 'gateway') if pending.get(name)]
        if not targets:
            return {}
        image = self.verify_images(selected['selection'])['control']['Id']
        op_dir = self.root / 'operations' / operation['operation_id']
        backup_dir = op_dir / 'online-backup'
        dryrun_root = op_dir / 'online-migration-dryrun'
        total_bytes = 0
        for name in targets:
            src = backup_dir / (name + '.sqlite')
            if not src.is_file():
                raise FallbackToOfflinePath(f'在线热备文件 {name}.sqlite 缺失，转入离线迁移路径')
            total_bytes += src.stat().st_size
        required_dryrun = int(total_bytes * 1.2) + 64 * 1024 ** 2
        if shutil.disk_usage(op_dir).free < required_dryrun:
            raise FallbackToOfflinePath('在线 DDL 预演所需临时磁盘空间不足，尝试转入离线迁移路径')

        summary: dict[str, dict] = {}
        # 1. 副本预演阶段（零触碰线上真库）：先确认容器收口再删除临时预演目录。
        if dryrun_root.exists():
            self.cleanup_online_migration_artifacts(operation, include_backup=False)
        dryrun_root.mkdir(mode=0o700, exist_ok=True)
        try:
            for name in targets:
                entry = plan['databases'][name]
                src = backup_dir / (name + '.sqlite')
                target_dir = dryrun_root / name
                target_dir.mkdir(mode=0o700, exist_ok=True)
                filename = 'db.sqlite' if name == 'bench' else 'gateway.sqlite'
                dst = target_dir / filename
                shutil.copy2(src, dst)
                os.chmod(dst, 0o600)
                before_snap = read_sqlite_schema_snapshot(dst)
                try:
                    result = self._run_database_migration_container(
                        operation, image, name, entry, target_dir, save,
                        online=True, dryrun=True, timeout=ONLINE_DDL_CONTAINER_TIMEOUT_SECONDS,
                    )
                except TimeoutError as error:
                    raise FallbackToOfflinePath(
                        f'{name} 在线 DDL 副本预演超时（>{ONLINE_DDL_CONTAINER_TIMEOUT_SECONDS}s），转入离线迁移路径'
                    ) from error
                ddl_ms = int(result['ddl_duration_ms'])
                if ddl_ms > ONLINE_DDL_MAX_DURATION_MS:
                    raise FallbackToOfflinePath(
                        f'{name} 副本预演写锁耗时 {ddl_ms}ms 超过在线阈值 {ONLINE_DDL_MAX_DURATION_MS}ms，转入离线迁移路径'
                    )
                after_snap = read_sqlite_schema_snapshot(dst)
                violation = check_additive_schema_only(before_snap, after_snap)
                if violation is not None:
                    raise FallbackToOfflinePath(f'{name} 副本预演检出非只增结构变更（{violation}），转入离线迁移路径')
                summary[name] = {
                    'state': 'dryrun_passed',
                    'target_version': entry['version'],
                    'dryrun_ddl_duration_ms': ddl_ms,
                }
        finally:
            try:
                self.cleanup_online_migration_artifacts(operation, include_backup=False)
            except MigrationCleanupError:
                raise
            except Exception as cleanup_error:
                raise MigrationCleanupError(
                    f'在线 DDL 预演容器未能确认收口（{type(cleanup_error).__name__}），保留操作归属待对账'
                ) from cleanup_error

        # 2. 真库在线执行阶段（全部库通过副本预演后执行；失败绝不降级离线或覆写真库）。
        operation['online_migrations'] = summary
        save()
        for name in targets:
            entry = plan['databases'][name]
            live_check = self.inspect_online_migrations(operation, selected, plan, database_dir=None)
            if live_check['mode'] in ('offline', 'abort'):
                raise ValueError(f'{name} 在线迁移前实时台账状态异常（{live_check["reason"]}），原槽保持在线')
            if not (live_check.get('pending') or {}).get(name):
                summary[name].update(state='completed', live_ddl_duration_ms=0)
                save()
                continue
            summary[name]['state'] = 'running'
            save()
            live_result = self._run_database_migration_container(
                operation, image, name, entry, self.data / name, save,
                online=True, dryrun=False, timeout=ONLINE_DDL_CONTAINER_TIMEOUT_SECONDS,
            )
            summary[name].update(
                state='completed',
                live_ddl_duration_ms=int(live_result['ddl_duration_ms']),
            )
            save()
        return summary

    def migrate_databases(self, operation: dict, plan: dict, save) -> None:
        """在精确候选镜像内离线执行固定维护入口。

        :param operation: 持久维护操作。
        :param plan: 已验签资产中的完整迁移计划。
        :param save: 每库执行前后的持久回调。
        :return: None。
        """
        if self._matches_completed_migrations(operation, plan):
            self._require_migration_gate(operation)
            sources = operation.get('database_frozen_sources')
            if sources:
                atomic_json(self.gate / STARTUP_DATABASE_RECORD, {'binding': {
                    'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                    'target_release': operation['target_release'],
                    'control_release': operation['selected']['selection']['control']['release'],
                }, 'databases': sources})
            operation['database_migrations'] = {name: {'state': 'completed', 'target_version': entry['version']}
                for name, entry in plan['databases'].items()}
            save()
            return
        image = self.verify_images(operation['selected']['selection'])['control']['Id']
        for name, entry in plan['databases'].items():
            self._require_migration_gate(operation)
            status = operation.setdefault('database_migrations', {})
            status[name] = {'state': 'running', 'target_version': entry['version']}
            save()
            self._run_database_migration_container(
                operation, image, name, entry, self.data / name, save,
                online=False, dryrun=False, timeout=300,
            )
            status[name] = {'state': 'completed', 'target_version': entry['version']}
            save()

    def cleanup_database_snapshots(self, protected: set[str]) -> dict:
        """轮换当前部署的完成快照并保护活动操作。

        :param protected: 所有仍需恢复的操作 ID。
        :return: 脱敏轮换结果。
        """
        return rotate_snapshots(self.root / 'operations', self.policy['deployment'], protected)

    def capture_restore_bindings(self, operation: dict, folder: Path, save) -> None:
        """冻结本操作已重建角色的登记，避免数据快照恢复丢失其收口归属。

        :param operation: 具有精确环境维护意图的原操作。
        :param folder: 本操作双库快照目录。
        :param save: 副作用前的持久回调。
        :return: None；身份或代次异常保持维护阻断。
        """
        if 'environment_restore_bindings' in operation:
            return
        bindings = {}
        if operation.get('environment_intents'):
            with closing(sqlite3.connect((self.data / 'bench/db.sqlite').as_uri() + '?mode=ro', uri=True)) as current, closing(sqlite3.connect((folder / 'bench.sqlite').as_uri() + '?mode=ro&immutable=1', uri=True)) as original:
                current.row_factory = original.row_factory = sqlite3.Row
                for identifier, intent in operation['environment_intents'].items():
                    before = original.execute('SELECT * FROM account_environments WHERE environment_id=?', (identifier,)).fetchone()
                    after = current.execute('SELECT * FROM account_environments WHERE environment_id=?', (identifier,)).fetchone()
                    if (before is None or after is None or any(before[key] != after[key] for key in ENVIRONMENT_IDENTITY)
                            or type(after['generation']) is not int or not intent['generation'] <= after['generation'] <= intent['generation'] + 1
                            or before['generation'] != intent['generation']):
                        raise ValueError('数据库恢复的环境身份或角色代次出现外来变化')
                    bindings[identifier] = {'identity': {key: before[key] for key in ENVIRONMENT_IDENTITY},
                        'before': {key: before[key] for key in ENVIRONMENT_BINDINGS},
                        'current': {key: after[key] for key in ENVIRONMENT_BINDINGS}}
        operation['environment_restore_bindings'] = bindings
        save()

    def restore_environment_bindings(self, operation: dict, save) -> None:
        """在业务数据恢复后续接已登记角色，重复执行按精确前后值收口。

        :param operation: 已恢复双库且仍关闭准入的原操作。
        :param save: 完成回执的持久回调。
        :return: None；未知数据变化拒绝覆盖。
        """
        if operation.get('environment_restore_bindings_applied') or not operation.get('environment_restore_bindings'):
            return
        with closing(sqlite3.connect(self.data / 'bench/db.sqlite')) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute('BEGIN IMMEDIATE')
            for identifier, binding in operation['environment_restore_bindings'].items():
                actual = connection.execute('SELECT * FROM account_environments WHERE environment_id=?', (identifier,)).fetchone()
                if (actual is None or any(actual[key] != value for key, value in binding['identity'].items())
                        or {key: actual[key] for key in ENVIRONMENT_BINDINGS} not in (binding['before'], binding['current'])):
                    raise ValueError('恢复角色登记发现后来或外来的环境变化')
                # 业务字段保留快照值；仅续接原维护意图的角色，交由原运行时安全停止和重建。
                connection.execute('UPDATE account_environments SET generation=?,container_id=?,network_container_id=?,sender_container_id=?,state=?,isolation_version=? WHERE environment_id=?',
                    (*[binding['current'][key] for key in ENVIRONMENT_BINDINGS], identifier))
        operation['environment_restore_bindings_applied'] = True
        save()

    def stop_database_jobs(self, operation: dict) -> None:
        """收口本操作的离线进程，超时或重启后也不得遗留数据库写入者。

        :param operation: 已冻结的维护操作。
        :return: None；外来角色或归属不明立即阻断恢复。
        """
        identifiers = docker('ps', '-aq', '--filter', 'label=vibebench.product=v3',
            '--filter', 'label=vibebench.deployment=' + self.policy['deployment'],
            '--filter', 'label=vibebench.operation=' + operation['operation_id']).split()
        if not identifiers:
            return
        image = self.verify_images(operation['selected']['selection'])['control']['Id']
        dryrun_root = self.root / 'operations' / operation['operation_id'] / 'online-migration-dryrun'
        for item in json.loads(docker('inspect', *identifiers)):
            labels = item['Config'].get('Labels') or {}
            name = item['Name'].lstrip('/')
            live_db = next((key for key in ('bench', 'gateway') if name == 'bench-database-' + operation['operation_id'] + '-' + key), None)
            dryrun_db = next((key for key in ('bench', 'gateway') if name == 'bench-database-dryrun-' + operation['operation_id'] + '-' + key), None)
            if live_db is not None:
                expected_mount = str(self.data / live_db)
            elif dryrun_db is not None:
                expected_mount = str(dryrun_root / dryrun_db)
            else:
                expected_mount = None
            if (expected_mount is None or labels.get('vibebench.role') != 'database-migration' or item['Image'] != image
                    or not any(mount.get('Source') == expected_mount and mount.get('Destination') == '/data' for mount in item.get('Mounts', []))):
                raise ValueError('数据库维护进程归属或挂载不符')
            if item['State']['Running']:
                docker('stop', '-t', '5', item['Id'])
            docker('rm', item['Id'])

    def environment_cpu(self, environment: dict, restore: dict | None = None) -> dict:
        """冻结或恢复三角色实际CPU，兼容旧平台重建时不读取新策略文件。

        :param environment: 维护门禁内的新鲜权威环境快照。
        :param restore: 原角色NanoCpus；省略时仅冻结。
        :return: 核对后的各角色CPU额度；其他资源或归属变化拒绝收口。
        """
        roles = {'cli': 'account', 'sender': 'account-sender', 'network': 'account-network'}
        if set(environment.get('roles', {})) != set(roles):
            raise ValueError('CPU保留需要完整的三个归属角色')
        if restore is not None and (set(restore) != set(roles)
                or any(type(value) is not int or value < 10_000_000 for value in restore.values())):
            raise ValueError('原CPU额度证据不完整')
        observed = {}
        for role, label in roles.items():
            reference = environment['roles'][role]
            info = json.loads(docker('inspect', reference['id']))[0]
            labels = info['Config'].get('Labels') or {}
            if (info['Id'] != reference['id'] or info['Image'] != reference['image_id']
                    or any(labels.get(key) != value for key, value in {
                        'vibebench.product': 'v3', 'vibebench.deployment': self.policy['deployment'],
                        'vibebench.environment': environment['environment_id'], 'vibebench.role': label,
                        'vibebench.isolation-version': '2'}.items())):
                raise ValueError('CPU额度的角色归属或镜像不符')
            if type(info['HostConfig'].get('NanoCpus')) is not int or info['HostConfig']['NanoCpus'] < 0:
                raise ValueError('CPU实际额度尚未核验')
            observed[role] = info
        for role, info in observed.items():
            if restore is None or info['HostConfig']['NanoCpus'] == restore[role]:
                continue
            docker('update', '--cpus', format(restore[role] / 1_000_000_000, '.9f'), info['Id'])
            after = json.loads(docker('inspect', info['Id']))[0]
            # 在线CPU变更只允许HostConfig.NanoCpus变化，不能借恢复扩大其他预算。
            before_limits = dict(info['HostConfig'])
            before_limits['NanoCpus'] = restore[role]
            if (after['HostConfig'] != before_limits or after['Id'] != info['Id']
                    or after['Image'] != info['Image'] or after['Config'].get('Labels') != info['Config'].get('Labels')
                    or after['State']['StartedAt'] != info['State']['StartedAt']
                    or any(after['State'].get(key) != info['State'].get(key) for key in ('Status', 'Running', 'Pid'))
                    or after['RestartCount'] != info['RestartCount']):
                raise ValueError('CPU恢复后的额度或容器生命周期不符')
        return restore if restore is not None else {role: info['HostConfig']['NanoCpus'] for role, info in observed.items()}

    def update_environments(self, operation: dict, selected: dict, save) -> None:
        """按原运行状态逐项维护需要变化的账号环境。

        :param operation: 具有逐项日志的操作。
        :param selected: 目标安装记录。
        :param save: 每一步副作用后的持久回调。
        :return: None。
        """
        if not account_rebuild_required(operation['original']['selection']['account'], selected['selection']['account']):
            return
        central_only = operation.get('fast_transition', False)
        for original in operation['before']['environments']:
            if original.get('node_kind') == 'ssh':
                continue
            if not any(item['state'] == 'running' for item in original.get('roles', {}).values()):
                continue
            evidence = self._settled(operation)
            current = next(item for item in evidence['environments'] if item['environment_id'] == original['environment_id'])
            if (current.get('origin') or {}).get('release') == selected['selection']['account']['release']:
                frozen = operation.get('environment_cpu_before', {}).get(current['environment_id'])
                if frozen is not None:
                    self.environment_cpu(current, frozen)
                continue
            if not evidence['ready']:
                operation['blockers'] = evidence.get('blockers', [])[:256]
                save()
                detail = '；'.join(operation['blockers'][:3])
                raise ValueError('账号更新期间出现新的阻塞活动' + ('：' + detail if detail else ''))
            if (current['environment_id'] not in operation.setdefault('environment_cpu_before', {})
                    and current['environment_id'] not in operation.get('environment_retired', {})):
                frozen = self.environment_cpu(current)
                if all(value >= 10_000_000 for value in frozen.values()):
                    operation['environment_cpu_before'][current['environment_id']] = frozen
                    save()
                elif (self.data / 'bench/environments' / current['environment_id'] / 'runtime/cpu-resources.json').exists():
                    raise ValueError('已保存CPU策略与实际预算模式不符，需要先对账')
            operation.setdefault('environment_intents', {})[current['environment_id']] = {
                'generation': current['generation'], 'allowed_image_ids': list({
                    *[item['image_id'] for item in original.get('roles', {}).values()],
                    self.verify_images(selected['selection'])['account']['Id']})}
            save()
            result = self._environment_request({'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                'environment_id': current['environment_id'], 'generation': current['generation'], 'action': 'rebuild'}, central_only)
            fresh = self._runtime_snapshot(central_only)
            rebuilt = next(item for item in fresh['environments'] if item['environment_id'] == current['environment_id'])
            frozen = operation['environment_cpu_before'].get(current['environment_id'])
            if frozen is not None:
                self.environment_cpu(rebuilt, frozen)
            operation.setdefault('environment_results', {})[current['environment_id']] = result
            save()

    def stage_local_rollout(self, operation: dict, selected: dict, *, rebuilt: list[dict] | None = None) -> dict:
        """发布逐环境的旧来源。@param operation 已冻结的更新。@param selected 目标组合。
        @param rebuilt 已完成全量换版时的目标实测快照。@return 后台更新进度。
        """
        original = operation['original']['selection']
        target = selected['selection']
        deployment = self.policy['deployment']
        previous = read_rollout(self.gate, deployment, original['control']['release'], original['account']['release'])
        prior_entries = previous['environments'] if previous else {}
        original_id = self.verify_images(original)['account']['Id']
        target_id = original_id if original['account'] == target['account'] else self.verify_images(target)['account']['Id']
        accounts, entries, stopped_entries, rebuilt_entries = {}, {}, {}, {}
        observed = {item['environment_id']: item for item in rebuilt} if rebuilt is not None else {}
        for item in operation['before']['environments']:
            if item.get('node_kind') == 'ssh':
                continue
            identifier = item['environment_id']
            roles = item.get('roles', {})
            origin = item.get('origin') or {}
            if item['state'] in ('stopped', 'retired') and not any(role['state'] == 'running' for role in roles.values()):
                if (item['state'] == 'stopped' and item.get('platform') != 'antigravity'
                        and item.get('account_id') is not None and item.get('gateway_account_id') is not None
                        and origin.get('environment_id') == identifier and origin.get('protocol') == 1
                        and origin.get('release') == original['account']['release']
                        and origin.get('reference') == original['account']['reference']
                        and origin.get('image_id') == original_id):
                    stopped_entries[identifier] = {key: item[key] for key in
                        ('account_id', 'gateway_account_id', 'generation')}
                    stopped_entries[identifier]['origin'] = origin
                continue
            if (origin.get('release') == target['account']['release'] and origin.get('image_id') == target_id
                    and origin.get('reference') == target['account']['reference']):
                continue
            entry = {key: item.get(key) for key in ('account_id', 'gateway_account_id', 'generation')}
            entry.update(origin=origin, roles={role: value['id'] for role, value in roles.items()})
            valid_origin = (origin.get('release') == original['account']['release']
                            and origin.get('reference') == original['account']['reference']
                            and origin.get('image_id') == original_id) or prior_entries.get(identifier) == entry
            verified = (valid_origin and set(roles) == {'cli', 'sender', 'network'} and origin.get('protocol') == 1
                and all(role['image_id'] == origin.get('image_id') for role in roles.values())
                and (entry['account_id'] is not None or entry['gateway_account_id'] is not None))
            if rebuilt is not None:
                actual = observed.get(identifier, {})
                actual_origin = actual.get('origin') or {}
                if (verified and entry['account_id'] is not None and entry['gateway_account_id'] is not None
                        and actual.get('account_id') == entry['account_id']
                        and actual.get('generation', 0) > entry['generation']
                        and actual_origin.get('release') == target['account']['release']
                        and actual_origin.get('image_id') == target_id):
                    rebuilt_entries[identifier] = entry
                continue
            account = {'environment_id': identifier, 'name': item['name'], 'generation': item['generation'],
                'gateway_account_id': item.get('gateway_account_id'), 'state': 'queued'}
            accounts[identifier] = account
            if not verified:
                account.update(state='needs_check', error='旧环境镜像或账号归属待核对', retryable=False)
                continue
            entries[identifier] = entry
        record = {'schema_version': 1, 'deployment': deployment,
            'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
            'control_release': target['control']['release'], 'account_release': target['account']['release'],
            'target_image_id': target_id, 'environments': entries, 'stopped_environments': stopped_entries,
            'rebuilt_environments': rebuilt_entries}
        bench_db = self.data / 'bench/db.sqlite'
        db_node_account_releases: dict[int, str] = {}
        if operation['before'].get('nodes') and bench_db.is_file() and not bench_db.is_symlink():
            # 旧版控制端快照（ClusterStore._public）未投影 account_release；提前从只读 bench 库补齐各 SSH 节点
            # 实际运行中的账号批次，确保纯控制面发版后再次改动账号镜像时跨版本放行与 TUI 交接仍命中旧账号批次。
            with closing(sqlite3.connect(bench_db.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA busy_timeout=5000')
                if db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cluster_nodes'"
                ).fetchone() is not None:
                    for nid, raw_prep in db.execute(
                            "SELECT id, preparation_json FROM cluster_nodes WHERE kind='ssh' AND deleted_at IS NULL"
                    ):
                        try:
                            prep_doc = json.loads(raw_prep) if raw_prep else {}
                        except ValueError:
                            prep_doc = {}
                        if (isinstance(prep_doc, dict)
                                and isinstance(prep_doc.get('account_release'), str)
                                and prep_doc['account_release']):
                            db_node_account_releases[int(nid)] = prep_doc['account_release']
        if operation.get('action') == 'install' and operation.get('rolling_accounts'):
            images = self.verify_images(target)
            if all((image.get('Config', {}).get('Labels') or {}).get('vibebench.tui-install-handoff') == '1'
                    for image in (images['control'], images['account'])):
                # 节点独立更新仍需从同一次安装获得授权，普通同步不取得此范围。
                nodes = {}
                for node in operation['before'].get('nodes', []):
                    prepared = node['preparation']
                    control = prepared.get('current_release') or prepared.get('release')
                    account_rel = prepared.get('account_release') or db_node_account_releases.get(node['id'])
                    if control and (control != record['control_release']
                            or account_rel != record['account_release']):
                        nodes[str(node['id'])] = {'node_key': node['node_key'], 'revision': node['revision'],
                            'release': control, 'environments': {}}
                if nodes:
                    with closing(sqlite3.connect(bench_db.as_uri() + '?mode=ro', uri=True)) as db:
                        db.execute('PRAGMA busy_timeout=5000')
                        for node_id, environment, account_id, gateway_id, generation in db.execute(
                                'SELECT b.node_id,e.environment_id,a.id,a.cc2api_account_id,e.generation '
                                'FROM account_node_assignments b JOIN accounts a ON a.id=b.account_id '
                                'JOIN account_environments e ON e.account_id=a.id WHERE b.phase=? '
                                'AND a.deleted_at IS NULL AND a.cc2api_account_id IS NOT NULL AND e.generation>0',
                                ('ready',)):
                            if str(node_id) in nodes:
                                nodes[str(node_id)]['environments'][environment] = {'account_id': account_id,
                                    'gateway_account_id': gateway_id, 'generation': generation}
                record['tui_install_nodes'] = nodes
        # 宿主更新器作为中央门禁目录唯一写入者，登记跨版本远端节点预热/滚动放行范围，供编排与网关只读核验。
        remote_nodes = {}
        node_by_id = {}
        prior_nodes = (previous or {}).get('remote_nodes', {})
        for node in operation['before'].get('nodes', []):
            prepared = node.get('preparation') or {}
            prev_control = prepared.get('current_release') or prepared.get('release')
            prev_account = (
                prepared.get('account_release')
                or db_node_account_releases.get(node.get('id'))
                or (original['account']['release'] if prev_control == original['control']['release'] else None)
                or prev_control
            )
            node_key = node.get('node_key')
            if (prev_control and isinstance(node_key, str) and re.fullmatch(r'[a-f0-9]{32}', node_key)
                    and (prev_control != record['control_release'] or prev_account != record['account_release'])):
                remote_nodes[node_key] = {
                    'node_id': node['id'],
                    'node_key': node_key,
                    'revision': node['revision'],
                    'previous_control_release': prev_control,
                    'previous_account_release': prev_account,
                    'environments': {},
                }
                node_by_id[node['id']] = node_key
        if remote_nodes:
            for item in operation['before'].get('environments', []):
                if item.get('node_kind') != 'ssh':
                    continue
                node_key = node_by_id.get(item.get('node_id'))
                if not node_key:
                    continue
                identifier = item.get('environment_id')
                generation = item.get('generation')
                gateway_id = item.get('gateway_account_id')
                if (not isinstance(identifier, str) or type(generation) is not int or generation < 1
                        or type(gateway_id) is not int or item.get('state') == 'retired'):
                    continue
                origin = item.get('origin') if isinstance(item.get('origin'), dict) else {}
                roles = {
                    role: val['id']
                    for role, val in (item.get('roles') or {}).items()
                    if isinstance(val, dict) and isinstance(val.get('id'), str) and val['id']
                }
                rel_id = origin.get('release') or remote_nodes[node_key]['previous_account_release']
                remote_nodes[node_key]['environments'][identifier] = {
                    'account_id': item.get('account_id'),
                    'gateway_account_id': gateway_id,
                    'kind': 'agy' if item.get('platform') == 'antigravity' else 'claude',
                    'generation': generation,
                    'release_id': rel_id,
                    'image_id': origin.get('image_id') or '',
                    'roles': roles,
                    'origin': origin,
                }
            # 若快照缺少个别 SSH 账号，从只读 bench 库补齐未停机远程环境元数据（CC 与 AGY 均覆盖）。
            if bench_db.is_file() and not bench_db.is_symlink():
                with closing(sqlite3.connect(bench_db.as_uri() + '?mode=ro', uri=True)) as db:
                    db.execute('PRAGMA busy_timeout=5000')
                    for node_id, env_id, account_id, gateway_id, generation in db.execute(
                            'SELECT b.node_id,e.environment_id,a.id,a.cc2api_account_id,e.generation '
                            'FROM account_node_assignments b JOIN accounts a ON a.id=b.account_id '
                            'JOIN account_environments e ON e.account_id=a.id WHERE b.phase=? '
                            'AND a.deleted_at IS NULL AND a.cc2api_account_id IS NOT NULL AND e.generation>0',
                            ('ready',)):
                        node_key = node_by_id.get(node_id)
                        if node_key and env_id not in remote_nodes[node_key]['environments']:
                            remote_nodes[node_key]['environments'][env_id] = {
                                'account_id': account_id,
                                'gateway_account_id': gateway_id,
                                'kind': 'claude',
                                'generation': generation,
                                'release_id': remote_nodes[node_key]['previous_account_release'],
                                'image_id': '',
                                'roles': {},
                                'origin': {},
                            }
                    if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agy_node_assignments'"
                    ).fetchone() is not None:
                        for node_id, env_id, gateway_id, generation in db.execute(
                                'SELECT b.node_id,e.environment_id,p.gateway_account_id,e.generation '
                                'FROM agy_node_assignments b JOIN platform_api_environments p ON p.gateway_account_id=b.account_id '
                                'JOIN account_environments e ON e.environment_id=p.environment_id WHERE b.phase=? '
                                'AND e.generation>0',
                                ('ready',)):
                            node_key = node_by_id.get(node_id)
                            if node_key and env_id not in remote_nodes[node_key]['environments']:
                                remote_nodes[node_key]['environments'][env_id] = {
                                    'account_id': None,
                                    'gateway_account_id': gateway_id,
                                    'kind': 'agy',
                                    'generation': generation,
                                    'release_id': remote_nodes[node_key]['previous_account_release'],
                                    'image_id': '',
                                    'roles': {},
                                    'origin': {},
                                }
            # 连续切流时，同节点上尚未更换的账号可能比控制容器早多个版本。
            # 仅补全缺少实测来源的环境，代次变化即失去旧授权。
            for node_key, current in remote_nodes.items():
                prior = prior_nodes.get(node_key)
                if not prior or any(current[k] != prior.get(k) for k in ('node_key', 'node_id', 'revision')):
                    continue
                for env_id, entry in current['environments'].items():
                    old = prior['environments'].get(env_id)
                    if (not entry['origin'] and not entry['roles'] and old and old.get('release_id')
                            and all(entry[k] == old.get(k) for k in
                                    ('kind', 'account_id', 'gateway_account_id', 'generation'))):
                        entry['release_id'] = old['release_id']
            record['remote_nodes'] = remote_nodes
        atomic_json(rollout_path(self.gate, record['control_release']), record)
        return accounts

    def complete_remote_node_rollout(self, body: dict) -> dict:
        """在远端节点滚动收口后由宿主更新器原子移除中央门禁目录中该节点的 remote_nodes 记录。
        @param body 包含 deployment、node_key 与 control_release 的回执体。
        @return 移除结果摘要。
        """
        if not isinstance(body, dict):
            raise ValueError('远端节点完成回执格式无效')
        deployment = body.get('deployment')
        node_key = body.get('node_key')
        control_release = body.get('control_release')
        if (deployment != self.policy['deployment']
                or not isinstance(node_key, str) or not re.fullmatch(r'[a-f0-9]{32}', node_key)
                or not isinstance(control_release, str) or not BUILD_RE.fullmatch(control_release)):
            raise ValueError('远端节点完成回执归属无效')
        path = rollout_path(self.gate, control_release)
        try:
            record = strict_json(safe_read(path, 8 * 1024 * 1024, private=True), 8 * 1024 * 1024)
        except FileNotFoundError:
            return {'removed': False, 'node_key': node_key}
        if record.get('deployment') != deployment or record.get('control_release') != control_release:
            raise ValueError('远端节点完成回执与当前 rollout 不匹配')
        removed = False
        remote_nodes = record.get('remote_nodes')
        if isinstance(remote_nodes, dict) and node_key in remote_nodes:
            remote_nodes.pop(node_key, None)
            removed = True
        tui_nodes = record.get('tui_install_nodes')
        if isinstance(tui_nodes, dict):
            for key in [k for k, v in tui_nodes.items() if isinstance(v, dict) and v.get('node_key') == node_key]:
                tui_nodes.pop(key, None)
                removed = True
        if removed:
            atomic_json(path, record)
        return {'removed': removed, 'node_key': node_key}

    def rollout_environment(self, operation: dict, item: dict) -> dict:
        """请求新编排服务更新一个本机账号。@param operation 控制切换凭证。@param item 账号及原代次。@return 实际更新回执。"""
        body = {key: operation[key] for key in ('operation_id', 'epoch')}
        body.update({key: item[key] for key in ('environment_id', 'generation')}, action='rollout')
        return self.request('orchestrator', '/internal/v3/system-updates/environment', body, timeout=HOST_ENVIRONMENT_TIMEOUT_SECONDS)

    def health(self, operation: dict, selected: dict, *, restoring: bool = False) -> None:
        """核对镜像、身份、环境及明确允许的软件字段变化。

        :param operation: 维护前证据。
        :param selected: 应当实际运行的组合。
        :param restoring: 是否正在恢复原版。
        :return: None。
        """
        images = self.verify_images(selected['selection'])
        for control in self.controls().values():
            if control['State']['Status'] != 'running' or not _container_image_matches(control['Image'], images['control']['Id'],
                    {**selected['selection']['control'], 'digest': selected['selection']['control']['config_digest']}):
                raise ValueError('真实控制服务镜像或状态验收失败')
        after = self.metadata()
        before = (operation.get('restore_metadata') if restoring else None) or operation['before']['metadata']
        if selected['release']['schema_version'] == 2:
            asset = selected['release']['migrations']['plan']
            raw = safe_read(self.root / 'releases' / selected['release']['release'] / asset['name'])
            if len(raw) != asset['size'] or hashlib.sha256(raw).hexdigest() != asset['sha256']:
                raise ValueError('健康验收的迁移计划摘要不符')
            plan = validate_migration_plan(strict_json(raw), selected['release'])
            for name, filename in (('bench', 'db.sqlite'), ('gateway', 'gateway.sqlite')):
                try:
                    with closing(sqlite3.connect('file:' + quote(str(self.data / name / filename), safe='/') + '?mode=ro', uri=True)) as connection, connection:
                        rows = connection.execute('SELECT migration_id,version,checksum FROM system_schema_migrations ORDER BY version').fetchall()
                except sqlite3.Error as error:
                    raise ValueError('候选数据库迁移台账未完成') from error
                expected = [(step['id'], step['version'], step['checksum']) for step in plan['databases'][name]['steps']]
                if rows[:len(expected)] != expected:
                    raise ValueError('候选数据库台账与受信计划不符')
        if after['identity_sha256'] != before['identity_sha256']:
            raise ValueError('更新改变了受保护账号身份或资源')
        for name in ('bench', 'gateway'):
            if (operation['original']['release']['data_compatibility'][name]['contract']
                    == selected['release']['data_compatibility'][name]['contract']
                    and before['database_schema'][name] != after['database_schema'][name]):
                raise ValueError('未声明数据迁移改变了数据库结构')
        operation['after'] = {'database_schema': after['database_schema'], 'identity_sha256': after['identity_sha256'],
            'data_contracts': {name: selected['release']['data_compatibility'][name]['contract'] for name in ('bench', 'gateway')}}
        same_contract = (operation['original']['release']['data_compatibility']['gateway']['contract']
            == selected['release']['data_compatibility']['gateway']['contract'])
        if (restoring or same_contract) and after['software'] != before['software']:
            self.restore_software(before['software'], after['software'])
        evidence = self._settled(operation)
        if not evidence['ready']:
            raise ValueError('更新验收存在未收口工作或未知证据')
        frozen = {item['environment_id']: item for item in operation['before']['environments']}
        preserved = set()
        for item in evidence['environments']:
            if item.get('node_kind') == 'ssh' and item.get('roles'):
                if _preserved_inactive_cc(frozen.get(item['environment_id'], {}), item):
                    preserved.add(item['environment_id'])
                    continue
                origin = item.get('origin') or {}
                if (origin.get('verified') is not True or origin.get('release') != selected['selection']['account']['release']
                        or origin.get('reference') != selected['selection']['account']['reference']):
                    raise ValueError('远程账号的实际镜像来源未通过同批验收')
        for environment_id, expected_cpu in operation.get('environment_cpu_before', {}).items():
            current = next(item for item in evidence['environments'] if item['environment_id'] == environment_id)
            if self.environment_cpu(current) != expected_cpu:
                raise ValueError('更新或恢复后的CPU额度与维护前不符')
        if (not account_rebuild_required(operation['original']['selection']['account'], operation['selected']['selection']['account'])
                and not (restoring and operation.get('release_started'))):
            for original in operation['before']['environments']:
                current = next(item for item in evidence['environments'] if item['environment_id'] == original['environment_id'])
                if (current['generation'] != original['generation'] or (current.get('roles') != original.get('roles')
                        and current['environment_id'] not in preserved)):
                    raise ValueError('兼容更新意外改变了账号容器或环境代次')
        elif not restoring and not operation.get('rolling_accounts'):
            self.stage_local_rollout(operation, selected, rebuilt=evidence['environments'])

    def release(self, operation: dict) -> None:
        """只释放本操作持有的维护门禁。

        :param operation: 原操作身份。
        :return: None。
        """
        current = read_gate(self.gate, self.policy['deployment'])
        if current['phase'] != 'blocked' or current['operation_id'] != operation['operation_id'] or current['epoch'] != operation['epoch']:
            raise ValueError('维护门禁归属已经变化')
        # 先释放已发出意图的节点；部分应答丢失时中央仍封住准入，原操作可以幂等续办。
        for peer in reversed(operation.get('stopped_gate_intents', [])):
            if not self._stopped_node_gate(operation, peer, 'release'):
                raise ValueError('原节点维护门禁尚未释放')
        atomic_json(self.gate / 'admission.json', {**current, 'phase': 'idle', 'operation_id': None, 'target_release': None})

    def abandon(self, operation: dict) -> None:
        """切换前取消或超时只核对原控制服务，允许原在途工作继续完成。

        :param operation: 持有原版环境摘要的操作。
        :return: None。
        """
        if hashlib.sha256(safe_read(self.env, private=True)).hexdigest() != operation['before']['env_sha256']:
            raise ValueError('取消维护时原配置已经变化')
        controls = self.controls()
        for role, original in operation['before']['controls'].items():
            actual = controls[role]
            if actual['Id'] != original['id'] or actual['Image'] != original['image_id'] or actual['State']['Status'] != 'running':
                raise ValueError('取消维护时原控制服务状态已经变化')
        if (not operation.get('fast_transition') and not operation.get('rolling_accounts') and operation['before'].get('nodes')
                and operation.get('node_backup_requested', True)):
            self.request('orchestrator', '/internal/v3/system-updates/nodes',
                {'operation_id': operation['operation_id'], 'epoch': operation['epoch'], 'action': 'rollback'}, timeout=180)
        self.release(operation)

    def committed(self, operation: dict) -> bool:
        """重启后核对已经提交的目标组合，按持久门禁收尾。

        :param operation: committing 阶段的操作。
        :return: 已提交版本可保持时为 True。
        """
        current = read_gate(self.gate, self.policy['deployment'])
        if current['epoch'] != operation['epoch']:
            return False
        images = self.verify_images(operation['selected']['selection'])
        if any(not _container_image_matches(item['Image'], images['control']['Id'],
                {**operation['selected']['selection']['control'], 'digest': operation['selected']['selection']['control']['config_digest']})
                for item in self.controls().values()):
            return False
        if current['phase'] == 'blocked':
            # 有节点的释放可能只完成一部分；提交前健康检查已成功，已开放的节点不能再充当冻结证据。
            if not (operation.get('stopped_gate_intents') and operation.get('release_started')):
                self.health(operation, operation['selected'])
            self.release(operation)
        return True

    def restore(self, operation: dict, save) -> None:
        """在持久门禁下恢复原控制组合及原运行账号环境。

        :param operation: 已冻结的原版及副作用。
        :param save: 逐项收口持久回调。
        :return: None。
        """
        folder = self.root / 'operations' / operation['operation_id']
        original = operation['original']
        central_only = bool(operation.get('fast_transition') or operation.get('rolling_accounts'))
        # 释放门禁后的持久化故障也可能进入恢复；先重新接管并复核新接单，避免中断后来活动。
        released = read_gate(self.gate, self.policy['deployment'])['phase'] == 'idle'
        if released and not operation.get('release_started'):
            operation['release_started'] = True
            save()
        self.block(operation)
        (self.gate / STARTUP_DATABASE_RECORD).unlink(missing_ok=True)
        if operation.get('release_started') and 'restore_metadata' not in operation:
            operation['restore_metadata'] = self.metadata()
            save()
        if (operation.get('environment_intents')
                and not compatible_scratchpad(operation['selected']['release'], original['release'])):
            # 首次兼容阶段沿用原账号，激活阶段的原版必须已经能恢复磁盘布局。
            raise ValueError('原版本缺少CLI临时文件恢复能力，保留维护现场并要求兼容版本恢复')
        if released:
            runtime = self._runtime_snapshot(central_only)
            gateway = self.request('gateway', '/admin/runtime/system-update/status')
            if (runtime.get('active') != 0 or gateway.get('active') != 0
                    or any(item['blockers'] for item in runtime['environments']
                        if item['environment_id'] not in operation.get('environment_intents', {}))):
                raise ValueError('恢复前仍有在途工作或未知环境，门禁保持等待')
        original_images = self.verify_images(original['selection'])
        candidate_images = self.verify_images(operation['selected']['selection'])
        controls = self.controls(require_both=False)
        allowed = {selection['control']['config_digest'] for selection in (original['selection'], operation['selected']['selection'])}
        allowed.update(images['control']['Id'] for images in (original_images, candidate_images))
        if any(item['Image'] not in allowed for item in controls.values()):
            raise ValueError('恢复发现不属于本操作的控制服务')
        before = safe_read(folder / 'before.env', private=True)
        actual = safe_read(self.env, private=True)
        candidate = safe_read(folder / 'candidate.env', private=True)
        if actual not in (before, candidate):
            raise ValueError('恢复发现外部修改的部署配置')
        self.stop_database_jobs(operation)
        self._retire_restore_environments(operation, save)
        if (operation.get('node_resume_started') and not operation.get('node_kernels_restored')
                and (original_images['control']['Config'].get('Labels') or {}).get(KERNEL_ROLLOUT_LABEL) != '1'
                and (candidate_images['control']['Config'].get('Labels') or {}).get(KERNEL_ROLLOUT_LABEL) == '1'):
            # 首次升级失败时，先用当前候选收口已改变的节点内核，再启动历史控制端恢复角色。
            self.restore_nodes(operation, save, tui_kernel_only=True)
            operation['node_kernels_restored'] = True
            save()
        self._stop_controls()
        kernel = operation.get('tui_kernel')
        if kernel and not kernel.get('inherited'):
            kernel['restored'] = self.update_tui_kernel(kernel, 'restore')['selection']
            save()
        if operation.get('database_snapshot') and not operation.get('release_started') and not operation.get('database_restored'):
            assert_quiescent(self.data)
            self.capture_restore_bindings(operation, folder / 'database-snapshot', save)
            operation['phase'] = 'restoring_data'
            save()
            restore_snapshot(self.data, folder / 'database-snapshot', self.policy['deployment'], operation, save)
            # 原程序启动后会合法写库；持久完成边界让恢复重启继续程序验收。
            operation['database_restored'] = True
            operation['phase'] = 'restoring'
            save()
        if operation.get('database_restored') and not operation.get('release_started'):
            self.restore_environment_bindings(operation, save)
        atomic_text(self.env, before.decode())
        self._retire_legacy_controls(operation)
        self._start_controls_for_topology()
        self._connect_legacy_environments(operation)
        try:
            probes = self.wait_controls(time.monotonic() + CONTROL_HEALTH_TIMEOUT_SECONDS, central_only)
        except ControlHealthTimeout as error:
            operation.setdefault('control_health', {})['restore'] = error.probes
            save()
            raise
        if isinstance(probes, dict):
            operation.setdefault('control_health', {})['restore'] = probes
            save()
        self.restore_nodes(operation, save)
        if account_rebuild_required(original['selection']['account'], operation['selected']['selection']['account']):
            # 已持久登记的重建意图允许收口本操作造成的部分角色，未知活动仍拒绝。
            for environment_id, intent in operation.get('environment_intents', {}).items():
                evidence = self._runtime_snapshot(central_only)
                current = next(item for item in evidence['environments'] if item['environment_id'] == environment_id)
                result = self._environment_request({'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                        'environment_id': environment_id, 'generation': current['generation'],
                        'action': 'restore', 'allowed_image_ids': intent['allowed_image_ids']}, central_only)
                frozen = operation.get('environment_cpu_before', {}).get(environment_id)
                if frozen is not None:
                    fresh = self._runtime_snapshot(central_only)
                    restored = next(item for item in fresh['environments'] if item['environment_id'] == environment_id)
                    self.environment_cpu(restored, frozen)
                operation.setdefault('environment_restored', {})[environment_id] = result
                save()
        self.health(operation, original, restoring=True)
        self.release(operation)

    def _retire_restore_environments(self, operation: dict, save) -> None:
        """失败恢复旧解析器之前，用当前候选程序收口本操作的角色。

        :param operation: 含原版、候选及已持久环境意图的操作。
        :param save: 副作用前后持久回调。
        :return: None；候选程序或部分角色证明不可核验时保持维护关闭。
        """
        original = operation['original']['selection']['account']
        candidate = operation['selected']['selection']['account']
        pending = set(operation.get('environment_intents', {})) - set(operation.get('environment_restore_retired', {}))
        if (not pending or original['reference'] != image_reference('account', original['release'],
                namespace='ghcr.io/silentflower', legacy=True)
                or candidate['reference'] != image_reference('account', candidate['release'], namespace='ghcr.io/silentflower')):
            return
        # 多个新来源同时存在时，旧解析器会把兄弟环境都判为未知，须先由新所有者逐项收口。
        self._stop_controls()
        self._retire_legacy_controls(operation)
        folder = self.root / 'operations' / operation['operation_id']
        atomic_text(self.env, safe_read(folder / 'candidate.env', private=True).decode())
        self._compose('up', '-d', '--no-deps', 'gateway', 'orchestrator')
        self._connect_legacy_environments(operation)
        self.wait_controls(time.monotonic() + CONTROL_HEALTH_TIMEOUT_SECONDS)
        for identifier in sorted(pending):
            evidence = self.request('orchestrator', '/internal/v3/system-updates/snapshot', {})
            current = next(item for item in evidence['environments'] if item['environment_id'] == identifier)
            intent = operation['environment_intents'][identifier]
            if not intent['generation'] <= current['generation'] <= intent['generation'] + 1:
                raise ValueError('失败恢复收口发现外来环境代次')
            result = self._environment_request({'operation_id': operation['operation_id'], 'epoch': operation['epoch'],
                    'environment_id': identifier, 'generation': current['generation'], 'action': 'retire',
                    'allowed_image_ids': intent['allowed_image_ids']})
            operation.setdefault('environment_restore_retired', {})[identifier] = result
            save()

    def _image_inspect(self, reference: str) -> dict | None:
        try:
            image, = json.loads(docker('image', 'inspect', reference))
            return image
        except DockerImageNotFound:
            return None

    def _image_exists(self, entry: dict) -> bool:
        return any(self._image_inspect(reference) is not None
            for reference in (entry['reference'], pinned_reference(entry)))

    def check_image_cleanup(self) -> None:
        """读取部署归属及空闲门禁。@return 无，变化时延期回收。"""
        self.values()
        if read_gate(self.gate, self.policy['deployment'])['phase'] != 'idle':
            raise RuntimeError('宿主维护门禁未空闲')

    def _container_inventory(self) -> list[dict]:
        return container_inventory(lambda: _docker_read_json('/containers/json?all=1'),
            lambda identifier: _docker_read_json('/containers/' + quote(identifier, safe='') + '/json', missing_ok=True))

    def _other_deployment(self, containers: list[dict]) -> bool:
        deployment = self.policy['deployment']
        if any(shares_managed_daemon(container_labels(item), deployment) for item in containers):
            return True
        # 列表已经给出归属标签，免去网络删除后对旧 ID 的逐个检查。
        filters = urlencode({'filters': json.dumps({'label': ['vibebench.product=v3']})})
        networks = _docker_read_json('/networks?' + filters)
        if not isinstance(networks, list) or any(not isinstance(item, dict)
                or (item.get('Labels') is not None and not isinstance(item['Labels'], dict)) for item in networks):
            raise ContainerInventoryUnavailable('Docker 网络摘要待核对')
        return any(shares_managed_daemon(item.get('Labels') or {}, deployment) for item in networks)

    def _references_protected_parent(self, image: dict, protected: set[str]) -> bool:
        # 经典存储默认会回收无标签父镜像，原组合的实际镜像 ID 同样保护其父项。
        while parent := image.get('Parent'):
            if parent in protected:
                return True
            image = self._image_inspect(parent)
            if image is None:
                return False
        return False

    def _image_protected_by_daemon(self, image: dict, keys: set[str], protected: set[str]) -> bool:
        containers = self._container_inventory()
        in_use = set().union(*(container_image_keys(item) for item in containers))
        deployment = self.policy.get('deployment')
        if deployment:
            if self._other_deployment(containers):
                return True
            in_use.update(peer_node_image_keys(self.data / 'bench', containers, deployment))
        return bool((protected | in_use) & keys) or self._references_protected_parent(image, protected | in_use)

    def _remove_image(self, entry: dict, protected: set[str], *, retired: bool, live_protection) -> str:
        reference = entry['reference']
        image = self._image_inspect(reference)
        if image is None and retired:
            image = self._image_inspect(pinned_reference(entry))
        if image is None:
            return 'absent'
        labels = image['Config'].get('Labels') or {}
        keys = protection_keys([entry]) | set(filter(None, (image['Id'], (image.get('Descriptor') or {}).get('digest'))))
        if (protected & keys or labels.get('vibebench.product') != 'v3' or labels.get('vibebench.role') != entry['role']
                or labels.get('vibebench.release') != entry['release']
                or entry.get('image_id') not in (None, image['Id'])
                or entry.get('revision') and labels.get('vibebench.parent-revision') != entry['revision']
                or retired and (image.get('Os'), image.get('Architecture')) != ('linux', 'amd64')):
            return 'retained'
        aliases = image_aliases(image, entry)
        if not aliases or self._image_protected_by_daemon(image, keys, protected):
            return 'retained'
        chosen = reference if reference in aliases else pinned_reference(entry)
        if not _local_image_matches(chosen, image, {**entry, 'digest': entry['config_digest']}):
            return 'retained'
        # 核对镜像内容可能需要流式读取归档，跨进程锁仅覆盖最终保护集核对与删除。
        with live_protection() if live_protection is not None else nullcontext(set()) as live:
            if self._image_protected_by_daemon(image, keys, protected | live):
                return 'retained'
            for alias in [chosen, *(item for item in aliases if item != chosen)]:
                latest = self._image_inspect(alias)
                if latest is None:
                    continue
                if (latest['Id'] != image['Id'] or alias not in (image_aliases(latest, entry) or ())
                        or docker('ps', '-aq', '--filter', 'ancestor=' + alias).strip()):
                    return 'retained'
                # 默认非强制删除让经典存储回收无引用的无标签父镜像。
                try:
                    docker('image', 'rm', alias)
                except DockerImageNotFound:
                    continue
        return 'removed'

    def cleanup(self, current: dict, history: list[dict], active: list[dict], *,
                candidates: list[dict] | None = None, live_protection=None, prune_history: bool = True) -> dict:
        """清理已安装历史和已失效的可归属候选，保留完整恢复集合。
        @param current 当前实际安装。@param history 最近在前的完整历史。
        @param active 仍被恢复等操作引用的组合。@param candidates 本部署签名候选。
        @param live_protection 持保留锁时提供的最新保护键。@param prune_history 是否同时处理旧安装。
        @return 脱敏回收结果。
        """
        before = shutil.disk_usage(self.data).free
        protected = protection_keys(entry for item in [current, *history[:2], *active]
            for entry in item['selection'].values())
        retired = list(candidates or ())
        historical = [{**entry, 'role': role} for item in (history[2:] if prune_history else ())
            for role, entry in item['selection'].items()]
        attempted, removed, retained, absent = set(), [], [], []
        for entry, candidate in [(item, True) for item in retired] + [(item, False) for item in historical]:
            reference = entry['reference']
            if reference in attempted:
                continue
            try:
                result = self._remove_image(entry, protected, retired=candidate, live_protection=live_protection)
            except (BlockingIOError, DockerImageConflict, ContainerInventoryUnavailable):
                retained.append(reference)
                continue
            if result != 'retained':
                attempted.add(reference)
            {'removed': removed, 'retained': retained, 'absent': absent}[result].append(reference)
        return {'status': 'passed', 'removed': removed, 'retained': retained, 'absent': absent,
            'before_free_bytes': before, 'after_free_bytes': shutil.disk_usage(self.data).free}
