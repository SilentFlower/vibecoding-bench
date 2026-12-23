"""通过已认证 SSH Docker 通道安装同批节点私有执行组件。"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import secrets
import tarfile
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from docker import DockerClient
from docker.auth import encode_header, get_config_header, resolve_repository_name
from docker.constants import DEFAULT_DATA_CHUNK_SIZE
from docker.errors import DockerException, NotFound
from docker.models.images import Image
from docker.utils import parse_repository_tag, version_gte
from requests.exceptions import RequestException

from cluster_nodes import NodeConfiguration
from runtime_files import atomic_json, atomic_text, private_directory
from system_update_contract import safe_read, strict_json
from system_update_image_records import canonical_uuid, image_record, pinned_reference

logger = logging.getLogger(__name__)


class NodeImagePreparationError(ValueError):
    """携带可以公开的节点镜像准备失败阶段。"""


class _NodeRegistryPullError(NodeImagePreparationError):
    """节点从仓库按摘要拉取时的可降级传输错误，不含校验失配。"""


def _inspect_image(client: DockerClient, reference: str) -> Image:
    """读取镜像以及可用的平台清单。:param client: 当前Docker宿主。:param reference: 固定镜像引用。:return: 实际镜像记录。"""
    api = client.api
    if not version_gte(api.api_version, '1.48'):
        return client.images.get(reference)
    # SDK尚未暴露清单参数，沿其状态校验和镜像模型读取原Docker响应。
    with api._get(api._url('/images/{0}/json', reference), params={'manifests': 'true'}) as response:
        return client.images.prepare_model(api._result(response, True))


def _image_platform(attrs: dict) -> dict:
    """提取OCI平台。:param attrs: Docker镜像检查结果。:return: 系统、架构及实际变体。"""
    platform = {'os': attrs.get('Os'), 'architecture': attrs.get('Architecture')}
    if attrs.get('Variant'):
        platform['variant'] = attrs['Variant']
    return platform


def _has_image_configuration(attrs: dict) -> bool:
    """检查已读取的平台配置。:param attrs: Docker镜像检查结果。:return: 实际平台和根文件系统是否已知。"""
    return all(_image_platform(attrs).values()) and (attrs.get('RootFS') or {}).get('Type') == 'layers'


def _has_image_content(attrs: dict) -> bool:
    """判断选中平台的实际内容是否到达。:param attrs: Docker镜像检查结果。:return: 配置与平台内容是否完整。"""
    if not _has_image_configuration(attrs):
        return False
    manifests = attrs.get('Manifests')
    if manifests is None:
        # 经典镜像存储没有独立索引，检查返回的配置与层登记来自实际镜像。
        return True
    platform = _image_platform(attrs)
    return any(manifest.get('Available') is True
               and (manifest.get('ImageData') or {}).get('Platform') == platform
               for manifest in manifests)


def _pinned_image_reference(image: Image, reference: str) -> str | None:
    """从已安装镜像绑定仓库与实际 OCI 摘要。:param image: 中央镜像。:param reference: 原部署引用。:return: 受信摘要引用。"""
    repository, version = parse_repository_tag(reference)
    digest = (image.attrs.get('Descriptor') or {}).get('digest') or image.id
    if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        return None
    if '@' in reference and version != digest:
        return None
    pinned = f'{repository}@{digest}'
    return pinned if pinned in (image.attrs.get('RepoDigests') or ()) else None


def _signed_pinned_reference(reference: str, signed: dict | None) -> str | None:
    """从宿主已验签组件声明构造经典存储兼容的仓库摘要引用。

    :param reference: 目标组件镜像引用。
    :param signed: 宿主已验签的组件选择字典，可能为空。
    :return: 合法且同仓库的 `repo@sha256:...` 引用；不满足时返回 None。
    """
    if not isinstance(signed, dict) or signed.get('reference') != reference:
        return None
    digest = signed.get('registry_digest')
    if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        return None
    repository, version = parse_repository_tag(reference)
    if '@' in reference and version != digest:
        return None
    return f'{repository}@{digest}'


def _matches_image_configuration(image: Image, original: Image, expected: dict) -> bool:
    """核对相同平台、层及发布标签。:param image: 待检查镜像。:param original: 中央冻结镜像。:param expected: 发布标签。:return: 平台配置是否一致。"""
    attrs = image.attrs
    labels = (attrs.get('Config') or {}).get('Labels') or {}
    return (_image_platform(attrs) == _image_platform(original.attrs)
            and attrs.get('RootFS') == original.attrs.get('RootFS')
            and all(labels.get(key) == value for key, value in expected.items()))


def _pull_pinned_image(client: DockerClient, pinned: str, platform: dict, *, anonymous: bool = False) -> None:
    """补齐已固定摘要的制品。:param client: 目标Docker宿主。:param pinned: 固定仓库摘要。:param platform: 实际平台。:param anonymous: 禁止传递中央仓库凭据。:return: 无。"""
    api = client.api
    repository, digest = parse_repository_tag(pinned)
    registry, _ = resolve_repository_name(repository)
    auth = encode_header({}) if anonymous else get_config_header(api, registry)
    headers = {'X-Registry-Auth': auth} if auth else {}
    # 直接消费 Docker 进度流，保留客户端的传输超时。SDK 的 pull 固定取消该超时。
    with api._post(api._url('/images/create'), stream=True, headers=headers,
                   params={'fromImage': repository, 'tag': digest, 'platform': '/'.join(platform.values())}) as response:
        api._raise_for_status(response)
        for event in api._stream_helper(response, decode=True):
            if event.get('error') or event.get('errorDetail'):
                raise DockerException('固定摘要镜像拉取失败')


def _export_image(client: DockerClient, reference: str, platform: dict | None) -> Iterator[bytes]:
    """逐块导出指定平台。:param client: 中央镜像宿主。:param reference: 固定镜像引用。:param platform: 可选OCI平台。:return: 归档字节迭代器。"""
    api = client.api
    if platform is None or not version_gte(api.api_version, '1.48'):
        with closing(api.get_image(reference)) as source:
            yield from source
        return
    # 仅导出实际选中的平台，避免镜像索引中的其他制品影响节点导入。
    with api._get(api._url('/images/{0}/get', reference), stream=True,
                  params={'platform': json.dumps(platform)}) as response:
        yield from api._stream_raw_result(response, DEFAULT_DATA_CHUNK_SIZE, False)


def _load_image(client: DockerClient, source: Iterator[bytes], platform: dict) -> Iterator[dict]:
    """逐块导入指定平台。:param client: 节点Docker宿主。:param source: 中央归档流。:param platform: 已核对OCI平台。:return: 导入进度迭代器。"""
    api = client.api
    if not version_gte(api.api_version, '1.48'):
        yield from api.load_image(source, quiet=True)
        return
    with api._post(api._url('/images/load'), data=source, stream=True,
                   params={'quiet': True, 'platform': json.dumps(platform)}) as response:
        api._raise_for_status(response)
        yield from api._stream_helper(response, decode=True)


class _ArchiveReader(io.RawIOBase):
    """把 Docker SDK 字节迭代器接入流式 tar 读取，避免缓存完整镜像。"""

    def __init__(self, source) -> None:
        """保存来源。:param source: 字节迭代器。:return: None。"""
        super().__init__()
        self.source, self.iterator, self.pending = source, iter(source), memoryview(b'')

    def readable(self) -> bool:
        """声明只读流。:return: True。"""
        return True

    def readinto(self, buffer) -> int:
        """按目标缓冲区大小逐块读取。:param buffer: 目标缓冲区。:return: 实际字节数。"""
        while not self.pending:
            chunk = next(self.iterator, None)
            if chunk is None:
                return 0
            self.pending = memoryview(chunk)
        length = min(len(buffer), len(self.pending))
        buffer[:length] = self.pending[:length]
        self.pending = self.pending[length:]
        return length

    def close(self) -> None:
        """释放原镜像响应及读取器。:return: None。"""
        if not self.closed:
            self.source.close()
        super().close()


def image_config_digest(client, reference: str, platform: dict | None = None) -> str:
    """从镜像归档原始配置计算跨 Docker daemon 稳定的身份。

    :param client: 对应宿主 Docker SDK 客户端。
    :param reference: 固定批次标签或精确镜像 ID。
    :param platform: 可选实际运行平台。
    :return: 绑定 rootfs 和运行配置的 SHA256。
    """
    configurations, manifests = {}, []
    source = _ArchiveReader(_export_image(client, reference, platform))
    try:
        with tarfile.open(fileobj=source, mode='r|') as archive:
            for member in archive:
                if not member.isfile() or member.size > 4 * 1024 * 1024:
                    continue
                if member.name == 'manifest.json':
                    manifests = json.load(archive.extractfile(member))
                elif member.name.endswith('.json') or member.name.startswith('blobs/sha256/'):
                    raw = archive.extractfile(member).read()
                    try:
                        value = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(value, dict) and isinstance(value.get('rootfs'), dict) and 'architecture' in value:
                        configurations[member.name] = 'sha256:' + hashlib.sha256(raw).hexdigest()
        entries = [entry for entry in manifests if reference in (entry.get('RepoTags') or [])]
        if not entries and reference.startswith('sha256:') and len(manifests) == 1:
            entries = manifests
        if len(entries) != 1 or entries[0].get('Config') not in configurations:
            raise ValueError('节点镜像无法核对唯一的原始配置')
        return configurations[entries[0]['Config']]
    finally:
        source.close()


def node_container_name(deployment: str, node_key: str) -> str:
    """生成精确归属的私有控制容器名称。

    :param deployment: 部署身份。
    :param node_key: 节点身份。
    :return: 稳定名称。
    """
    return 'flower2api-node-' + hashlib.sha256((deployment + ':' + node_key).encode()).hexdigest()[:24]


def node_network_name(deployment: str, node_key: str) -> str:
    """生成固定节点的独立Docker网络名称。

    :param deployment: 已登记部署。
    :param node_key: 稳定节点身份。
    :return: 由组件安装和执行共同核对的网络名。
    """
    if not re.fullmatch('[a-z0-9][a-z0-9-]{0,35}', deployment) or not re.fullmatch('[a-f0-9]{32}', node_key):
        raise ValueError('节点网络归属无效')
    return 'flower2api-' + deployment + '-node-' + node_key[:12]


class NodeInstallationConfigurationError(ValueError):
    """节点安装所需的中央配置缺失，公开消息仅包含配置名。

    :param missing: 服务内部判定缺失的配置项名称。
    """

    def __init__(self, missing: list[str]) -> None:
        """构造可供管理员修复的固定提示。:param missing: 缺失配置名。:return: None。"""
        super().__init__('管理中心缺少节点安装配置：' + '、'.join(missing) + '；请按维护流程更新宿主部署模板并重建控制端')


def _pending_image_acquisition(base: Path, scope: dict, image: dict) -> tuple[str, bool] | None:
    """查找同一节点配置和镜像的未完成凭证。@param base 凭证目录。@param scope 节点身份。@param image 镜像来源。@return 原操作身份与镜像是否已存在。"""
    if base.is_symlink() or not base.is_dir():
        return None
    try:
        outcomes = strict_json(safe_read(base.parent / 'image-candidate-cleanup.json', private=True))['outcomes']
    except FileNotFoundError:
        outcomes = {}
    except (OSError, ValueError, KeyError):
        return None
    if not isinstance(outcomes, dict):
        return None

    role = image['role']
    fields = ('role', 'reference', 'release', 'revision', 'registry_digest', 'config_digest')
    with os.scandir(base) as entries:
        for entry in entries:
            identifier = entry.name
            if not canonical_uuid(identifier) or not entry.is_dir(follow_symlinks=False):
                continue
            # 回收器也会收口未确认写入的凭证，旧终态会跳过同一操作的后续写入。
            if outcomes.get(f'{identifier}:{role}') in ('removed', 'absent'):
                continue
            try:
                receipt = strict_json(safe_read(base / identifier / (role + '.json'), private=True))
                previous, existed = receipt['image'], receipt['existed']
                if (receipt['operation_id'] == identifier and all(receipt.get(key) == value for key, value in scope.items())
                        and isinstance(existed, bool) and isinstance(previous, dict) and previous.get('image_id') is None
                        and all(previous.get(key) == image[key] for key in fields)):
                    return identifier, existed
            except (OSError, ValueError, KeyError):
                continue
    return None


def track_node_image_writes(node, row: dict):
    """将独立同步的逐镜像写入记录保存在原节点私有维护目录。
    @param node 已认证节点。@param row 原配置及节点身份。@return 写前及完成记录回调。
    """
    default_operation_id = str(uuid.uuid4())
    active: dict[str, tuple[str, bool]] = {}
    scope = {'node_id': row['id'], 'node_key': row['node_key'],
        'node_revision': row['revision'], 'config_sha256': hashlib.sha256(row['config_json'].encode()).hexdigest()}

    def record(image, existed):
        base = node.private / 'maintenance' / 'image-acquisitions'
        role = image['role']
        if role not in active:
            pending = _pending_image_acquisition(base, scope, image) if image.get('image_id') is None else None
            active[role] = pending or (default_operation_id, existed)
        operation_id, initial_existed = active[role]
        # 上次导入超时后镜像可能已经落盘，保留首次写入前的回收依据。
        effective_existed = False if initial_existed is False else existed
        directory = base / operation_id
        private_directory(directory)
        atomic_json(directory / (role + '.json'), {'operation_id': operation_id, **scope,
            'existed': effective_existed, 'image': image})

    return record


class NodeDeployment:
    """同批镜像的节点安装器，不持有或分发中央管理员口令。

    :param service: 当前中央 ClusterService。
    :param deployment: 已验证部署身份。
    :param release: 控制镜像批次。
    :param control_image: 本机固定控制镜像引用。
    :param account_image: 本机固定账号镜像引用。
    """

    def __init__(self, service, deployment: str, release: str, control_image: str, account_image: str, *, account_release: str | None = None) -> None:
        """保存当前平台的固定交付引用。

        :param service: 节点服务。
        :param deployment: 部署身份。
        :param release: 批次。
        :param control_image: 控制镜像。
        :param account_image: 账号镜像。
        :return: None。
        """
        missing = [name for name, value in (('V3_DEPLOYMENT_ID', deployment), ('V3_RELEASE', release),
            ('V3_CONTROL_IMAGE', control_image), ('V3_ACCOUNT_IMAGE', account_image)) if not value]
        if missing:
            raise NodeInstallationConfigurationError(missing)
        if not re.fullmatch('[a-z0-9][a-z0-9-]{0,35}', deployment):
            raise ValueError('节点安装需要完整的当前平台镜像配置')
        self.service, self.deployment, self.release = service, deployment, release
        self.control_image, self.account_image = control_image, account_image
        self.account_release = account_release

    def prefetch_images(self, node, *, record=None, selection: dict | None = None, progress=None) -> tuple[str, Image, Image]:
        """核对并预取同批镜像。
        @param node 已由节点作业核对的连接。@param record 持久的逐角色意图和结果回调。
        @param selection 固定宿主传入的签名组件选择。@param progress 可选逐角色进度回调。@return 账号批次及实际镜像。
        """
        account_release = self.account_release or os.environ.get('V3_ACCOUNT_RELEASE') or self.release
        # 导入解包可能超过日常控制请求期限，使用独立客户端；同节点双角色串行拉取避免共享 SSH 隧道重连互杀。
        transfer = DockerClient(base_url='unix://' + str(node.docker_socket()), version='auto', timeout=600)
        try:
            pid = node.tunnel_pid('docker')

            def reconnect() -> DockerClient:
                nonlocal transfer, pid
                transfer.close()
                node.invalidate_tunnel('docker', pid=pid)
                path = node.docker_socket()
                pid = node.tunnel_pid('docker')
                transfer = DockerClient(base_url='unix://' + str(path), version='auto', timeout=600)
                return transfer

            options = {'record': record, 'signed': (selection or {}).get('control')} if record is not None else {}
            if progress is not None:
                options['progress'] = progress
            control = self._ensure_image(transfer, self.control_image, 'control', self.release, reconnect=reconnect, **options)
            if record is not None:
                options['signed'] = (selection or {}).get('account')
            account = self._ensure_image(transfer, self.account_image, 'account', account_release, reconnect=reconnect, **options)
            return account_release, control, account
        finally:
            transfer.close()

    def prepare(self, node_id: int, revision: int, *, prefetched: tuple[str, Image, Image] | None = None,
                allow_running_accounts: bool = False) -> dict:
        """检查平台后流式交付镜像并创建私有控制容器。

        :param node_id: 管理员指定的节点。
        :param revision: 请求发起时节点版本。
        :param prefetched: 同一节点作业之前核验的镜像。
        :param allow_running_accounts: 热换 node-control 时允许 API 账号容器保持运行。
        :return: 本次安装回执。
        """
        row = self.service.store.get(node_id)
        if row['kind'] != 'ssh' or row['revision'] != revision:
            raise ValueError('节点配置已变化或当前不接受安装')
        node = self.service.connection(node_id)
        config = NodeConfiguration.model_validate(json.loads(row['config_json']))
        node.observe()
        node.bootstrap(self.deployment)
        account_release, control, account = prefetched or self.prefetch_images(node, record=track_node_image_writes(node, row))
        # 首次创建容器可能超过日常查询期限；安装使用独立客户端，不延长共享控制请求。
        remote = DockerClient(base_url='unix://' + str(node.docker_socket()), version='auto', timeout=120)
        try:
            if remote.images.get(self.account_image).id != account.id:
                raise ValueError('节点账号镜像在准备后发生变化')
            return self._prepare_control(
                remote, node, row, config, account_release, control,
                allow_running_accounts=allow_running_accounts,
            )
        finally:
            remote.close()

    def _prepare_control(self, remote, node, row: dict, config: NodeConfiguration, account_release: str, control, *,
                         allow_running_accounts: bool = False) -> dict:
        labels = {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
            'vibebench.cluster-node': row['node_key']}
        network_name = node_network_name(self.deployment, row['node_key'])
        try:
            network = remote.networks.get(network_name)
            if any(network.attrs.get('Labels', {}).get(key) != value for key, value in labels.items()):
                raise ValueError('节点 Docker 网络已存在其他归属')
        except NotFound:
            network = remote.networks.create(network_name, driver='bridge', labels=labels, check_duplicate=True)
        name = node_container_name(self.deployment, row['node_key'])
        expected = {**labels, 'vibebench.role': 'node-control', 'vibebench.release': self.release}
        try:
            container = remote.containers.get(name)
        except NotFound:
            container = None
        if container is not None and container.labels.get('vibebench.release') != self.release:
            container.reload()
            if any(container.labels.get(key) != value for key,value in {**labels,'vibebench.role':'node-control'}.items()):
                raise ValueError('原节点控制容器归属不一致')
            mounts=[item for item in container.attrs.get('Mounts',[]) if item.get('Destination')=='/data']
            if len(mounts)!=1 or mounts[0].get('Source')!=config.data_root or mounts[0].get('RW') is not True:
                raise ValueError('原节点控制容器数据挂载不一致')
            running=remote.containers.list(filters={'label':[key+'='+value for key,value in labels.items()]})
            programs=remote.containers.list(filters={'label':['vibebench.project-verifier=native',
                'vibebench.node-key='+row['node_key']]})
            if container.status=='running' or programs or (not allow_running_accounts and running):
                raise ValueError('节点升级需要先排空并停止本Node全部角色，请按集群升级操作单执行')
            # 管理员明确准备新批次时只替换已停止的控制实例；HOME及账号角色由原生命周期核验和重建。
            container.remove()
            container=None
        if container is None:
            token_path = node.private / 'execution-token'
            if not token_path.exists():
                atomic_text(token_path, secrets.token_hex(32))
            token = safe_read(token_path, 128, private=True).decode()
            if not re.fullmatch('[a-f0-9]{64}', token):
                raise ValueError('节点执行身份文件格式无效')
            environment = {key: os.environ[key] for key in (
                'V3_MAX_ACTIVE_ACCOUNTS', 'V3_ACCOUNT_CPUS', 'V3_ACCOUNT_CLI_CPUS', 'V3_ACCOUNT_SENDER_CPUS',
                'V3_ACCOUNT_NETWORK_CPUS', 'V3_ACCOUNT_MEMORY', 'V3_ACCOUNT_SWAP', 'V3_NATIVE_SENDER_MEMORY',
                'V3_NATIVE_CRIU', 'V3_TUI_MAX_CLI_PROCESSES', 'PER_ACCOUNT_CONCURRENCY') if key in os.environ}
            environment.update(V3_ROLE='node-control', V3_NODE_KEY=row['node_key'], V3_DEPLOYMENT_ID=self.deployment,
                V3_RELEASE=self.release, V3_ACCOUNT_RELEASE=account_release, V3_ACCOUNT_IMAGE=self.account_image,
                V3_NETWORK=network_name, V3_INTERNAL_TOKEN=token, BENCH_DATA='/data',
                HOST_BENCH_DATA=config.data_root, V3_UPDATE_GATE_DIR='/data/system-update-gate')
            # 节点控制容器位于独立桥接 netns，显式开启黑洞探测以防跨机转发遇低 MTU 冻结。
            container = remote.containers.run(self.control_image, name=name, detach=True, environment=environment,
                labels=expected, network=network.name, restart_policy={'Name': 'unless-stopped'},
                # 主动启用 PLPMTUD（2）并关闭空闲慢启动重置（0），避免跨机低 MTU 黑洞与停顿后窗口塌缩。
                sysctls={'net.ipv4.tcp_mtu_probing': '2', 'net.ipv4.tcp_slow_start_after_idle': '0'},
                volumes={config.data_root: {'bind': '/data', 'mode': 'rw'},
                    '/var/run/docker.sock': {'bind': '/var/run/docker.sock', 'mode': 'rw'}})
        container.reload()
        if any(container.labels.get(key) != value for key, value in expected.items()):
            raise ValueError('节点控制容器归属或发布身份不一致')
        if container.attrs.get('Image') != control.attrs['Id']:
            actual = remote.images.get(container.attrs['Image'])
            if image_config_digest(remote, actual.id) != image_config_digest(remote, self.control_image):
                raise ValueError('节点控制容器使用了不同的镜像内容')
        mounts = container.attrs.get('Mounts') or []
        data_mounts = [mount for mount in mounts if mount.get('Destination') == '/data']
        if len(data_mounts) != 1 or data_mounts[0].get('Source') != config.data_root or data_mounts[0].get('RW') is not True:
            raise ValueError('节点控制容器数据挂载不一致')
        if container.status != 'running':
            container.start()
            container.reload()
        if container.status != 'running':
            raise ValueError('节点控制容器未就绪')
        deadline = time.monotonic() + 10
        while True:
            try:
                health = node.agent_health(name)
                break
            except ValueError:
                if time.monotonic() >= deadline:
                    raise ValueError('节点控制进程未就绪，请核对安装目录与维护记录') from None
                time.sleep(0.2)
        expected_health = {'protocol': 1, 'node_key': row['node_key'], 'deployment': self.deployment,
                'release': self.release, 'state': 'ready'}
        if not isinstance(health, dict) or any(health.get(key) != value for key, value in expected_health.items()):
            raise ValueError('节点控制进程的部署、发布或协议不一致')
        return {'node_id': row['id'], 'node_key': row['node_key'], 'revision': row['revision'],
            'container_name': name, 'container_id': container.id, 'protocol': 1, 'release': self.release,
            'state': 'prepared', 'account_reference': self.account_image, 'account_release': account_release,
            'account_image_id': remote.images.get(self.account_image).attrs['Id']}

    def _ensure_image(self, remote: DockerClient, reference: str, role: str, release: str, *,
                      record=None, signed: dict | None = None, reconnect=None, progress=None) -> Image:
        """补齐并核验节点目标镜像（有受信仓库摘要时优先增量拉取，传输失败再降级 SSH 流式导入）。
        @param remote 节点 Docker。@param reference 固定镜像。@param role 角色。@param release 批次。
        @param record 持久写入证据。@param signed 已核对的签名组件。
        @param reconnect 重建节点 Docker 通道的回调。@param progress 可选阶段进度回调。@return 可用于安装的远端镜像。
        """
        local = self.service.local_client
        component = '控制' if role == 'control' else '账号'
        started = time.monotonic()

        def emit(phase: str, strategy: str, **extra) -> None:
            if progress is not None:
                progress({'role': role, 'phase': phase, 'strategy': strategy, **extra})

        try:
            original = _inspect_image(local, reference)
        except (DockerException, RequestException) as error:
            raise NodeImagePreparationError(f'读取中央{component}镜像失败') from error
        expected = {'vibebench.product': 'v3', 'vibebench.role': role, 'vibebench.release': release}
        labels = (original.attrs.get('Config') or {}).get('Labels') or {}
        if not _has_image_configuration(original.attrs) or any(labels.get(key) != value for key, value in expected.items()):
            raise NodeImagePreparationError(f'中央{component}镜像的平台或发布身份无效')
        can_export = _has_image_content(original.attrs)
        # 经典 Docker 存储下本地 RepoDigests 与配置摘要口径不同，允许复用宿主已验签的 registry_digest 提高增量拉取命中率。
        pinned = _pinned_image_reference(original, reference) or _signed_pinned_reference(reference, signed)
        platform = _image_platform(original.attrs)
        try:
            image = _inspect_image(remote, reference)
        except NotFound:
            image = None
        except (DockerException, RequestException) as error:
            raise NodeImagePreparationError(f'读取节点{component}镜像失败') from error

        acquisition = None
        existed = False

        def observed(found: Image, strategy: str) -> Image:
            if acquisition is not None:
                record({**acquisition, 'image_id': found.id}, existed)
            emit('ready', strategy, duration_ms=int((time.monotonic() - started) * 1000))
            return found

        if image is None or not _has_image_content(image.attrs):
            # 索引可以与中央同ID但缺失真实配置或层；归属不明的同名引用仍需核对。
            if image is not None and image.id != original.id:
                raise NodeImagePreparationError(f'节点{component}镜像的同名引用归属待核对')
            if record is not None:
                acquisition = self._write_source(original, reference, release, role, platform, signed)
                if acquisition is not None:
                    existed = image is not None
                    if not existed:
                        try:
                            _inspect_image(remote, pinned_reference(acquisition))
                        except NotFound:
                            pass
                        else:
                            existed = True
                    record(acquisition, existed)

            used_fallback = False
            if pinned:
                # 优先让节点按签名摘要从仓库增量拉取（自动复用未变更的 1.15GB 项目库等基础层），仅传输失败时降级 SSH 导入。
                emit('pulling', 'registry')
                try:
                    pulled = self._pull_on_node(remote, reference, pinned, original, expected, component)
                    return observed(pulled, 'registry')
                except _NodeRegistryPullError as pull_error:
                    logger.warning('节点按摘要增量拉取失败，准备降级传输 component=%s role=%s can_export=%s error_type=%s cause_type=%s',
                        component, role, can_export, type(pull_error).__name__,
                        type(pull_error.__cause__).__name__ if pull_error.__cause__ else None)
                    if not can_export:
                        try:
                            _pull_pinned_image(local, pinned, platform)
                            repaired = _inspect_image(local, reference)
                        except (DockerException, RequestException):
                            repaired = None
                        if repaired is not None:
                            if repaired.id != original.id or not _matches_image_configuration(repaired, original, expected):
                                raise NodeImagePreparationError(f'中央{component}镜像在补齐期间发生变化')
                            can_export = _has_image_content(repaired.attrs)
                    if not can_export:
                        raise NodeImagePreparationError(
                            f'节点{component}镜像按摘要拉取失败，且中央镜像缺少可导出内容') from pull_error.__cause__
                    used_fallback = True
                    emit('fallback_ssh', 'ssh_fallback')
                    if reconnect is not None and isinstance(pull_error.__cause__, RequestException):
                        try:
                            remote = reconnect()
                        except (DockerException, RequestException, ValueError, OSError) as reconnect_error:
                            raise NodeImagePreparationError(
                                f'节点{component}镜像按摘要拉取失败，重建通道后无法降级传输') from reconnect_error
            else:
                if not can_export:
                    raise NodeImagePreparationError(f'中央{component}镜像缺少可导出内容与受信仓库摘要')
                emit('pulling', 'ssh')

            try:
                with closing(_export_image(local, reference, platform)) as source:
                    for item in _load_image(remote, source, platform):
                        if item.get('error') or item.get('errorDetail'):
                            raise NodeImagePreparationError(f'节点{component}镜像导入失败')
            except (NodeImagePreparationError, DockerException, RequestException) as error:
                logger.warning('节点镜像传输或导入失败 component=%s role=%s has_pinned=%s fallback=%s error_type=%s cause_type=%s',
                    component, role, bool(pinned), used_fallback, type(error).__name__,
                    type(error.__cause__).__name__ if error.__cause__ else None)
                if used_fallback:
                    raise NodeImagePreparationError(
                        f'节点{component}镜像按摘要拉取失败，降级传输也失败') from (error.__cause__ or error)
                if isinstance(error, NodeImagePreparationError):
                    raise
                raise NodeImagePreparationError(f'节点{component}镜像传输或导入失败') from error
            try:
                image = _inspect_image(remote, reference)
            except (DockerException, RequestException) as error:
                raise NodeImagePreparationError(f'节点{component}镜像导入后无法复核') from error
            if not _has_image_content(image.attrs):
                raise NodeImagePreparationError(f'节点{component}镜像导入后内容仍不完整')
            strategy = 'ssh_fallback' if used_fallback else 'ssh'
        else:
            strategy = 'cached'

        if not _matches_image_configuration(image, original, expected):
            raise NodeImagePreparationError(f'节点存在不同内容的同名{component}镜像，请核对节点制品')
        if original.id != image.id:
            if not can_export:
                if pinned and pinned in (image.attrs.get('RepoDigests') or ()):
                    return observed(image, strategy)
                raise NodeImagePreparationError(f'中央{component}镜像无法导出配置，节点同名镜像归属待核对')
            try:
                same_configuration = image_config_digest(local, reference, platform) == image_config_digest(remote, reference, platform)
            except (DockerException, RequestException, ValueError, tarfile.TarError) as error:
                raise NodeImagePreparationError(f'节点{component}镜像无法核对原始配置') from error
            if not same_configuration:
                raise NodeImagePreparationError(f'节点存在不同内容的同名{component}镜像，请核对节点制品')
        return observed(image, strategy)

    def _write_source(self, original, reference, release, role, platform, signed):
        if signed is not None:
            proof = image_record(role, signed)
            if (proof['reference'] != reference or proof['release'] != release
                    or (original.attrs['Config'].get('Labels') or {}).get('vibebench.parent-revision') != proof['revision']):
                raise NodeImagePreparationError('节点预取的实际来源与冻结发行不符')
            return proof
        repository = reference.rsplit(':', 1)[0] + '@'
        digests = [digest.removeprefix(repository) for digest in original.attrs.get('RepoDigests') or ()
            if digest.startswith(repository)]
        labels = original.attrs['Config'].get('Labels') or {}
        if len(digests) != 1 or 'vibebench.parent-revision' not in labels:
            # 旧离线安装仍可同步，缺可信仓库摘要的制品只参与原换批缓存保护。
            return None
        try:
            config_digest = (image_config_digest(self.service.local_client, reference, platform)
                if original.attrs.get('Descriptor') else original.id)
            return image_record(role, {'reference': reference, 'release': release, 'revision': labels['vibebench.parent-revision'],
                'registry_digest': digests[0], 'config_digest': config_digest})
        except (ValueError, DockerException, RequestException, tarfile.TarError):
            return None

    def _pull_on_node(self, remote: DockerClient, reference: str, pinned: str, original: Image,
                      expected: dict, component: str, *, failure_message: str | None = None) -> Image:
        """补齐节点镜像。:param remote: 节点Docker宿主。:param reference: 冻结标签。:param pinned: 冻结仓库摘要。
        :param original: 中央镜像。:param expected: 发布标签。:param component: 组件名称。
        :param failure_message: 传输后补齐失败的公开消息。:return: 已验证节点镜像。
        """
        try:
            _pull_pinned_image(remote, pinned, _image_platform(original.attrs), anonymous=True)
        except (DockerException, RequestException) as error:
            # 仅网络/仓库拉取传输异常允许上层降级 SSH 导出；后续内容和归属核验失配必须直接拒绝。
            raise _NodeRegistryPullError(failure_message or f'节点{component}镜像按摘要拉取失败') from error
        try:
            pulled = _inspect_image(remote, pinned)
            if (pinned not in (pulled.attrs.get('RepoDigests') or ()) or not _has_image_content(pulled.attrs)
                    or not _matches_image_configuration(pulled, original, expected)):
                raise NodeImagePreparationError(f'节点{component}镜像按摘要拉取后未通过核验')
            try:
                current = _inspect_image(remote, reference)
            except NotFound:
                current = None
            if current is not None and current.id not in (original.id, pulled.id):
                raise NodeImagePreparationError(f'节点{component}镜像的同名引用归属待核对')
            if reference != pinned:
                repository, tag = parse_repository_tag(reference)
                if not pulled.tag(repository, tag):
                    raise NodeImagePreparationError(f'节点{component}镜像无法绑定目标标签')
            image = _inspect_image(remote, reference)
        except (DockerException, RequestException) as error:
            raise NodeImagePreparationError(failure_message or f'节点{component}镜像按摘要拉取后复核失败') from error
        if (image.id != pulled.id or not _has_image_content(image.attrs)
                or not _matches_image_configuration(image, original, expected)):
            raise NodeImagePreparationError(f'节点{component}镜像补齐后内容或归属发生变化')
        return image
