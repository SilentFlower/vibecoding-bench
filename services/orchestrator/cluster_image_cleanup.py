"""按远程节点的换版证据回收无引用的旧发布镜像。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from sqlite3 import Error as SQLiteError
from urllib.parse import quote

from docker.errors import DockerException, NotFound
from httpx import AsyncClient, AsyncHTTPTransport, HTTPError
from requests.exceptions import RequestException

from account_isolation import ROLE_COLUMNS
from cluster_deployment import image_config_digest, node_container_name
from runtime_files import atomic_json
from runtime_names import matches_image_reference
from system_update_contract import MANIFEST_LIMIT, ROLES, safe_read, strict_json, utc_now
from system_update_image_records import (IMAGE_RETAINED_RETRY_SECONDS, IMAGE_RETENTION_PATH, IMAGE_WRITE_RETRY_SECONDS,
    canonical_uuid, container_image_keys, container_inventory, container_labels, decode_node_image_view, image_aliases,
    image_record, image_retention_lock, image_write_grace, node_image_view_request, peer_node_image_keys, pinned_reference,
    protection_keys, shares_managed_daemon)
from system_update_gate import UPDATE_GATE


_IMAGE_ID = re.compile(r'sha256:[a-f0-9]{64}')
_JOB_FILE = re.compile(r'[a-f0-9]{32}\.json')
_LOG = logging.getLogger(__name__)
_DELETE_BUDGET_SECONDS = 4
_RETRY_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, SQLiteError, DockerException, RequestException, HTTPError)


@dataclass(frozen=True)
class _Image:
    """原节点已使用的镜像身份。历史账号回执缺少 ID 时只用于保护。"""

    role: str
    reference: str
    release: str
    image_id: str | None


def _read(path: Path) -> dict:
    value = json.loads(safe_read(path, path.lstat().st_size, private=True))
    if not isinstance(value, dict):
        raise ValueError('节点维护记录格式无效')
    return value


def _current_job(directory: Path) -> dict:
    """读取当前作业，允许上一份已归档而下一份尚未写入。@param directory 节点维护目录。@return 当前记录或空字典。"""
    try:
        return _read(directory / 'current.json')
    except FileNotFoundError:
        return {}


def _image(role: str, reference: str, release: str, image_id: str | None) -> _Image:
    if not matches_image_reference(reference, role, release) or (
            image_id is not None and not _IMAGE_ID.fullmatch(image_id)):
        raise ValueError('节点发布镜像身份无效')
    return _Image(role, reference, release, image_id)


def _selection(container: dict, preparation: dict, release: str, expected_labels: dict) -> tuple[_Image, _Image]:
    config = container['Config']
    labels = config.get('Labels') or {}
    if (any(labels.get(key) != value for key, value in expected_labels.items())
            or labels.get('vibebench.release') != release):
        raise ValueError('节点原控制容器归属已变化')
    control = _image('control', config['Image'], release, container['Image'])
    environment = dict(item.split('=', 1) for item in (config.get('Env') or ()) if '=' in item)
    account_reference = environment['V3_ACCOUNT_IMAGE']
    account_release = environment.get('V3_ACCOUNT_RELEASE') or release
    account_id = None
    if preparation.get('account_reference') == account_reference and preparation.get('account_release') == account_release:
        account_id = preparation.get('account_image_id')
    return control, _image('account', account_reference, account_release, account_id)


def _installed_images(directory: Path, job: dict, row: dict, labels: dict) -> Iterator[tuple[dict, _Image, _Image]]:
    config_sha = hashlib.sha256(row['config_json'].encode()).hexdigest()
    archives = sorted((path for path in directory.iterdir() if _JOB_FILE.fullmatch(path.name)),
                      key=lambda path: path.lstat().st_mtime_ns, reverse=True)
    for record in chain((job,), map(_read, archives)):
        if (record.get('phase') != 'completed' or record['node_id'] != row['id']
                or record['node_key'] != row['node_key'] or record['config_sha256'] != config_sha):
            continue
        job_id = record['job_id']
        if not _JOB_FILE.fullmatch(job_id + '.json'):
            raise ValueError('节点维护作业身份无效')
        frozen = _read(directory / (job_id + '-container.json'))
        if frozen['Id'] != record['old_container'] or frozen['Image'] != record['old_image']:
            raise ValueError('节点换版前的容器身份不符')
        control, account = _selection(frozen, record.get('preparation_before') or {}, record['old_release'], labels)
        yield record, control, account


def _history(directory: Path, job: dict, row: dict, labels: dict) -> list[tuple[_Image, _Image]]:
    return [(control, account) for _, control, account in _installed_images(directory, job, row, labels)]


def stopped_account_reference(directory: Path, node: dict, deployment: str, assignment: dict, environment: dict,
                              gateway_id: int, release: str, image_id: str) -> str:
    """按同一已完成作业的安装凭据和原三角色核对停机环境的历史镜像。

    :param directory: 原节点维护目录。
    :param node: 当前节点记录。
    :param deployment: 部署身份。
    :param assignment: 原账号分配。
    :param environment: 已核实停机的环境。
    :param gateway_id: 当前网关绑定。
    :param release: 三角色共同的实际发行批次。
    :param image_id: 三角色共同的实际镜像 ID。
    :return: 该节点原先安装并核验过的精确账号镜像引用。
    """
    labels = {'vibebench.product': 'v3', 'vibebench.deployment': deployment,
        'vibebench.cluster-node': node['node_key'], 'vibebench.role': 'node-control'}
    # 只读到命中的换版记录。旧回执若缺少原账号镜像 ID，不能单凭标签认定来源。
    if not directory.is_dir():
        raise ValueError('远程停机账号缺少原节点维护目录')
    for record, _, image in _installed_images(directory, _current_job(directory), node, labels):
        if image.release != release or image.image_id != image_id or not image.image_id:
            continue
        for item in record['accounts']:
            account, original = item['account'], item['environment']
            if (account['id'] == environment['account_id'] and account.get('cc2api_account_id') == gateway_id
                    and account['assignment_revision'] == assignment['revision']
                    and all(original[k] == environment[k] for k in ('environment_id', 'account_id', 'generation', *ROLE_COLUMNS.values()))):
                return image.reference
    raise ValueError('远程停机账号缺少原三角色与历史镜像的匹配证明')


def _candidate_references(remote, image: _Image, proof: dict | None = None) -> list[str] | None:
    try:
        actual = remote.images.get(image.image_id).attrs
    except NotFound:
        return []
    return _owned_references(actual, image, proof)


def _owned_references(actual: dict, image: _Image, proof: dict | None) -> list[str] | None:
    if not _matches_image(actual, image):
        return None
    if proof is not None:
        return image_aliases(actual, proof) or None
    tags = actual.get('RepoTags') or []
    digests = actual.get('RepoDigests') or []
    if not isinstance(tags, list) or not isinstance(digests, list):
        return None
    repository = image.reference.rsplit(':', 1)[0]

    def valid_digest(value) -> bool:
        if not isinstance(value, str):
            return False
        repo, separator, digest = value.partition('@')
        return separator == '@' and repo == repository and _IMAGE_ID.fullmatch(digest) is not None

    if (any(not valid_digest(ref) for ref in digests)
            or any(tag != image.reference and not valid_digest(tag) for tag in tags)):
        return None
    digest_refs = {ref for ref in digests} | {tag for tag in tags if tag != image.reference}
    if len(digest_refs) > 1:
        return None
    references = ([image.reference] if image.reference in tags else []) + list(digest_refs)
    return references or None


def _matches_image(actual: dict, image: _Image) -> bool:
    labels = actual['Config'].get('Labels') or {}
    return ((image.image_id is None or actual['Id'] == image.image_id)
            and labels.get('vibebench.product') == 'v3' and labels.get('vibebench.role') == image.role
            and labels.get('vibebench.release') == image.release)


def _available(remote, image: _Image) -> bool:
    try:
        return _matches_image(remote.images.get(image.reference).attrs, image)
    except NotFound:
        return False


def _protected_images(remote, current: tuple[_Image, _Image], history: list[tuple[_Image, _Image]]) -> set[_Image]:
    protected = set(current)
    seen = {tuple(image.reference for image in current)}
    complete = 0
    for pair in history:
        key = tuple(image.reference for image in pair)
        if key in seen:
            continue
        seen.add(key)
        protected.update(pair)
        # 历史镜像可能已被手工删掉一半，仍要保留足够的完整回退组合。
        if all(_available(remote, image) for image in pair):
            complete += 1
            if complete == 2:
                break
    return protected


def _image_keys(image: _Image, proof: dict | None) -> set[str]:
    keys = set(filter(None, (image.image_id, image.reference)))
    if proof is not None:
        keys.update(protection_keys([proof]))
    return keys


def _remote_containers(remote) -> list[dict]:
    def inspect_control(identifier):
        try:
            return remote.api.inspect_container(identifier)
        except NotFound:
            return None

    return container_inventory(lambda: remote.api.containers(all=True), inspect_control)


def _check_node_row(service, row: dict, *, wait_for_writer: bool = True) -> None:
    if UPDATE_GATE.state()['phase'] != 'idle' or service.closing:
        raise RuntimeError('平台状态已变化')
    fresh = service.store.get(row['id'], wait_for_writer=wait_for_writer)
    if any(fresh[key] != row[key] for key in ('node_key', 'revision', 'config_json', 'preparation_json')):
        raise RuntimeError('节点状态已变化')


async def _live_image_keys(deployment: str, host_scope: dict, query: tuple) -> set[str]:
    socket, headers, body = query
    transport = AsyncHTTPTransport(uds=str(socket), retries=0)
    async with AsyncClient(transport=transport, trust_env=False, timeout=None) as client:
        async with client.stream('POST', f'http://updater{IMAGE_RETENTION_PATH}', headers=headers, content=body) as response:
            if response.status_code != 200:
                raise ValueError('独立更新器镜像保留范围暂不可用')
            raw = bytearray()
            async for part in response.aiter_bytes():
                if len(raw) + len(part) > MANIFEST_LIMIT:
                    raise ValueError('节点镜像保护集超出大小限制')
                raw.extend(part)
    view = decode_node_image_view(deployment, host_scope, bytes(raw))
    return protection_keys(view['protected'])


async def _delete_references(service, row: dict, deployment: str, host_scope: dict | None, query: tuple | None,
                             socket: Path, api_version: str, image: _Image, references: list[str], proof: dict | None) -> str:
    # 同一绝对时限覆盖保留视图和 Docker 请求，即使远端分段返回也会释放共享锁。
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DELETE_BUDGET_SECONDS

    def check_current():
        # SQLite 写者占用时立即退出，避免在共享保留锁内等待数据库。
        _check_node_row(service, row, wait_for_writer=False)
        if loop.time() >= deadline:
            raise TimeoutError('已用完节点镜像删除预算')

    async with asyncio.timeout_at(deadline):
        with image_retention_lock(service.data, exclusive=False) if query else nullcontext():
            if query and _image_keys(image, proof) & await _live_image_keys(deployment, host_scope, query):
                return 'protected'
            transport = AsyncHTTPTransport(uds=str(socket), retries=0)
            base = f'http://docker/v{api_version}'
            async with AsyncClient(transport=transport, trust_env=False, timeout=None) as client:
                for reference in references:
                    check_current()
                    url = base + '/images/' + quote(reference, safe='/:')
                    latest = await client.get(url + '/json')
                    if latest.status_code == 404:
                        continue
                    latest.raise_for_status()
                    aliases = _owned_references(latest.json(), image, proof)
                    if not aliases or reference not in aliases or not set(aliases) <= set(references):
                        return 'identity_or_alias_changed'
                    # 只按实际镜像查询受影响容器。Docker 继续执行非强制删除的最终防护。
                    use = await client.get(base + '/containers/json', params={'all': '1',
                        'filters': json.dumps({'ancestor': [image.image_id]})})
                    use.raise_for_status()
                    if use.json() != []:
                        return 'referenced'
                    check_current()
                    deletion = await client.delete(url, params={'force': 'false', 'noprune': 'true'})
                    if deletion.status_code != 404:
                        deletion.raise_for_status()
                remaining = await client.get(base + '/images/' + quote(image.image_id, safe='/:') + '/json')
                if remaining.status_code == 404:
                    return 'removed'
                remaining.raise_for_status()
                raise RuntimeError('节点旧镜像回收尚未确认')


def _remove(service, row: dict, node, remote, deployment: str, host_scope: dict | None,
            image: _Image, check_remote, proof: dict | None = None) -> str:
    references = _candidate_references(remote, image, proof)
    if references is None:
        return 'identity_or_alias_changed'
    if not references:
        return 'absent'
    keys = _image_keys(image, proof)
    containers = _remote_containers(remote)
    if any(keys & container_image_keys(item) for item in containers):
        return 'referenced'
    if keys & peer_node_image_keys(service.data, containers, deployment, own_node=row['node_key']):
        return 'protected'
    if _foreign_deployment(remote, deployment, containers):
        return 'protected'
    check_remote()
    socket = node.docker_socket()
    api_version = remote.api._version
    if not re.fullmatch(r'1\.[0-9]{1,3}', api_version):
        raise ValueError('节点 Docker API 版本无效')
    query = node_image_view_request(deployment, host_scope, None, protection_only=True) if host_scope else None
    return asyncio.run(_delete_references(service, row, deployment, host_scope, query,
        socket, api_version, image, references, proof))


def _free_bytes(node) -> int | None:
    try:
        return node.observe()['disk_available_bytes']
    except (ValueError, OSError):
        return None


def cleanup_node_images(service, node_id: int, deployment: str, release: str, *, host_scope: dict | None = None) -> None:
    """核对已成功换版的节点并回收超出保留范围的旧镜像。

    :param service: 当前中央节点服务，调用方持有单节点操作锁和平台准入。
    :param node_id: 原已登记远程节点。
    :param deployment: 当前平台部署身份。
    :param release: 当前中央已部署控制批次。
    :param host_scope: 已接入固定宿主时的节点保留视图范围。
    :return: 无；回执保存在节点私有维护目录。
    """
    row = service.store.get(node_id)
    preparation = json.loads(row['preparation_json'] or '{}')
    if preparation.get('state') != 'prepared' or preparation.get('release') != release:
        return
    node = service.connection(node_id)
    directory = node.private / 'maintenance'
    try:
        job = _read(directory / 'current.json')
    except FileNotFoundError:
        return
    if (job.get('phase') != 'completed' or job.get('target_release') != release or job.get('node_id') != node_id
            or job.get('node_key') != row['node_key']
            or job.get('config_sha256') != hashlib.sha256(row['config_json'].encode()).hexdigest()):
        return
    path = directory / 'image-cleanup.json'
    scope = {'job_id': job['job_id'], 'revision': row['revision'], 'container_id': preparation['container_id'], 'release': release}
    try:
        result = _read(path)
    except FileNotFoundError:
        result = {}
    if result.get('scope') != scope:
        result = {'scope': scope, 'outcomes': {}, 'state': 'pending'}
    if result['state'] == 'completed':
        return

    labels = {'vibebench.product': 'v3', 'vibebench.deployment': deployment,
              'vibebench.cluster-node': row['node_key'], 'vibebench.role': 'node-control'}
    name = node_container_name(deployment, row['node_key'])
    try:
        remote = service.docker(node_id)

        def check_current():
            _check_node_row(service, row)
            control = remote.containers.get(name)
            if control.id != preparation['container_id'] or control.status != 'running':
                raise RuntimeError('节点当前控制容器尚未就绪')
            return _selection(control.attrs, preparation, release, labels)

        current = check_current()
        if current[1].image_id is None or not _available(remote, current[1]):
            raise RuntimeError('节点当前账号镜像尚未核对')
        if node.agent_health(name) != {'protocol': 1, 'node_key': row['node_key'], 'deployment': deployment,
                                      'release': release, 'state': 'ready'}:
            raise RuntimeError('节点健康回执已变化')
        history = _history(directory, job, row, labels)
        protected = _protected_images(remote, current, history)
        containers = _remote_containers(remote)
        if _foreign_deployment(remote, deployment, containers):
            raise RuntimeError('远程节点由多个受管部署共用')
        peer_keys = peer_node_image_keys(service.data, containers, deployment, own_node=row['node_key'])
        protected_ids = {image.image_id for image in protected}
        protected_refs = {image.reference for image in protected}
        # 同一个账号镜像可以被多次换版复用。逐批保留时不能回收共享的原引用。
        candidates = {image.reference: image for pair in history for image in pair
                      if image.image_id and image.image_id not in protected_ids and image.reference not in protected_refs}
        present = set(remote.api.images(all=True, quiet=True)) if candidates else set()
        if candidates and 'before_free_bytes' not in result:
            result['before_free_bytes'] = _free_bytes(node)
        for reference, image in candidates.items():
            if result['outcomes'].get(reference) != 'removed':
                if {image.image_id, reference} & peer_keys:
                    result['outcomes'][reference] = 'protected'
                    continue
                result['outcomes'][reference] = (_remove(service, row, node, remote, deployment, host_scope, image, check_current)
                    if image.image_id in present else 'absent')
        if candidates:
            result['after_free_bytes'] = _free_bytes(node)
        result.update(state='pending' if 'protected' in result['outcomes'].values() else 'completed', error_type=None)
    except Exception as error:
        # 镜像回收的错误不会进入原换版回退流程。下轮沿实际镜像状态重新核对。
        result.update(state='pending', error_type=type(error).__name__)
    result['updated_at'] = time.time()
    atomic_json(path, result)


def _independent_candidates(directory: Path, row: dict):
    if directory.is_symlink():
        raise ValueError('节点镜像来源目录不能为链接')
    try:
        with os.scandir(directory) as entries:
            identifiers = [entry.name for entry in entries
                if canonical_uuid(entry.name) and entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return
    expected = {'node_id': row['id'], 'node_key': row['node_key'],
        'config_sha256': hashlib.sha256(row['config_json'].encode()).hexdigest()}
    for identifier in identifiers:
        for role in ROLES:
            try:
                receipt = strict_json(safe_read(directory / identifier / (role + '.json'), private=True))
                if (receipt['operation_id'] != identifier or receipt['existed'] is not False
                        or any(receipt.get(key) != value for key, value in expected.items())):
                    continue
                entry = receipt['image']
                image = image_record(role, entry, entry.get('image_id'))
                yield {**image, 'operation_id': identifier, 'write_pending': image['image_id'] is None}
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                continue


def _retired_image(remote, proof: dict) -> _Image | str:
    try:
        actual = remote.images.get(proof['reference']).attrs
    except NotFound:
        try:
            actual = remote.images.get(pinned_reference(proof)).attrs
        except NotFound:
            return 'absent'
    image = _image(proof['role'], proof['reference'], proof['release'], actual['Id'])
    labels = actual['Config'].get('Labels') or {}
    if (not _matches_image(actual, image) or proof.get('image_id') not in (None, image.image_id)
            or labels.get('vibebench.parent-revision') != proof['revision']
            or (actual.get('Os'), actual.get('Architecture')) != ('linux', 'amd64')
            or not image_aliases(actual, proof)):
        return 'identity_or_alias_changed'
    return image


def _foreign_deployment(remote, deployment: str, containers: list[dict]) -> bool:
    for container in containers:
        if shares_managed_daemon(container_labels(container), deployment):
            return True
    return any(shares_managed_daemon(network.get('Labels') or {}, deployment)
        for network in remote.api.networks(filters={'label': 'vibebench.product=v3'}))


def _candidate_inventory(service, row, node, deployment, directory, job):
    preparation = json.loads(row['preparation_json'] or '{}')
    original = preparation.get('original_preparation') or job.get('preparation_before') or {}
    remote = service.docker(row['id'])
    name = node_container_name(deployment, row['node_key'])
    labels = {'vibebench.product': 'v3', 'vibebench.deployment': deployment,
        'vibebench.cluster-node': row['node_key'], 'vibebench.role': 'node-control'}
    control = remote.containers.get(name)
    current_release = (control.attrs['Config'].get('Labels') or {}).get('vibebench.release')
    saved = preparation if preparation.get('container_id') == control.id else original
    current = _selection(control.attrs, saved, current_release, labels)
    mounts = [item for item in control.attrs['Mounts'] if item.get('Destination') == '/data']
    if (len(mounts) != 1 or mounts[0].get('RW') is not True
            or mounts[0].get('Source') != json.loads(row['config_json'])['data_root']
            or control.status != 'running' or not _available(remote, current[1])):
        return
    if node.agent_health(name) != {'protocol': 1, 'node_key': row['node_key'], 'deployment': deployment,
                                  'release': current_release, 'state': 'ready'}:
        return
    history = _history(directory, job, row, labels) if directory.is_dir() else []
    protected = _protected_images(remote, current, history)
    keep = protection_keys({'reference': item.reference, 'image_id': item.image_id} for item in protected)
    containers = _remote_containers(remote)
    if _foreign_deployment(remote, deployment, containers):
        return
    keep.update(peer_node_image_keys(service.data, containers, deployment, own_node=row['node_key']))
    in_use = set().union(*(container_image_keys(item) for item in containers))
    return remote, name, control.id, current_release, keep, in_use


def cleanup_node_candidates(service, row: dict, deployment: str, release: str, *,
                            host_scope: dict | None, view: dict | None, cooldowns: dict[str, float] | None = None) -> None:
    """回收从未成功换批的已失效来源，保留原运行及准备目标。
    @param service 中央服务，调用方持门禁和节点锁。@param row 已固定配置的节点。
    @param deployment 当前部署。@param release 活动中央批次。
    @param host_scope 固定宿主的保留范围。@param view 宿主已验证的来源页。
    @param cooldowns 当前节点及保护视图的候选重检时间。@return 无。
    """
    node_id = row['id']
    node = service.connection(node_id)
    directory = node.private / 'maintenance'
    candidates = chain((view or {}).get('candidates', ()), _independent_candidates(directory / 'image-acquisitions', row))
    if cooldowns is None:
        cooldowns = {}
    now = time.monotonic()
    for key, until in tuple(cooldowns.items()):
        if until <= now:
            del cooldowns[key]

    keep = protection_keys((view or {}).get('protected', ()))
    keep.update(filter(None, (os.environ.get('V3_CONTROL_IMAGE'), os.environ.get('V3_ACCOUNT_IMAGE'))))
    selected_releases = {'control': release, 'account': os.environ.get('V3_ACCOUNT_RELEASE') or release}

    path = directory / 'image-candidate-cleanup.json'
    config_sha = hashlib.sha256(row['config_json'].encode()).hexdigest()
    try:
        result = _read(path)
    except FileNotFoundError:
        result = {}
    if result.get('config_sha256') != config_sha:
        result = {'config_sha256': config_sha, 'outcomes': {}}
    outcomes = dict(result['outcomes'])
    absent_since = dict(result.get('absent_since') or {})

    due = {}
    for candidate in candidates:
        if not canonical_uuid(candidate.get('operation_id')):
            continue
        try:
            proof = image_record(candidate['role'], candidate, candidate.get('image_id'))
        except (ValueError, KeyError, TypeError):
            continue
        key = candidate['operation_id'] + ':' + proof['role']
        if (key not in cooldowns and outcomes.get(key) not in ('removed', 'absent')
                and proof['release'] != selected_releases[proof['role']] and not protection_keys([proof]) & keep):
            due.setdefault(key, (candidate, proof))
    if not due:
        return
    job = _current_job(directory)
    if job and job['phase'] not in ('completed', 'rolled_back', 'platform_restored'):
        return

    try:
        inventory = _candidate_inventory(service, row, node, deployment, directory, job)
    except _RETRY_ERRORS as error:
        inventory = None
        _LOG.debug('节点镜像暂不可核对 node=%s error_type=%s', node_id, type(error).__name__)
    if inventory is None:
        cooldowns.update(dict.fromkeys(due, time.monotonic() + IMAGE_RETAINED_RETRY_SECONDS))
        return
    remote, name, control_id, current_release, local_keep, in_use = inventory
    keep.update(local_keep)

    def check_current(identifier):
        _check_node_row(service, row)
        actual = remote.containers.get(name)
        if actual.id != control_id or actual.status != 'running':
            raise RuntimeError('节点当前控制容器已变化')
        # SSH 门禁可按原连接超时重试，因此在共享锁外完成。
        gate = node.execution_environment(name, {'action': 'read', 'node_key': row['node_key'],
            'deployment': deployment, 'operation_id': identifier, 'epoch': identifier,
            'target_release': current_release, 'created_at': utc_now()}, 'platform-gate')
        if gate.get('phase') != 'idle' or gate.get('deployment') != deployment:
            raise RuntimeError('远程节点门禁已变化')

    for key, (candidate, proof) in due.items():
        identifier = candidate['operation_id']
        try:
            keys = protection_keys([proof])
            if keys & in_use:
                outcome = 'referenced'
            elif keys & keep:
                outcome = 'protected'
            else:
                image = _retired_image(remote, proof)
                # 除了来源声明的 ID，还按实际 OCI ID 检查引用，再决定是否流式读取归档。
                if isinstance(image, str):
                    outcome = image
                elif image.image_id in in_use:
                    outcome = 'referenced'
                elif image.image_id in keep:
                    outcome = 'protected'
                elif image.image_id != proof['config_digest'] and image_config_digest(remote, image.image_id,
                        {'os': 'linux', 'architecture': 'amd64'}) != proof['config_digest']:
                    outcome = 'identity_or_alias_changed'
                else:
                    outcome = _remove(service, row, node, remote, deployment, host_scope, image,
                        lambda: check_current(identifier), proof)
        except _RETRY_ERRORS as error:
            cooldowns[key] = time.monotonic() + IMAGE_RETAINED_RETRY_SECONDS
            _LOG.debug('节点镜像延期回收 operation=%s node=%s error_type=%s', identifier, node_id, type(error).__name__)
            continue
        if outcome == 'absent' and candidate.get('write_pending'):
            remaining = image_write_grace(absent_since, key, time.time())
            if remaining:
                cooldowns[key] = time.monotonic() + min(remaining, IMAGE_WRITE_RETRY_SECONDS)
                continue
        absent_since.pop(key, None)
        outcomes[key] = outcome
        if outcome not in ('removed', 'absent'):
            cooldowns[key] = time.monotonic() + IMAGE_RETAINED_RETRY_SECONDS
    updated = {**result, 'outcomes': outcomes}
    if absent_since or 'absent_since' in result:
        updated['absent_since'] = absent_since
    if updated != result:
        atomic_json(path, updated)
