"""固定宿主和编排端共用的镜像归属、保留视图及协同锁。"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
import re
from stat import S_ISREG
from uuid import UUID

from runtime_files import directory_fd, private_directory
from runtime_names import matches_image_reference
from system_update_connection import UnixUpdateConnection
from system_update_contract import DEPLOYMENT_RE, MANIFEST_LIMIT, ROLES, safe_read, strict_json

IMAGE_CACHE_DIRECTORY = 'cluster-image-cache'
IMAGE_RETENTION_PATH = '/maintenance/node-image-retention'
PREFETCH_RECORD_LABEL = 'vibebench.node-image-prefetch-records'
PREFETCH_RECORD_MOUNT = '/prefetch-records'
DIGEST = re.compile('sha256:[0-9a-f]{64}')
NODE_KEY = re.compile('[0-9a-f]{32}')
_NODE_JOB = re.compile(r'[0-9a-f]{32}\.json')
REVISION = re.compile('[0-9a-f]{40}')
CONFIG_SHA = re.compile('[0-9a-f]{64}')
PAGE_SIZE = 32
IMAGE_RETAINED_RETRY_SECONDS = 15 * 60
IMAGE_WRITE_RETRY_SECONDS = 120
IMAGE_WRITE_GRACE_SECONDS = 30 * 60


class ContainerInventoryUnavailable(RuntimeError):
    """全量容器引用或受管控制端环境仍待核对。"""


@contextmanager
def image_retention_lock(bench: Path, *, exclusive: bool, create: bool = False):
    """在固定 inode 上串行化保护集变更与一个镜像的删除。
    @param bench 中央受信数据根。@param exclusive 是否写入保护集。
    @param create 固定宿主首次创建锁。@return 持锁上下文。
    """
    directory = bench / IMAGE_CACHE_DIRECTORY
    if create:
        private_directory(directory)
    parent = directory_fd(directory)
    try:
        owner = os.fstat(parent)
        if owner.st_uid != os.geteuid() or owner.st_mode & 0o777 != 0o700:
            raise ValueError('镜像保留锁目录权限或归属无效')
        mode = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
        descriptor = os.open('retention.lock', mode | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        try:
            info = os.fstat(descriptor)
            if (not S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o777 != 0o600
                    or info.st_nlink != 1 or info.st_size != 0):
                raise ValueError('镜像保留锁权限或归属无效')
            flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH | fcntl.LOCK_NB
            fcntl.flock(descriptor, flags)
            # 锁路径从不原子替换，若离线恢复改变目录身份则重新认领。
            current = os.stat('retention.lock', dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError('镜像保留锁已被替换')
            yield
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


def image_record(role: str, entry: dict, image_id: str | None = None) -> dict:
    """投影经核对的角色、来源和可选实际镜像 ID。
    @param role 角色。@param entry 签名组件选择。@param image_id 原实际镜像。@return 私有来源投影。
    """
    fields = ('reference', 'release', 'revision', 'config_digest', 'registry_digest')
    if (role not in ROLES or not isinstance(entry, dict)
            or any(not isinstance(entry.get(key), str) for key in fields)
            or not matches_image_reference(entry['reference'], role, entry['release'])
            or not REVISION.fullmatch(entry['revision'])
            or any(not DIGEST.fullmatch(entry[key]) for key in ('config_digest', 'registry_digest'))
            or image_id is not None and (not isinstance(image_id, str) or not DIGEST.fullmatch(image_id))):
        raise ValueError('回收镜像的角色或来源身份无效')
    return {'role': role, **{key: entry[key] for key in fields}, 'image_id': image_id}


def pinned_reference(entry: dict) -> str:
    """拼接精确的签名仓库引用。@param entry 原组件选择。@return 仓库及固定摘要。"""
    return entry['reference'].rsplit(':', 1)[0] + '@' + entry['registry_digest']


def protection_keys(entries) -> set[str]:
    """保护同一镜像的别名和内容身份。@param entries 已核对的角色集合。@return 不可修改的引用与身份。"""
    result = set()
    for entry in entries:
        result.add(entry['reference'])
        if entry.get('registry_digest'):
            result.add(pinned_reference(entry))
        for key in ('config_digest', 'registry_digest', 'image_id'):
            if entry.get(key):
                result.add(entry[key])
    return result


def image_aliases(image: dict, entry: dict) -> list[str] | None:
    """核对该对象只拥有受信的原 tag 及仓库摘要。@param image Docker inspect。@param entry 来源。@return 可删引用或冲突。"""
    tags, digests = image.get('RepoTags') or [], image.get('RepoDigests') or []
    if not isinstance(tags, list) or not isinstance(digests, list):
        return None
    pinned = pinned_reference(entry) if entry.get('registry_digest') else None
    allowed_tags = (entry['reference'],) if pinned is None else (entry['reference'], pinned)
    if (any(not isinstance(tag, str) or tag not in allowed_tags for tag in tags)
            or any(not isinstance(ref, str) or ref != pinned for ref in digests)):
        return None
    present = set(tags) | set(digests)
    return [ref for ref in allowed_tags if ref in present]


def shares_managed_daemon(labels: dict, deployment: str) -> bool:
    """识别同 daemon 的另一个确切受管部署。@param labels Docker 标签。@param deployment 本部署。@return 是否冲突。"""
    other = labels.get('vibebench.deployment')
    return (labels.get('vibebench.product') == 'v3' and isinstance(other, str)
            and DEPLOYMENT_RE.fullmatch(other) is not None and other != deployment)


def container_labels(container: dict) -> dict:
    """读取容器摘要或原 inspect 的标签。@param container Docker 容器记录。@return 原标签。"""
    if 'Labels' in container:
        return container['Labels'] or {}
    return (container.get('Config') or {}).get('Labels') or {}


def _managed_control(labels: dict) -> bool:
    return (labels.get('vibebench.product') == 'v3'
            and labels.get('vibebench.role') in ('gateway', 'orchestrator', 'ingress', 'node-control'))


def container_inventory(list_containers, inspect_control) -> list[dict]:
    """以原子摘要保留实际引用，仅补查受管控制端环境。
    @param list_containers 读取全量摘要。@param inspect_control 按 ID 读取控制端，HTTP 404 返回空。
    @return 已核对的容器集合，仍存在的受管控制端无法核对时延期。
    """
    def snapshot():
        summaries = list_containers()
        if not isinstance(summaries, list) or any(
                not isinstance(item, dict) or not isinstance(item.get('Id'), str) or not item['Id']
                or (item.get('Labels') is not None and not isinstance(item['Labels'], dict)) for item in summaries):
            raise ContainerInventoryUnavailable('Docker 容器摘要待核对')
        return summaries

    containers = snapshot()
    configs, missing = {}, set()
    for summary in containers:
        if not _managed_control(container_labels(summary)):
            continue
        identifier = summary['Id']
        actual = inspect_control(identifier)
        if actual is None:
            missing.add(identifier)
            continue
        config = actual.get('Config') if isinstance(actual, dict) and actual.get('Id') == identifier else None
        if not isinstance(config, dict) or 'Env' not in config:
            raise ContainerInventoryUnavailable('受管控制容器的环境待核对')
        env = config['Env']
        if env is not None and (not isinstance(env, list) or any(not isinstance(line, str) for line in env)):
            raise ContainerInventoryUnavailable('受管控制容器的环境待核对')
        configs[identifier] = {'Image': config.get('Image'), 'Env': env}
    # Docker 会对仍在摘要里的 dead 容器返回 404。再次列出才能确认控制端确已消失。
    if missing:
        containers = snapshot()
        if any(item['Id'] in missing or (_managed_control(container_labels(item)) and item['Id'] not in configs)
                for item in containers):
            raise ContainerInventoryUnavailable('当前受管控制容器的环境待核对')
    return [{**item, 'Config': configs[item['Id']]} if item['Id'] in configs else item for item in containers]


def container_image_keys(container: dict) -> set[str]:
    """收集全部容器的实际引用及受管控制端冻结选择。@param container Docker 摘要或 inspect。@return 镜像 ID 或引用。"""
    config = container.get('Config') or {}
    manifest = container.get('ImageManifestDescriptor') or {}
    keys = {container.get('Image'), container.get('ImageID'), manifest.get('digest'), config.get('Image')}
    labels = container_labels(container)
    deployment = labels.get('vibebench.deployment')
    if _managed_control(labels) and isinstance(deployment, str) and DEPLOYMENT_RE.fullmatch(deployment):
        keys.update(line.split('=', 1)[1] for line in (config.get('Env') or ())
            if line.startswith(('V3_ACCOUNT_IMAGE=', 'V3_CONTROL_IMAGE=')))
    keys.discard(None)
    return keys


def peer_node_image_keys(bench: Path, containers: list[dict], deployment: str, *, own_node: str | None = None) -> set[str]:
    """合并同 daemon 上已登记节点的冻结换版来源。
    @param bench 中央资料根。@param containers daemon 的实际容器。@param deployment 当前部署。
    @param own_node 已单独核对历史的节点。@return 共享缓存中其它节点的保护键。
    """
    peers = {}
    for container in containers:
        labels = container_labels(container)
        node_key = labels.get('vibebench.cluster-node')
        if (labels.get('vibebench.product') == 'v3' and labels.get('vibebench.role') == 'node-control'
                and labels.get('vibebench.deployment') == deployment and node_key != own_node
                and isinstance(node_key, str) and NODE_KEY.fullmatch(node_key)):
            peers[node_key] = {key: labels[key] for key in ('vibebench.product', 'vibebench.role',
                'vibebench.deployment', 'vibebench.cluster-node')}
    result = set()
    for node_key, expected in peers.items():
        directory = bench / 'cluster-private' / node_key / 'maintenance'
        try:
            parent = directory_fd(directory)
        except FileNotFoundError:
            continue
        try:
            with os.scandir(parent) as entries:
                names = [entry.name for entry in entries if entry.is_file(follow_symlinks=False)
                    and (entry.name == 'current.json' or _NODE_JOB.fullmatch(entry.name))]
        finally:
            os.close(parent)
        for name in names:
            try:
                job = strict_json(safe_read(directory / name, private=True))
                identifier = job.get('job_id')
                if (job.get('node_key') != node_key or not isinstance(identifier, str) or not NODE_KEY.fullmatch(identifier)
                        or name not in ('current.json', identifier + '.json')):
                    continue
                frozen = strict_json(safe_read(directory / (identifier + '-container.json'), private=True))
            except FileNotFoundError:
                continue
            labels = container_labels(frozen)
            if (frozen.get('Id') == job.get('old_container') and DIGEST.fullmatch(frozen.get('Image') or '')
                    and frozen['Image'] == job.get('old_image') and all(labels.get(key) == value for key, value in expected.items())):
                # 回收方仅能穷举本节点的回退组合。同 daemon 其它节点的已确认来源全量保护。
                result.update(container_image_keys(frozen))
    return result


def canonical_uuid(value) -> bool:
    """校验持久操作的规范 UUID。@param value 记录字段。@return 是否规范。"""
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def image_write_grace(absent_since: dict, key: str, now: float) -> float:
    """从首次缺席观察起计算迟到写入的剩余宽限。
    @param absent_since 原回执中的缺席观察。@param key 候选键。@param now 当前 Unix 时间。
    @return 剩余秒数，到期时为零。
    """
    first = absent_since.get(key)
    if type(first) not in (int, float) or not 0 <= first <= now:
        first = absent_since[key] = now
    return max(0, first + IMAGE_WRITE_GRACE_SECONDS - now)


def node_image_view_request(deployment: str, node: dict, after: str | None, *, protection_only: bool = False):
    """构造原独立更新 socket 的认证查询。
    @param deployment 当前部署。@param node 冻结的中央节点。@param after 上页操作 ID。
    @param protection_only 是否仅读取保护集。@return socket 路径、请求头和正文。
    """
    directory = Path(os.environ['V3_UPDATE_SOCKET_DIR'])
    token = safe_read(directory / 'token', 128, private=True).decode().strip()
    if not re.fullmatch('[a-f0-9]{64}', token):
        raise ValueError('镜像保留视图令牌无效')
    request = {'deployment': deployment, 'node_id': node['id'], 'node_key': node['node_key'],
        'config_sha256': node['config_sha256'], 'node_revision': node['revision'],
        'after': after, 'protection_only': protection_only}
    return directory / 'updater.sock', {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}, json.dumps(request).encode()


def decode_node_image_view(deployment: str, node: dict, raw: bytes) -> dict:
    """核对当前部署的私有保留视图。
    @param deployment 当前部署。@param node 冻结的中央节点。@param raw 受限响应正文。@return 已核对私有视图。
    """
    result = strict_json(raw)
    if (result.get('protocol') != 1 or result.get('deployment') != deployment
            or result.get('node_key') != node['node_key'] or not canonical_uuid(result.get('revision'))
            or not isinstance(result.get('protected'), list) or not isinstance(result.get('candidates'), list)
            or result.get('next') is not None and not canonical_uuid(result['next'])):
        raise ValueError('独立更新器镜像保留视图与原请求不一致')
    result['protected'] = [image_record(item['role'], item, item.get('image_id')) for item in result['protected']]
    return result


def node_image_view(deployment: str, node: dict, after: str | None, *, protection_only: bool = False) -> dict:
    """以原独立更新令牌同步读取一页可删除范围或保护集合。
    @param deployment 当前部署。@param node 冻结的中央节点。@param after 上页操作 ID。
    @param protection_only 是否仅读取保护集。@return 已核对私有视图。
    """
    socket, headers, body = node_image_view_request(deployment, node, after, protection_only=protection_only)
    connection = UnixUpdateConnection(socket)
    try:
        connection.request('POST', IMAGE_RETENTION_PATH, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError('独立更新器镜像保留范围暂不可用')
        return decode_node_image_view(deployment, node, response.read(MANIFEST_LIMIT + 1))
    finally:
        connection.close()
