#!/usr/bin/env python3
"""使用独立 Docker 部署、合成签名和真实私有管理桥验证平台更新。"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime
from http.client import HTTPConnection
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from source_layout import source_path
from urllib.error import HTTPError

import docker
import requests
import system_update_host

from install_system_updater import finalize_installation, prepare_installation
from manage import REPO, _image_config_digest
from runtime_files import atomic_json, atomic_text
from build_tui_kernel import HOST as TUI_KERNEL_HOST_MODULES, build as build_tui_kernel
from package_tui_kernel import package_kernel
from system_release import create_index, create_release, migration_registries, sign_file
from system_update_contract import safe_read, strict_json
from system_update_gate import read_gate
from system_update_host import HostDeployment
from system_updater import SystemUpdater, UpdateHTTPHandler, UpdateServer
from tui_kernel_catalog import ABI as TUI_KERNEL_ABI
from tui_kernel_update import KERNEL_LABEL, image_kernel_identity
from verify_forwarding import certificates
from verify_database_compatibility import verify as verify_database_compatibility
from upgrade_system_updater import upgrade


def wait_for(read, description: str, timeout: int = 240):
    """等待真实事实满足条件。:param read: 有界读取。:param description: 超时原因。:param timeout: 秒。@return 事实。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = read()
            if result:
                return result
        except (requests.RequestException, OSError, ValueError, KeyError):
            pass
        time.sleep(0.3)
    raise AssertionError(description)


def clean_fixture_deployment(client, deployment: str) -> None:
    """回收本次隔离部署，先停止创建节点角色的控制器。

    :param client: 本次隔离验证使用的 Docker 客户端。
    :param deployment: 验收生成的随机部署身份。
    :return: None。
    """
    if not re.fullmatch(r'verify-update-[0-9a-f]{10}', deployment):
        raise ValueError('只能回收系统更新的隔离验证部署')
    labels = ['vibebench.product=v3', 'vibebench.deployment=' + deployment]
    for container in client.containers.list(all=True, filters={'label': [*labels, 'vibebench.role=orchestrator']}):
        container.remove(force=True)
    for container in client.containers.list(all=True, filters={'label': [*labels, 'vibebench.role=node-control']}):
        container.remove(force=True)
    for container in client.containers.list(all=True, filters={'label': labels}):
        container.remove(force=True)
    for network in client.networks.list(filters={'label': 'vibebench.deployment=' + deployment}):
        network.remove()


def verify_retention(output: Path) -> dict:
    """用真实 Docker 引用定向验证保留集合和最后一个 tag 的删除行为。

    :param output: 独立脱敏证据目录。
    :return: 实际回收结果。
    """
    output.mkdir(parents=True, exist_ok=True)
    client, references, pin = docker.from_env(), [], None
    installations = []
    counter = int(uuid.uuid4().hex[:12], 16)
    with tempfile.TemporaryDirectory(prefix='v3-update-retention-') as temporary:
        root = Path(temporary)
        try:
            # 带一个实际层，避免经典存储拒绝仅含配置的 scratch 导出。
            (root / 'payload').write_bytes(os.urandom(64 * 1024))
            revision = 'a' * 40
            for index in range(6):
                release, selection = f'ci-{counter + index}-1', {}
                for role in ('control', 'account'):
                    reference = f'ghcr.io/silentflower/vibebench-v3-{role}:v3-{release}'
                    references.append(reference)
                    (root / 'Dockerfile').write_text('FROM scratch\nCOPY payload /payload\n'
                        f'LABEL vibebench.product="v3" vibebench.role="{role}" vibebench.release="{release}" '
                        f'vibebench.parent-revision="{revision}" vibebench.verification="retention"\n')
                    subprocess.run(['docker', 'build', '-t', reference, str(root)], check=True, capture_output=True)
                    image = client.images.get(reference)
                    selection[role] = {'reference': reference, 'release': release, 'registry_digest': image.id,
                        'config_digest': _image_config_digest(reference), 'revision': revision}
                installations.append({'selection': selection})
            current, history = installations[3], list(reversed(installations[:3]))
            old = installations[0]['selection']['control']['reference']
            pin = client.containers.create(old, ['/synthetic-never-start'], network_mode='none',
                labels={'vibebench.verification': 'system-update-retention'})
            host = HostDeployment({'state_root': str(root / 'updates'), 'data_root': str(root), 'env_file': str(root / 'v3.env'),
                'deployment': 'system-retention-fixture'})
            retired = [{**entry, 'role': role} for role, entry in installations[4]['selection'].items()]
            prepared = [{**entry, 'role': role} for role, entry in installations[5]['selection'].items()]
            prepared_references = {item['reference'] for item in prepared}
            first = host.cleanup(current, history, [], candidates=retired + prepared,
                live_protection=lambda: nullcontext(prepared_references))
            assert all(item['reference'] in first['removed'] for item in retired), first
            assert prepared_references <= set(first['retained']), first
            assert old in first['retained'], first
            assert installations[0]['selection']['account']['reference'] in first['removed'], first
            pin.remove()
            pin = None
            second = host.cleanup(current, history, [])
            assert old in second['removed'], second
            for installation in [current, *history[:2], installations[5]]:
                for entry in installation['selection'].values():
                    client.images.get(entry['reference'])
            report = {'passed': True, 'scene': '真实容器引用保护、当前及最近两组历史、最新准备保护及废弃候选回收',
                'with_container_reference': first, 'after_container_removed': second, 'real_model_calls': 0}
            atomic_json(output / 'results.json', report)
            return report
        finally:
            if pin is not None:
                pin.remove()
            for reference in references:
                try:
                    client.images.remove(reference)
                except docker.errors.ImageNotFound:
                    pass
            client.close()


def worker(policy_path: Path, fault: str | None, *, fixed_host: bool = False) -> None:
    """在独立进程执行正式状态机，以明确测试入口注入一次故障。

    :param policy_path: 仅本次隔离策略。
    :param fault: health 或 switched-crash。
    :param fixed_host: 首升按隔离安装根加载宿主固定副本。
    :return: 运行至进程停止。
    """
    policy = strict_json(safe_read(policy_path, private=True))
    root = Path(policy['state_root'])
    descriptor = os.open(root / 'service.lock', os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    host_module = system_update_host
    if fixed_host:
        spec = spec_from_file_location('fixture_installed_host', root / 'source/deploy/v3/system_update_host.py')
        host_module = module_from_spec(spec)
        sys.modules[spec.name] = host_module
        spec.loader.exec_module(host_module)
    def diagnostic_docker(*arguments, timeout=120):
        """保留隔离 Docker 失败事实。:param arguments: 固定参数。:param timeout: 秒。@return 标准输出。"""
        result = subprocess.run(['docker', *arguments], capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            atomic_json(root / 'worker-error.json', {'arguments': list(arguments), 'returncode': result.returncode,
                'stderr': result.stderr[-16000:], 'stdout': '' if arguments[0] == 'inspect' else result.stdout[-16000:]})
            raise RuntimeError('隔离 Docker 部署动作失败')
        return result.stdout
    host_module.docker = diagnostic_docker
    class FaultHost(host_module.HostDeployment):
        """正式宿主动作之后注入故障，保留真实持久现场。"""

        def drained(self, operation):
            """保留隔离排空阻塞事实。:param operation: 本次操作。@return 排空证明。"""
            evidence = super().drained(operation)
            if not evidence['ready']:
                atomic_json(root / 'worker-error.json', {'phase': 'drained', 'evidence': evidence})
            return evidence

        def request(self, service, path, body=None, timeout=15, *, on_status=None):
            """保留隔离夹具的 HTTP 失败证据。:param service: 服务。:param path: 路径。:param body: 载荷。:param timeout: 秒。@return 实际响应。"""
            try:
                return super().request(service, path, body, timeout, on_status=on_status)
            except HTTPError as error:
                detail = error.read(4096)
                logs = {}
                for role, container in self.controls(require_both=False).items():
                    captured = subprocess.run(['docker', 'logs', '--tail', '80', container['Id']], capture_output=True, timeout=10)
                    logs[role] = (captured.stdout + captured.stderr).decode(errors='replace')[-16000:]
                atomic_json(root / 'worker-error.json', {'service': service, 'path': path, 'status': error.code,
                    'detail': detail.decode(errors='replace'), 'traceback': traceback.format_exc()[-6000:], 'logs': logs})
                replay = HTTPError(error.filename, error.code, error.msg, error.headers, io.BytesIO(detail))
                error.close()
                raise replay from error

        def switch(self, operation, selected) -> None:
            """实际切换后模拟进程掉电。:param operation: 原操作。:param selected: 候选。@return None。"""
            try:
                super().switch(operation, selected)
            except Exception:
                atomic_json(root / 'switch-error.json', {'traceback': traceback.format_exc()})
                raise
            if fault == 'switched-crash':
                os._exit(92)

        def restore(self, operation, save) -> None:
            """保留恢复失败现场。:param operation: 原操作。:param save: 持久回调。@return None。"""
            try:
                super().restore(operation, save)
            except Exception:
                atomic_json(root / 'restore-error.json', {'traceback': traceback.format_exc()})
                raise

        def migrate_databases(self, operation, plan, save) -> None:
            """真实迁移后注入进程掉电。:param operation: 操作。:param plan: 计划。:param save: 持久回调。@return None。"""
            if fault == 'first-database-crash':
                first = {'databases': {'bench': plan['databases']['bench']}}
                super().migrate_databases(operation, first, save)
                os._exit(93)
            super().migrate_databases(operation, plan, save)

        def health(self, operation, selected, *, restoring=False) -> None:
            """真实验收后注入候选失败。:param operation: 原操作。:param selected: 候选。:param restoring: 恢复。@return None。"""
            super().health(operation, selected, restoring=restoring)
            if fault == 'health' and not restoring:
                raise ValueError('隔离夹具候选验收故障')
            if fault == 'restoring-crash':
                if restoring:
                    os._exit(94)
                raise ValueError('隔离夹具候选验收故障')

        def update_environments(self, operation, selected, save) -> None:
            """真实重建后移除一个空闲角色，模拟账号重建的部分失败。

            :param operation: 本次操作。
            :param selected: 候选。
            :param save: 持久回调。
            :return: None。
            """
            super().update_environments(operation, selected, save)
            if fault == 'partial-account':
                client = docker.from_env()
                try:
                    for row in operation['before']['environments']:
                        if row['environment_id'] not in operation.get('environment_intents', {}):
                            continue
                        containers = client.containers.list(filters={'label': ['vibebench.deployment=' + policy['deployment'],
                            'vibebench.environment=' + row['environment_id'], 'vibebench.role=account']})
                        assert len(containers) == 1
                        containers[0].remove(force=True)
                        raise ValueError('隔离夹具账号部分角色故障')
                finally:
                    client.close()

        def supports_local_rollout(self, original, selected) -> bool:
            """兼容路径另行验收部分重建故障恢复。@param original 原版。@param selected 目标。@return 后台更新能力。"""
            return fault != 'partial-account' and super().supports_local_rollout(original, selected)

        def rollout_environment(self, operation, item) -> dict:
            """隔离场景在账号 RPC 前注入延迟和一次超时。@param operation 原切换。@param item 本机账号。@return 实际回执。"""
            if fault == 'rolling-accounts':
                if item['name'] == 'synthetic-running':
                    atomic_json(root / 'rollout-delayed.json', {'environment_id': item['environment_id']})
                    wait_for(lambda: (root / 'rollout-continue').exists(), '慢账号未收到测试放行', timeout=30)
                if item['name'] == 'synthetic-second' and not (root / 'rollout-second-failed').exists():
                    (root / 'rollout-second-failed').touch()
                    raise TimeoutError('隔离夹具单账号更新超时')
            return super().rollout_environment(operation, item)
    engine = SystemUpdater(policy, FaultHost(policy))
    path = root / 'socket/updater.sock'
    path.unlink(missing_ok=True)
    server = UpdateServer(str(path), UpdateHTTPHandler)
    path.chmod(0o600)
    server.token = safe_read(root / 'socket/token', 128, private=True).decode().strip()
    server.engine = engine
    engine.resume()
    server.serve_forever(poll_interval=0.2)


def verify(output: Path, gateway_binary: Path, sender_binary: Path, migration_manifest: Path | None = None,
           native_root: Path | None = None, control_base: str | None = None,
           account_base: str | None = None, fast_transition: bool = False, *,
           native_history_control: str | None = None, native_history_account: str | None = None,
           native_history_source: Path | None = None, native_transition_only: bool = False,
           tui_install_inputs: tuple[Path, Path] | None = None, tui_install_chain: bool = False,
           tui_install_reuse_account: bool = False) -> dict:
    """运行实际底座、控制复用、账号重建、回退及进程恢复并清理专属资源。

    :param output: 脱敏证据目录。
    :param gateway_binary: 启用v3-verification且匹配测试底座glibc的网关。
    :param sender_binary: 启用v3-verification且匹配测试底座glibc的发送器。
    :param migration_manifest: 可选真实迁移候选镜像清单，开启 v1→v2 接入验收。
    :param native_root: 启用双版到单版演练，并提供目标 293-a 制品根目录。
    :param control_base: 已准备的隔离控制底座。
    :param account_base: 已准备的隔离账号底座。
    :param fast_transition: 追加快速关断和独立节点的真实隔离场景。
    :param native_history_control: 已验证的双版历史控制镜像。
    :param native_history_account: 含原历史 sender 和双版执行体的账号镜像。
    :param native_history_source: 历史镜像所用的可信源码检出，用于签名源版本数据合同。
    :param native_transition_only: 只执行双版到 293 的真实安装、回退和公开请求。
    :param tui_install_inputs: v1.51.0 隔离二进制目录和固定 CLI 卷。
    :param tui_install_chain: 在第二次安装后才回填 v1.51.0 的原工具。
    :param tui_install_reuse_account: 第二次只更换控制组件，验证原账号镜像复用。
    :return: 场景结果。
    """
    if tui_install_inputs:
        if native_root or migration_manifest or not control_base or not account_base:
            raise ValueError('V2 首升演练需要明确的 v1.51.0 双镜像底座')
        fast_transition = True
    if fast_transition and (os.geteuid() != 0 or not shutil.which('sshd') or not shutil.which('ssh-keygen')):
        raise RuntimeError('隔离快速换版验收需要本机 sshd、ssh-keygen 和 Docker 节点启动权限')
    if native_transition_only and (not native_root or migration_manifest or fast_transition):
        raise ValueError('内核定向演练需要 --native-runtime-root；数据库迁移和快速换版使用完整演练入口')
    if native_root:
        # 双版历史演练拥有独立辅助依赖，普通更新与宿主执行器只加载本入口自身的验证设施。
        from verify_native_transition import verify_ledgers, verify_stage as verify_native_stage
    if (native_history_control or native_history_account or native_history_source) and not native_root:
        raise ValueError('历史双版镜像需要与 --native-runtime-root 一同使用')
    if native_root and migration_manifest:
        # 数据库历史底座可能早于双版内核；两条验收分别从各自真实的历史镜像开始。
        platform = verify(output, gateway_binary, sender_binary, migration_manifest,
            control_base=control_base, account_base=account_base, fast_transition=fast_transition)
        target = strict_json(migration_manifest.read_bytes())['images']
        native = verify(output / 'native-transition', gateway_binary, sender_binary, native_root=native_root,
            control_base=target['control']['reference'], account_base=target['account']['reference'],
            native_history_control=native_history_control or control_base, native_history_account=native_history_account or account_base,
            native_history_source=native_history_source, native_transition_only=True)
        platform['scenes'].extend(native['scenes'])
        atomic_json(output / 'results.json', platform)
        return platform
    output.mkdir(parents=True, exist_ok=True)
    historical_base = 'v3-verify-native-warm-20261112' if migration_manifest else 'v3-verify-kernel-online-final'
    control_base = control_base or f'vibebench-v3-control:{historical_base}'
    account_base = account_base or f'vibebench-v3-account:{historical_base}'
    identifier = uuid.uuid4().hex[:10]
    deployment = 'verify-update-' + identifier
    client = docker.from_env()
    session = requests.Session()
    session.trust_env = False
    results, references = [], []
    initial_index = 1 if native_transition_only or tui_install_inputs else 0
    initial_prefix = 'flower2api-' if initial_index else 'vibebench-v3-'
    child = None
    node_process = None
    history_revision = None
    continuation_source = None
    with tempfile.TemporaryDirectory(prefix='v3-update-', dir='/tmp') as temporary:
        root = Path(temporary)
        data, update_root = root / 'v3-data', root / 'updates'
        context = root / 'context'
        context.mkdir()
        (context / 'orchestrator').mkdir()
        for path in (source_path(REPO, 'orchestrator')).glob('*.py'):
            shutil.copy2(path, context / 'orchestrator' / path.name)
        shutil.copytree(source_path(REPO, 'orchestrator/agy_runtime'), context / 'orchestrator/agy_runtime',
            ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(source_path(REPO, 'orchestrator/database-migration-registry.json'), context / 'orchestrator/database-migration-registry.json')
        shutil.copy2(source_path(REPO, 'orchestrator/requirements.txt'), context / 'requirements.txt')
        shutil.copy2(gateway_binary, context / 'gateway')
        shutil.copy2(sender_binary, context / 'sender')
        shutil.copytree(source_path(REPO, 'cc2api/web/dist'), context / 'dist')
        # 使用现有隔离测试底座提供系统依赖，实际业务程序均由本次源码替换。
        (context / 'Dockerfile').write_text('''ARG CONTROL_BASE
ARG ACCOUNT_BASE
FROM ${CONTROL_BASE} AS control
COPY requirements.txt /tmp/verify-requirements.txt
RUN pip install --no-cache-dir -r /tmp/verify-requirements.txt
COPY orchestrator/ /app/
COPY gateway /app/claude-code-gateway
COPY dist /app/web/dist
# 生命周期夹具使用空项目库，避免历史底座中的大型示例库影响启动期限。
ENV PROJECT_LIBRARY_DIR=/isolated-empty-library
ARG RELEASE
ARG REVISION
ARG FAST_SWITCH=0
ARG LOCAL_ROLLOUT=0
LABEL vibebench.release=$RELEASE vibebench.parent-revision=$REVISION vibebench.system-update-protocol="1" vibebench.verification="platform-update"
LABEL vibebench.fast-system-update=$FAST_SWITCH
LABEL vibebench.local-account-rollout=$LOCAL_ROLLOUT
LABEL vibebench.node-image-prefetch="1"
FROM ${ACCOUNT_BASE} AS account
COPY sender /usr/local/bin/account-sender
ARG RELEASE
ARG REVISION
ARG CONTENT
ARG FAST_SWITCH=0
LABEL vibebench.release=$RELEASE vibebench.parent-revision=$REVISION vibebench.system-update-protocol="1" vibebench.account-runtime-protocol="1" vibebench.verification="platform-update" vibebench.test-content=$CONTENT
LABEL vibebench.fast-system-update=$FAST_SWITCH
''')
        if gateway_binary.parent.name == 'debug':
            # RustEmbed调试模式按编译期绝对路径读取资源；生产发行仍使用嵌入资源。
            dockerfile = context / 'Dockerfile'
            dockerfile.write_text(dockerfile.read_text().replace('COPY dist /app/web/dist',
                'COPY dist /app/web/dist\nCOPY dist ' + str(source_path(REPO, 'cc2api/web/dist'))
                + '\nRUN mkdir -p ' + str(source_path(REPO, 'cc2api'))))
        if client.images.get(control_base).labels.get('vibebench.project-library-prepare') == '1':
            # 新底座的准备合同需要真实内容源，沿原镜像目录核验及冻结。
            dockerfile = context / 'Dockerfile'
            dockerfile.write_text(dockerfile.read_text().replace('ENV PROJECT_LIBRARY_DIR=/isolated-empty-library\n', ''))
        if native_root:
            native_history_control = native_history_control or control_base
            native_history_account = native_history_account or account_base
            history_labels = client.images.get(native_history_account).labels
            history_revision = client.images.get(native_history_control).labels.get('vibebench.parent-revision', '')
            if not re.fullmatch('[0-9a-f]{40}', history_revision) or history_labels.get('vibebench.parent-revision') != history_revision:
                raise ValueError('历史双版控制与账号镜像必须来自同一有效源码提交')
            if history_labels.get('vibebench.native-runtime-versions') != '2.1.280,2.1.293':
                raise ValueError('历史账号底座须提供真实 280/293 和原双版 sender，请指定 --native-history-account')
            shutil.copy2(native_root / '293-a/ccrb-runtime', context / 'ccrb-runtime')
            dockerfile = context / 'Dockerfile'
            dockerfile.write_text(dockerfile.read_text() + '''COPY ccrb-runtime /usr/local/bin/ccrb-runtime
RUN test ! -e /usr/local/bin/ccrb-runtime-280 && test ! -L /usr/local/bin/ccrb-runtime-280
LABEL vibebench.native-runtime-versions="2.1.293" vibebench.native-platform-managed="1"
''')
        candidate = strict_json(migration_manifest.read_bytes()) if migration_manifest else None
        if candidate:
            (context / 'Dockerfile').write_text('''ARG CONTROL_BASE
ARG ACCOUNT_BASE
FROM ${CONTROL_BASE} AS control
ENV PROJECT_LIBRARY_DIR=/isolated-empty-library
ARG RELEASE
ARG REVISION
LABEL vibebench.release=$RELEASE vibebench.parent-revision=$REVISION vibebench.verification="platform-migration-update"
FROM ${ACCOUNT_BASE} AS account
ARG RELEASE
ARG REVISION
ARG CONTENT
LABEL vibebench.release=$RELEASE vibebench.parent-revision=$REVISION vibebench.verification="platform-migration-update" vibebench.test-content=$CONTENT
''')
        if fast_transition:
            dockerfile = context / 'Dockerfile'
            # 历史验收镜像可能早于节点管理，补齐正式控制镜像已安装的 SSH 工具。
            dockerfile.write_text(dockerfile.read_text().replace(' AS control\n',
                ' AS control\nRUN command -v ssh-keygen && command -v ssh || '
                '(apt-get update && apt-get install -y --no-install-recommends openssh-client '
                '&& rm -rf /var/lib/apt/lists/*)\n', 1))
        if tui_install_inputs:
            old_bins, cli_directory = tui_install_inputs
            history_revision = '7f7c5966418fe594c7db23698802ae6a34b7bd7f'
            for reference in (control_base, account_base):
                if client.images.get(reference).labels.get('vibebench.parent-revision') != history_revision:
                    raise ValueError('V2 首升演练须从 v1.51.0 正式镜像开始')
            shutil.copy2(old_bins / 'claude-code-gateway', context / 'old-gateway')
            shutil.copy2(old_bins / 'account-sender', context / 'old-sender')
            proxy_data = root / 'proxy'
            proxy_data.mkdir()
            certificates(proxy_data)
            shutil.copy2(proxy_data / 'ca.crt', context / 'isolation-ca.crt')
            account_ca = '''
COPY isolation-ca.crt /usr/local/share/ca-certificates/flower-isolated-model.crt
RUN update-ca-certificates
'''
            (context / 'Dockerfile.tui-history').write_text('''ARG CONTROL_BASE
ARG ACCOUNT_BASE
FROM ${CONTROL_BASE} AS control
COPY old-gateway /app/claude-code-gateway
ARG RELEASE
LABEL vibebench.release=$RELEASE
ENV PROJECT_LIBRARY_DIR=/isolated-empty-library
FROM ${ACCOUNT_BASE} AS account
COPY old-sender /usr/local/bin/account-sender
ARG RELEASE
LABEL vibebench.release=$RELEASE
''' + account_ca)
            current_kernel = build_tui_kernel(REPO, context)
            (context / current_kernel).rename(context / 'tui-release-kernel')
            archive = context / 'tui-release-kernel.zip'
            assert package_kernel(REPO, archive) == current_kernel
            kernel_label = {'abi': TUI_KERNEL_ABI, 'manifest_sha256': current_kernel,
                'size': archive.stat().st_size, 'sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}
            # 复用正式内核的完整模块与 Mod，并补上正式镜像共用的入口模块。
            shutil.copytree(context / 'tui-release-kernel', context / 'tui')
            (context / 'tui/manifest.json').unlink()
            for name in sorted(TUI_KERNEL_HOST_MODULES):
                shutil.copy2(REPO / 'images/account' / name, context / 'tui' / name)
            dockerfile = context / 'Dockerfile'
            contents = dockerfile.read_text().replace('RUN pip install --no-cache-dir -r /tmp/verify-requirements.txt\n', '')
            contents = contents.replace('FROM ${ACCOUNT_BASE} AS account', 'ENV PROJECT_LIBRARY_DIR=/isolated-empty-library\n'
                'LABEL vibebench.tui-install-handoff="1" vibebench.project-library-prepare="0"\n'
                'FROM ${ACCOUNT_BASE} AS account')
            dockerfile.write_text(contents + account_ca + '''
COPY tui/ /opt/flower/tui/
RUN rm -rf /opt/flower/tui-release-kernel
COPY tui-release-kernel/ /opt/flower/tui-release-kernel/
COPY tui-release-kernel.zip /opt/flower/tui-release-kernel.zip
LABEL vibebench.tui-install-handoff="1"
''')
            if tui_install_chain and not tui_install_reuse_account:
                # 第二次真实替换账号角色需要组件内容变化，单换发布标签会沿原规则复用账号镜像。
                continuation_source = root / 'tui-continuation-source'
                for name in ('apps', 'deploy/flower2api', 'images', 'services'):
                    shutil.copytree(REPO / name, continuation_source / name, symlinks=True,
                        ignore=shutil.ignore_patterns('__pycache__', 'target', 'node_modules', '.git'))
                marker = continuation_source / 'images/account/tui-install-fixture-build'
                marker.write_text('第二次系统安装的账号组件\n')
                shutil.copy2(marker, context / marker.name)
                (context / 'Dockerfile.tui-continuation').write_text(dockerfile.read_text()
                    + f'COPY {marker.name} /opt/flower/{marker.name}\n')
        history_source = native_history_source
        if history_revision is not None and history_source is None:
            # 历史镜像、签名父提交及数据合同取同一原始源码，整合检出只提供目标发行。
            history_source = root / 'history-source'
            history_source.mkdir()
            archive = root / 'history-source.tar'
            subprocess.run(['git', 'archive', '--output', str(archive), history_revision, 'apps', 'deploy/flower2api',
                'images', 'services'], cwd=REPO, check=True)
            with tarfile.open(archive) as source:
                source.extractall(history_source, filter='data')
        if native_root:
            native_history_source = history_source
        if native_root:
            # 历史阶段继承整套旧程序与镜像登记，避免新控制器或 sender 伪装成双版基线。
            (context / 'Dockerfile.history').write_text('''ARG CONTROL_BASE
ARG ACCOUNT_BASE
FROM ${CONTROL_BASE} AS control
ENV PROJECT_LIBRARY_DIR=/isolated-empty-library
ARG RELEASE
ARG REVISION
ARG FAST_SWITCH=0
ARG LOCAL_ROLLOUT=0
LABEL vibebench.release=$RELEASE vibebench.parent-revision=$REVISION vibebench.fast-system-update=$FAST_SWITCH vibebench.local-account-rollout=$LOCAL_ROLLOUT
FROM ${ACCOUNT_BASE} AS account
ARG RELEASE
ARG REVISION
ARG CONTENT
ARG FAST_SWITCH=0
LABEL vibebench.release=$RELEASE vibebench.parent-revision=$REVISION vibebench.fast-system-update=$FAST_SWITCH vibebench.test-content=$CONTENT
''')
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO, text=True).strip()
        key = root / 'private.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(key)], check=True, capture_output=True)
        public = subprocess.check_output(['openssl', 'pkey', '-in', str(key), '-pubout', '-outform', 'DER'])[-32:].hex()
        counter = int(uuid.uuid4().hex[:12], 16)
        releases, folders = [], []
        env = root / 'v3.env'
        compose = root / 'compose-before.yml'
        # 初始栈沿历史项目/网络名，固定更新器安装包使用当前新模板，真实覆盖名称交接。
        compose.write_text((REPO / 'deploy/flower2api/compose.yml').read_text().replace('flower2api-${V3_DEPLOYMENT_ID', initial_prefix + '${V3_DEPLOYMENT_ID'))
        override = REPO / 'deploy/flower2api/compose-updates.yml'
        values = {}
        business_token = None
        cleanup_retries = set()

        def passed(scene, **facts):
            """保存通过事实。:param scene: 场景。:param facts: 脱敏结果。@return None。"""
            results.append({'scene': scene, 'passed': True, **facts})
            print('通过：' + scene, flush=True)

        def controls():
            """读取精确部署容器。@return 角色映射。"""
            return {item.labels['vibebench.role']: item for item in client.containers.list(all=True,
                filters={'label': ['vibebench.product=v3', 'vibebench.deployment=' + deployment]})}

        def request(method, path, **options):
            """通过真实统一后台访问。:param method: 方法。:param path: 固定路径。:param options: 正文。@return 响应。"""
            return session.request(method, f'http://127.0.0.1:{values["V3_HOST_PORT"]}' + path,
                headers=options.pop('headers', {'Authorization': 'Bearer ' + values['V3_ADMIN_PASSWORD']}), timeout=30, **options)

        def runtime_ready():
            """取得真实管理会话。@return 是否就绪。"""
            return request('POST', '/admin/runtime/session').status_code == 200

        def status():
            """读取跨网关、调度器、Unix socket 的实际状态。@return 状态。"""
            response = request('GET', '/runtime/api/system-updates/status')
            response.raise_for_status()
            return response.json()

        def start_worker(fault=None):
            """重启独立测试执行器。:param fault: 一次故障。@return None。"""
            nonlocal child
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait(timeout=10)
            arguments = [sys.executable, str(Path(__file__).resolve()), '--worker', '--policy', str(update_root / 'policy.json')]
            if tui_install_inputs:
                arguments.append('--fixed-host')
            if fault:
                arguments += ['--fault', fault]
            child = subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wait_for(lambda: status().get('installed'), '独立更新服务未就绪')

        def refresh_fixed_host():
            """核对 v1.51.0 已安装源和同协议刷新后的原门禁。@return 源码摘要及原 gate。"""
            source = update_root / 'source/deploy/v3/system_update_host.py'
            target = safe_read(source, 512 * 1024).decode()
            previous = safe_read(history_source / 'deploy/flower2api/system_update_host.py', 512 * 1024).decode()
            original_gate = read_gate(update_root / 'gate', deployment)
            original_state = safe_read(update_root / 'state.json')
            atomic_text(source, previous)
            start_worker()
            installed = status()['installed']
            child.terminate()
            child.wait(timeout=10)
            atomic_text(source, target)
            start_worker()
            assert status()['installed'] == installed and read_gate(update_root / 'gate', deployment) == original_gate
            assert safe_read(update_root / 'state.json') == original_state
            passed('首升固定宿主部署 v1.51.0 原源码并按同协议刷新',
                old_sha256=hashlib.sha256(previous.encode()).hexdigest(),
                new_sha256=hashlib.sha256(target.encode()).hexdigest(), gate=original_gate['phase'])

        def submit(index, action='install', prepared=None):
            """冻结实际 revision 和签名摘要提交。:param index: 夹具版本。:param action: 操作。@return 冻结请求。"""
            body = {'operation_id': str(uuid.uuid4()), 'expected_revision': status()['revision'],
                'target_release': releases[index]['release'],
                'target_manifest_sha256': hashlib.sha256((folders[index] / 'system-release.json').read_bytes()).hexdigest(),
                'drain_timeout_seconds': 60}
            if prepared is not None:
                body['prepared_operation_id'] = prepared
            response = request('POST', '/runtime/api/system-updates/' + action, json=body)
            assert response.status_code == 202, response.text[:512]
            return body

        def finished():
            """等候原持久操作结束。@return 实际操作。"""
            state = status()
            if state['busy']:
                return None
            operation = state['operation']
            if operation['phase'] == 'succeeded_cleanup_pending' and operation['operation_id'] not in cleanup_retries:
                # 同一个 Docker daemon 上的隔离场景可能刚移除容器，沿原操作重试安全回收。
                response = request('POST', '/runtime/api/system-updates/operations/' + operation['operation_id'] + '/recover',
                    json={'expected_revision': state['revision']})
                if response.status_code == 409:
                    return None
                assert response.status_code == 202, response.text[:512]
                cleanup_retries.add(operation['operation_id'])
                return None
            return operation

        def account_rows():
            """读取实际环境身份、代次及角色。@return 持久记录。"""
            with closing(sqlite3.connect(data / 'bench/db.sqlite')) as database, database:
                database.row_factory = sqlite3.Row
                return [dict(row) for row in database.execute('SELECT * FROM account_environments ORDER BY name')]

        native_history = None
        previous_native = None

        def check_native(index, stage):
            """核对原生账号生命周期和实际执行体，并与原双版登记对照。@return 本阶段脱敏观察。"""
            nonlocal native_history, previous_native
            row = next(item for item in account_rows() if item['name'] == 'synthetic-running')
            ledgers = verify_ledgers(data, migration_registries(native_history_source if stage == 'history' else REPO))
            observed = verify_native_stage(client, row, data, releases[index]['account']['reference'], index == 1,
                request, business_token, wait_for, stage)
            observed['account_id'] = row['account_id']
            observed['database_versions'] = ledgers
            if stage == 'history':
                native_history = observed
            else:
                assert observed['environment_id'] == native_history['environment_id']
                assert observed['account_id'] == native_history['account_id']
                assert observed['generation'] > previous_native['generation']
                assert observed['sender_id'] != previous_native['sender_id']
                if stage == 'rollback':
                    assert observed['registration'] == native_history['registration']
                    assert observed['image_id'] == native_history['image_id'] and observed['sha256'] == native_history['sha256']
                else:
                    assert observed['sha256']['/usr/local/bin/account-sender'] != native_history['sha256']['/usr/local/bin/account-sender']
            previous_native = observed
            passed('原生账号执行内核 ' + stage, **observed)
            return observed

        def start_node(address):
            """启动仅监听测试桥的隔离 SSH。:param address: 当前桥地址。:return: 节点配置。"""
            nonlocal node_process
            configuration = root / 'sshd_config'
            host_key = root / 'node-host'
            identity = root / 'node-client'
            for key_path in (host_key, identity):
                subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key_path)], check=True)
            with socket.socket() as reservation:
                reservation.bind((address, 0))
                node_port = reservation.getsockname()[1]
            atomic_text(configuration, f'Port {node_port}\nListenAddress {address}\nHostKey {host_key}\n'
                f'PidFile {root / "sshd.pid"}\nAuthorizedKeysFile {identity.with_suffix(".pub")}\n'
                'StrictModes no\nPermitRootLogin yes\nPasswordAuthentication no\n'
                'KbdInteractiveAuthentication no\nUsePAM yes\nAllowUsers root\nAllowStreamLocalForwarding yes\n')
            node_process = subprocess.Popen([shutil.which('sshd'), '-D', '-e', '-f', str(configuration)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

            def listening():
                with socket.create_connection((address, node_port), timeout=1):
                    return True

            wait_for(listening, '隔离慢节点未启动', timeout=5)
            return {'name': '隔离慢节点', 'host': address, 'port': node_port, 'username': 'root',
                'host_key': ' '.join(host_key.with_suffix('.pub').read_text().split()[:2]),
                'private_key': identity.read_text(), 'data_root': str(root / 'remote-node')}

        def prepared_node(node_id, release):
            """读取节点自己的换版回执。:param node_id: 原节点。:param release: 预期来源。:return: 已准备节点。"""
            response = request('GET', '/runtime/api/nodes')
            response.raise_for_status()
            selected_node = next(item for item in response.json()['items'] if item['id'] == node_id)
            preparation = selected_node.get('preparation') or {}
            return selected_node if preparation.get('state') == 'prepared' and preparation.get('release') == release else None

        def seed_accounts():
            """用合成账号创建真实三角色，并保留一个原本停止的环境。@return None。"""
            nonlocal business_token
            runtime = controls()['orchestrator']
            proxy_data = root / 'proxy'
            proxy_data.mkdir()
            certificates(proxy_data)
            gateway = controls()['gateway']
            gateway.exec_run(['mkdir', '-p', '/run/v3'])
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w') as bundle:
                payload = (proxy_data / 'ca.der').read_bytes()
                entry = tarfile.TarInfo('verification-ca.der')
                entry.size, entry.mode = len(payload), 0o600
                bundle.addfile(entry, io.BytesIO(payload))
            gateway.put_archive('/run/v3', archive.getvalue())
            proxy = client.containers.run(values['V3_CONTROL_IMAGE'], ['/fixtures/forwarding_network.py'], entrypoint='python',
                detach=True, network=initial_prefix + deployment, ports={'1081/tcp': ('0.0.0.0', 0)},
                labels={'vibebench.product': 'v3', 'vibebench.deployment': deployment, 'vibebench.role': 'verification'},
                volumes={str(REPO / 'deploy/flower2api/fixtures'): {'bind': '/fixtures', 'mode': 'ro'},
                    str(proxy_data): {'bind': '/fixtures-data', 'mode': 'rw'}})
            wait_for(lambda: proxy.exec_run(['python', '-c', "import socket;socket.create_connection(('127.0.0.1',1081),timeout=1).close()"]).exit_code == 0,
                '本地 DNS 与代理夹具未就绪')
            proxy.reload()
            address = client.networks.get(initial_prefix + deployment).attrs['IPAM']['Config'][0]['Gateway']
            proxy_port = int(proxy.attrs['NetworkSettings']['Ports']['1081/tcp'][0]['HostPort'])
            # 经本地宿主端口访问合成代理，使账号网络切换后仍使用同一冻结代理配置。
            # 原生账号的旧端点继续走HTTPS转发；保持权威后端，避免长流准备提前改变待迁移布局。
            response = request('POST', '/admin/accounts', json={'name': 'synthetic-running', 'email': 'update@example.invalid',
                'auth_type': 'oauth', 'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh',
                'expires_at': int((time.time() + 7200) * 1000), 'proxy_url': f'http://{address}:{proxy_port}',
                'auto_poll_usage': False, 'auto_telemetry': False,
                'request_backend': 'native293' if native_root else 'legacy'})
            assert response.status_code == 201, response.text[:512]
            gateway_account_id = response.json()['id']
            response = request('POST', '/admin/tokens', json={'name': 'synthetic-update', 'allowed_accounts': str(gateway_account_id)})
            assert response.status_code == 201, response.text[:512]
            business_token = response.json()['token']
            # 定向验收的六笔请求共用一个账号，避免额外账号启动竞争影响换版观察。
            account_names = ('synthetic-running', 'synthetic-second', 'synthetic-stopped')
            if native_transition_only:
                account_names = ('synthetic-running',)
            elif fast_transition and not candidate:
                account_names = ('synthetic-running', 'synthetic-second', 'synthetic-slow', 'synthetic-stopped')
            code = '''import main,docker
from account_runtime import AccountRuntime
r=AccountRuntime(docker.from_env(),main.BENCH_DATA,main.HOST_BENCH_DATA,main.get_db,main.derive_v3_fingerprint,main.cc2api_client)
try:
 for name in ACCOUNT_NAMES:
  with main.get_db() as db:
   aid=db.execute('INSERT INTO accounts(name,profile_path,timezone,upstream_proxy_scheme,upstream_socks5_host,upstream_socks5_port,enabled,warmup_enabled) VALUES(?,?,?,?,?,?,0,0)',(name,'profiles/'+name,'Asia/Tokyo','http',PROXY,PROXY_PORT)).lastrowid
   account=dict(db.execute('SELECT * FROM accounts WHERE id=?',(aid,)).fetchone())
  if not name.endswith('stopped'):
   with main.get_db() as db:db.execute('UPDATE accounts SET cc2api_account_id=?,enabled=1 WHERE id=?',(REMOTE if name.endswith('running') else None,aid))
   account.update(cc2api_account_id=REMOTE if name.endswith('running') else None,enabled=1)
   row=r._row(name,aid,'Asia/Tokyo')
   import pathlib,base64
   ca=r._root(row)/'runtime/verification-ca.der';ca.parent.mkdir(parents=True,exist_ok=True);ca.write_bytes(base64.b64decode(CERTIFICATE))
   row,_=r.ensure(account)
   if NATIVE and name.endswith('running'):
    import json
    from runtime_files import atomic_json
    from native_sender import VERSION,SHA256
    import uuid
    reference={'release':VERSION,'launcher_sha256':SHA256}
    config=json.loads(r._sender_config(row).read_text());config['native'].update(release=reference,kernel_generation=str(uuid.uuid4()))
    r._write_sender_config(row,config)
    atomic_json(r._root(row)/'runtime/native-kernel-upgrade.json',{'state':'active','account_id':REMOTE,'current':reference,'binding_generation':row['generation']})
  else:
   row=r._row(name,aid,'Asia/Tokyo');r._update(row,state='stopped')
finally:r.heartbeat_pool.shutdown()
'''.replace('ACCOUNT_NAMES', repr(account_names)).replace('NATIVE', repr(bool(native_root))
    ).replace('PROXY_PORT', str(proxy_port)).replace('PROXY', repr(address)).replace('REMOTE', str(gateway_account_id)
    ).replace('CERTIFICATE', repr(base64.b64encode((proxy_data / 'ca.der').read_bytes()).decode()))
            result = runtime.exec_run(['python', '-c', code])
            assert result.exit_code == 0, result.output.decode(errors='replace')[-2000:]
            rows = account_rows()
            if native_transition_only:
                assert [(row['name'], row['state']) for row in rows] == [('synthetic-running', 'ready')]
            else:
                assert all(row['state'] == 'ready' for row in rows[:-1]) and rows[-1]['state'] == 'stopped'
            assert all(rows[0][key] for key in ('container_id', 'sender_container_id', 'network_container_id'))

        def seed_install_tools(subnet):
            """在真正旧版的本机与 SSH 上各交付一个待返回工具。@param subnet 远程隔离网段。@return 原组及节点证明。"""
            network = client.networks.get(initial_prefix + deployment)
            address = network.attrs['IPAM']['Config'][0]['Gateway']
            created = request('POST', '/runtime/api/nodes', json=start_node(address))
            assert created.status_code == 201, created.text[:512]
            node = created.json()
            client.networks.create(initial_prefix + deployment + '-node-' + node['node_key'][:12], driver='bridge',
                labels={'vibebench.product': 'v3', 'vibebench.deployment': deployment, 'vibebench.cluster-node': node['node_key']},
                ipam=docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=str(subnet))]))
            response = request('POST', f'/runtime/api/nodes/{node["id"]}/prepare', json={'revision': node['revision']})
            assert response.status_code == 202, response.text[:512]
            wait_for(lambda: prepared_node(node['id'], releases[initial_index]['control']['release']), '旧版 SSH 节点未就绪')
            (proxy_data / 'tui-install-tools').touch()
            (proxy_data / 'evidence.jsonl').touch()
            upstream = client.containers.run(values['V3_CONTROL_IMAGE'], ['/fixtures/forwarding_network.py'],
                entrypoint='python3', detach=True, network=network.name, ports={'1081/tcp': (address, 0)},
                labels={'vibebench.product': 'v3', 'vibebench.deployment': deployment, 'vibebench.role': 'verification'},
                volumes={str(REPO / 'deploy/flower2api/fixtures'): {'bind': '/fixtures', 'mode': 'ro'},
                    str(proxy_data): {'bind': '/fixtures-data', 'mode': 'rw'}})
            wait_for(lambda: (proxy_data / 'ready').exists(), '隔离上游未就绪')
            upstream.reload()
            proxy_port = int(upstream.attrs['NetworkSettings']['Ports']['1081/tcp'][0]['HostPort'])
            proxy_url = f'http://{address}:{proxy_port}'
            settings = request('PUT', '/admin/settings', json={'allowed_user_agents': ''})
            assert settings.ok, settings.text[:512]
            pending = {}
            for side in ('local', 'ssh'):
                name = 'install-' + side
                created = request('POST', '/admin/accounts', json={'name': name, 'email': name + '@example.invalid',
                    'auth_type': 'oauth', 'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh',
                    'expires_at': int((time.time() + 7200) * 1000), 'subscription_type': 'max',
                    'proxy_url': proxy_url, 'auto_poll_usage': False, 'auto_telemetry': False, 'concurrency': 2,
                    'request_backend': 'legacy'})
                assert created.status_code == 201, created.text[:512]
                gateway_id = created.json()['id']
                # 夹具账号只写本次独立 SQLite。执行环境、节点分配及请求均通过原应用入口准备。
                with closing(sqlite3.connect(data / 'bench/db.sqlite')) as db, db:
                    bench_id = db.execute('INSERT INTO accounts(name,profile_path,timezone,cc2api_account_id,enabled,warmup_enabled) '
                        'VALUES(?,?,?,?,1,0)', (name, 'profiles/' + name, 'Asia/Tokyo', gateway_id)).lastrowid
                runtime = controls()['orchestrator']
                result = runtime.exec_run(['python3', '-c', 'import json,sys,main,docker;'
                    'from account_runtime import AccountRuntime;'
                    'r=AccountRuntime(docker.from_env(),main.BENCH_DATA,main.HOST_BENCH_DATA,main.get_db,'
                    'main.derive_v3_fingerprint,main.cc2api_client);'
                    'print(json.dumps(r._row(sys.argv[1],int(sys.argv[2]),"Asia/Tokyo")))'
                    , name, str(bench_id)])
                assert result.exit_code == 0, result.output.decode(errors='replace')[-800:]
                row = json.loads(result.output.splitlines()[-1])
                if side == 'ssh':
                    placed = request('PUT', f'/runtime/api/accounts/{bench_id}/node',
                        json={'node_id': node['id'], 'revision': 1})
                    assert placed.status_code == 200, placed.text[:512]
                folder = (root / 'remote-node' if side == 'ssh' else data / 'bench') / 'environments' / row['environment_id']
                if side == 'ssh':
                    # 预置离线 CLI 文件前登记刚通过原入口取得的归属，沿用节点夹具的受证数据布局。
                    atomic_json(folder / 'runtime/node-assignment.json', {'protocol': 1, 'node_key': node['node_key'],
                        'account_id': bench_id, 'environment_id': row['environment_id'],
                        'revision': placed.json()['revision'], 'phase': 'ready'})
                shutil.copytree(cli_directory, folder / 'cli', symlinks=True)
                identity = {'userID': 'a' * 64,
                    'oauthAccount': {'accountUuid': 'synthetic-account', 'organizationUuid': 'synthetic-org'}}
                atomic_json(data / 'bench/profiles' / name / '.claude.json', identity)
                if side == 'ssh':
                    atomic_json(root / 'remote-node/profiles' / name / '.claude.json', identity)
                atomic_json(folder / 'home/.claude.json', identity)
                os.chown(folder / 'home/.claude.json', 1000, 1000)
                if side == 'local':
                    prepared = runtime.exec_run(['python3', '-c', 'import sys,main,docker;'
                        'from account_runtime import AccountRuntime;'
                        'r=AccountRuntime(docker.from_env(),main.BENCH_DATA,main.HOST_BENCH_DATA,main.get_db,'
                        'main.derive_v3_fingerprint,main.cc2api_client);'
                        'account=dict(main.get_db().execute("SELECT * FROM accounts WHERE id=?",'
                        '(int(sys.argv[1]),)).fetchone());'
                        'r.transport(account,"2.1.293",prepare_tui=True)', str(bench_id)])
                    assert prepared.exit_code == 0, prepared.output.decode(errors='replace')[-1600:]
                settings = request('GET', f'/admin/accounts/{gateway_id}')
                assert settings.ok, settings.text[:512]
                configured = request('PUT', f'/admin/accounts/{gateway_id}', json={'request_backend': 'tui_v2',
                    'request_backend_revision': settings.json()['request_backend_revision']})
                assert configured.status_code == 200, configured.text[:512]
                token = request('POST', '/admin/tokens', json={'name': name, 'allowed_accounts': str(gateway_id)})
                assert token.status_code == 201, token.text[:512]
                headers = {'Authorization': 'Bearer ' + token.json()['token'],
                    'User-Agent': 'claude-cli/2.1.293 (external, cli)', 'anthropic-version': '2023-06-01',
                    'x-session-id': str(uuid.uuid4())}
                body = {'model': 'claude-sonnet-4-5-20250929', 'max_tokens': 128, 'stream': True,
                    'messages': [{'role': 'user', 'content': 'install-tool-' + side}],
                    'tools': [{'name': 'Bash', 'description': '隔离安装 Bash', 'input_schema': {'type': 'object',
                        'properties': {'command': {'type': 'string'}}, 'required': ['command']}}]}
                def offer():
                    """只重试发出前的就绪拒绝。@return 已公开的原工具组。"""
                    sent = request('POST', '/v1/messages', headers=headers, json=body)
                    if sent.status_code == 503 and b'install-tool-' + side.encode() not in (
                            proxy_data / 'evidence.jsonl').read_bytes():
                        return None
                    assert sent.ok, sent.text[:512]
                    return sent
                sent = wait_for(offer, '原版 V2 未完成启动准备', timeout=30)
                events = [json.loads(line[5:]) for line in sent.text.splitlines() if line.startswith('data:')]
                (tool,) = [item['content_block'] for item in events if item.get('type') == 'content_block_start'
                    and item['content_block'].get('type') == 'tool_use']
                tool['input'] = json.loads(''.join(item['delta']['partial_json'] for item in events
                    if item.get('delta', {}).get('type') == 'input_json_delta'))
                assert tool['name'] == 'Bash' and events[-1]['type'] == 'message_stop', events
                holder = next(item for item in account_rows() if item['environment_id'] == row['environment_id'])
                command = tool['input']['command']
                assert command == 'printf %s isolated-result'
                tool_output = subprocess.check_output(['bash', '-c', command], text=True, timeout=5)
                assert tool_output == 'isolated-result'
                pending[side] = {'headers': headers, 'installed': holder, 'tool': tool, 'body': body,
                    'gateway_id': gateway_id, 'output': tool_output}
            receipts = request('GET', '/admin/runtime/system-update/tui-receipts')
            assert receipts.ok and len(receipts.json()['items']) == 2, receipts.text[:512]
            passed('v1.51.0 本机与 SSH 已交付原 Bash 并保留原待回执', accounts=sorted(pending))
            return pending, node

        def install_while_tools_pending(index, pending, node, previous):
            """用统一入口停止原环境并核对新请求。@param index 目标版本索引。@param pending 原组。
            @param node 原 SSH 节点。@param previous 此轮物理容器。@return 安装操作、现有角色和验收记录。"""
            downloaded = submit(index, 'prepare')

            def ready_to_install():
                """等候本次下载准备完成。@return 独立准备回执。"""
                ready = status().get('prepared_candidate')
                return ready if ready and ready['operation_id'] == downloaded['operation_id'] else None

            ready = wait_for(ready_to_install, 'V2 安装材料未就绪')
            assert read_gate(update_root / 'gate', deployment)['phase'] == 'idle'
            receipts = request('GET', '/admin/runtime/system-update/tui-receipts')
            assert receipts.ok and len(receipts.json()['items']) == len(pending), receipts.text[:512]
            held = pending['ssh']
            request_headers = {**held['headers'], 'x-session-id': str(uuid.uuid4())}
            payload = {**held['body'], 'tools': [], 'messages': [{'role': 'user', 'content': 'slow-cancel-install-ssh'}]}
            with request('POST', '/v1/messages', headers=request_headers, json=payload, stream=True) as stream:
                assert stream.status_code == 200, (stream.status_code, stream.text[:512])
                lines = stream.iter_lines(chunk_size=1)
                first = next(line for line in lines if line.startswith(b'data: '))
                assert json.loads(first[6:])['type'] == 'message_start', first
                assert request('GET', '/admin/runtime/system-update/status').json()['active'] > 0
                submitted = submit(index, prepared=ready['operation_id'])
                operation = wait_for(finished, 'V2 有待回执时中央安装未结束')
                try:
                    assert all(json.loads(line[6:]).get('type') != 'message_stop'
                        for line in lines if line.startswith(b'data: '))
                except requests.exceptions.ChunkedEncodingError:
                    pass
            assert operation['phase'] in ('succeeded', 'succeeded_cleanup_pending'), operation
            assert read_gate(update_root / 'gate', deployment)['phase'] == 'idle'
            reuse = tui_install_reuse_account and index == 3
            target = releases[2 if reuse else index]['account']['release']
            control_release = releases[index]['control']['release']
            wait_for(lambda: prepared_node(node['id'], control_release), '仍有原工具时 SSH 节点未换版')

            def roles_updated():
                """确认两个账号已实际换成目标镜像。@return 已换代角色或空。"""
                rows = {row['environment_id']: row for row in account_rows()}
                selected = {}
                for side, old in previous.items():
                    current = rows[old['environment_id']]
                    if current['generation'] < old['generation'] or not reuse and current['generation'] == old['generation']:
                        return None
                    for role in ('container_id', 'sender_container_id', 'network_container_id'):
                        actual = client.containers.get(current[role])
                        if actual.labels.get('vibebench.release') != target or actual.status != 'running':
                            return None
                        if reuse:
                            assert current['generation'] == old['generation'] and actual.id == old[role]
                            continue
                        assert actual.id != old[role]
                        try:
                            original = client.containers.get(old[role])
                        except docker.errors.NotFound:
                            continue
                        assert not original.attrs['State']['Running'] and original.attrs['State']['Pid'] == 0
                    selected[side] = current
                return selected

            current = wait_for(roles_updated, '原回执待返回时本机与 SSH 三角色未完成换版')
            upgraded = {}
            for side, item in pending.items():
                headers, body = item['headers'], item['body']
                availability = {}

                def sender_ready():
                    """记录判断就绪所需的脱敏事实。@return 当前 V2 是否可用。"""
                    response = request('GET', f'/admin/accounts/{item["gateway_id"]}')
                    availability['http_status'] = response.status_code
                    if not response.ok:
                        return False
                    value = response.json()
                    availability['reason'] = value.get('tui_v2_unavailable_reason')
                    return value.get('tui_v2_available')

                try:
                    wait_for(sender_ready, f'{side} 新代次的 V2 sender 未就绪', timeout=30)
                except AssertionError as error:
                    raise AssertionError(f'{error}，观察 {availability}') from None
                fresh = request('POST', '/v1/messages', headers={**headers, 'x-session-id': str(uuid.uuid4())},
                    json={**body, 'tools': [], 'stream': False,
                        'messages': [{'role': 'user', 'content': 'first-new-' + side}]})
                assert fresh.status_code == 200 and 'first-new-' + side in fresh.text, fresh.text[:512]
                upgraded[side] = {'old_generation': previous[side]['generation'], 'generation': current[side]['generation'],
                    'sender': current[side]['sender_container_id'], 'first_new_request': fresh.status_code}
            passed('工具回执待交时两侧已完成安装并恢复接单', operation_id=submitted['operation_id'],
                target=control_release, account_release=target, reused_account_image=reuse, accounts=upgraded,
                cancelled_old_stream=True, database_snapshot=operation['database_snapshot'], cleanup_phase=operation['phase'])
            return current

        def check_install_tools(pending, node):
            """核对第一次或连续两次安装后原工具仍只被消费一次。@param pending 原组。
            @param node 旧 SSH 节点。@return 本次安装证据。"""
            current = {side: item['installed'] for side, item in pending.items()}
            target = 3 if tui_install_chain else 2
            for index in range(2, target + 1):
                current = install_while_tools_pending(index, pending, node, current)
            delivered = {}
            for side, item in pending.items():
                headers, body, tool = (item[key] for key in ('headers', 'body', 'tool'))
                follow = {**body, 'stream': False, 'messages': [*body['messages'], {'role': 'assistant', 'content': [tool]},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tool['id'], 'content': item['output']}]}]}
                with ThreadPoolExecutor(max_workers=2) as workers:
                    responses = list(workers.map(
                        lambda _: request('POST', '/v1/messages', headers=headers, json=follow), range(2)))
                response = next((item for item in responses if item.status_code == 200), None)
                assert response is not None, [item.status_code for item in responses]
                assert all(item.status_code in (400, 409) or item.status_code == 200 and item.content == response.content
                    for item in responses)
                duplicate = request('POST', '/v1/messages', headers=headers, json=follow)
                assert duplicate.status_code == 400 or (duplicate.status_code == 200 and duplicate.content == response.content)
                delivered[side] = {'original_generation': item['installed']['generation'],
                    'generation': current[side]['generation'], 'receipt': response.status_code,
                    'concurrent': [item.status_code for item in responses], 'duplicate': duplicate.status_code, 'tool': tool['id']}
            model_log = [json.loads(line) for line in (proxy_data / 'evidence.jsonl').read_text().splitlines()]
            deliveries = [tool for event in model_log if event['kind'] == 'tui-install-receipt' for tool in event['tools']]
            assert sorted(deliveries) == sorted(item['tool']['id'] for item in pending.values()), deliveries
            passed('本机与 SSH 各接回一次 v1.51.0 的原 Bash', source='v1.51.0',
                target=releases[target]['account']['release'], accounts=delivered, model_receipts=deliveries)
            return {'deployment': deployment, 'scenes': results, 'real_model_calls': 0}

        try:
            for index in range(3 if native_transition_only or tui_install_inputs and not tui_install_chain else 4):
                release = f'ci-{counter + index}-1'
                images = {}
                historical = history_revision is not None and index <= 1
                build_revision = history_revision if historical else revision
                release_source = history_source if historical else REPO
                extra_arguments = ['--build-arg', 'CONTROL_BASE=' + control_base, '--build-arg', 'ACCOUNT_BASE=' + account_base]
                if fast_transition and not candidate:
                    extra_arguments += ['--build-arg', 'FAST_SWITCH=' + str(int(index > 0)),
                        '--build-arg', 'LOCAL_ROLLOUT=' + str(int(index in (1, 2) or tui_install_chain and index == 3))]
                if tui_install_inputs and index < 2:
                    extra_arguments += ['-f', str(context / 'Dockerfile.tui-history')]
                if continuation_source is not None and index == 3:
                    release_source = continuation_source
                    extra_arguments += ['-f', str(context / 'Dockerfile.tui-continuation')]
                if candidate:
                    bases = ({'control': control_base, 'account': account_base} if index == 0
                        else {role: candidate['images'][role]['reference'] for role in ('control', 'account')})
                    extra_arguments = ['--build-arg', 'CONTROL_BASE=' + bases['control'], '--build-arg', 'ACCOUNT_BASE=' + bases['account']]
                if native_root and (index == 1 or index == 0 and not candidate):
                    extra_arguments = ['-f', str(context / 'Dockerfile.history'),
                        '--build-arg', 'CONTROL_BASE=' + native_history_control, '--build-arg', 'ACCOUNT_BASE=' + native_history_account,
                        '--build-arg', 'FAST_SWITCH=' + str(int(fast_transition and index > 0)),
                        '--build-arg', 'LOCAL_ROLLOUT=' + str(int(fast_transition and index == 1))]
                for role in ('control', 'account'):
                    prefix = 'vibebench-v3' if index == 0 else 'flower2api'
                    reference = f'ghcr.io/silentflower/{prefix}-{role}:v3-{release}'
                    references.append(reference)
                    build_metadata = root / f'build-{index}-{role}.json'
                    labels = ['--label', KERNEL_LABEL + '=' + json.dumps(kernel_label, separators=(',', ':'))] if (
                        tui_install_inputs and index >= 2 and role == 'account') else []
                    built = subprocess.run(['docker', 'build', '--pull=false', '--progress=plain', '--target', role,
                        '--metadata-file', str(build_metadata), '--build-arg', 'RELEASE=' + release,
                        '--build-arg', 'REVISION=' + build_revision, '--build-arg', 'CONTENT=' + ('new' if index >= 2 else 'old'),
                        *extra_arguments, *labels, '-t', reference, str(context)], check=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    image = client.images.get(reference)
                    # 容器镜像仓库驱动可能只在明确导出的进度行公布原始配置摘要。
                    config_digest = strict_json(build_metadata.read_bytes()).get('containerimage.config.digest')
                    exported = set(re.findall(rb'^#\d+ exporting config (sha256:[0-9a-f]{64})\b', built.stderr, re.MULTILINE))
                    if config_digest is None and len(exported) == 1:
                        config_digest = exported.pop().decode('ascii')
                    images[role] = {'reference': reference, 'platform': 'linux/amd64', 'registry_digest': image.id,
                        'config_digest': config_digest or _image_config_digest(reference), 'unpacked_bytes': image.attrs['Size']}
                    if role == 'account' and (kernel := image_kernel_identity(image.attrs)) is not None:
                        images[role]['tui_kernel'] = kernel
                    if native_root:
                        if role == 'control':
                            images[role]['cli_scratchpad_storage'] = int(image.labels.get('vibebench.cli-scratchpad-storage') == '1')
                        else:
                            images[role]['cli_scratchpad_protocol'] = int(image.labels.get('vibebench.cli-scratchpad-protocol') == '1')
                manifest = root / ('v3-' + str(index) + '.json')
                atomic_json(manifest, {'schema': 3, 'release': release, 'dirty_worktree': False, 'layout_version': 2,
                    'credential_ownership_protocol': 1, 'system_update_protocol': 1,
                    'parent_revision': build_revision, 'gateway_revision': build_revision, 'images': images,
                    'bundle': {'name': 'v3-images.tar.gz', 'size': 1, 'sha256': 'a' * 64}})
                folder = root / ('release-' + str(index))
                evidence_path = None
                if (candidate and index) or (native_root and index >= 2):
                    evidence_path = root / ('evidence-' + str(index) + '.json')
                    verify_database_compatibility(manifest, public, evidence_path, history_root=root / 'history')
                value = create_release(manifest, REPO / 'deploy/flower2api/system-update-policy.json', folder, key,
                    [counter + index, 1], '隔离平台更新验证',
                    root=release_source, migration_evidence=evidence_path)
                if candidate and index == 0:
                    # 合成历史发行绑定真实旧镜像，旧合同取自已归档的预热版本。
                    for name, digest in {'bench': 'e7232926f126ec2a3ad60b3f346c4a7ad473d66497617acc6773c0c05117674b',
                            'gateway': '9b28f95cf540f10d2651026d95af6d8e7c9ece44f4c4939c62a2cbc775ddbcd1'}.items():
                        value['data_compatibility'][name] = {'contract': digest, 'rollback_compatible': [digest]}
                    atomic_json(folder / 'system-release.json', value)
                    (folder / 'system-release.sig').unlink()
                    sign_file(folder / 'system-release.json', key)
                    history = root / 'history'
                    history.mkdir()
                    shutil.copytree(folder, history / value['release'])
                    create_index(folder / 'system-release.json', None, history / 'index.json', key)
                if native_root and index == 1:
                    history = root / 'history'
                    history.mkdir()
                    shutil.copytree(folder, history / value['release'])
                    create_index(folder / 'system-release.json', None, history / 'index.json', key)
                if index >= 2 and not native_root and not tui_install_inputs:
                    value['account']['content_sha256'] = hashlib.sha256(b'isolated-account-new-content').hexdigest()
                    atomic_json(folder / 'system-release.json', value)
                    (folder / 'system-release.sig').unlink()
                    sign_file(folder / 'system-release.json', key)
                releases.append(value)
                folders.append(folder)
                if candidate or native_root:
                    shutil.copytree(folder, output / value['release'])
                    if evidence_path:
                        shutil.copy2(evidence_path, output / ('compatibility-' + str(index) + '.json'))
            if candidate:
                atomic_json(output / 'provenance.json', {'verification_only': True, 'public_key': public, 'candidate': candidate})
            if tui_install_inputs:
                contents = [value['account']['content_sha256'] for value in releases[initial_index:]]
                assert contents[0] != contents[1], '首升的原账号与目标账号内容应当实际不同'
                if tui_install_chain:
                    assert (contents[1] == contents[2]) == tui_install_reuse_account, '第二次安装的账号内容与所选场景不符'
            passed('真实镜像、独立签名和原始构建清单准备', releases=[item['release'] for item in releases])
            with socket.socket() as port:
                port.bind(('127.0.0.1', 0))
                host_port = port.getsockname()[1]
            initial = releases[initial_index]
            values = {'V3_DEPLOYMENT_ID': deployment, 'V3_DATA_ROOT': str(data), 'V3_HOST_PORT': str(host_port),
                'V3_RELEASE': initial['control']['release'],
                'V3_CONTROL_IMAGE': initial['control']['reference'], 'V3_ACCOUNT_IMAGE': initial['account']['reference'],
                'V3_ADMIN_PASSWORD': uuid.uuid4().hex * 2, 'V3_INTERNAL_TOKEN': uuid.uuid4().hex * 2,
                'V3_SESSION_SECRET': uuid.uuid4().hex * 2,
                'V3_ACCOUNT_MEMORY': 'unlimited' if native_root else '4g' if tui_install_inputs else '1536m',
                'V3_MAX_ACTIVE_ACCOUNTS': '3' if fast_transition and not candidate else '2'}
            if tui_install_inputs:
                values['V3_NATIVE_SENDER_MEMORY'] = '1g'
            atomic_text(env, ''.join(key + '=' + value + '\n' for key, value in values.items()))
            for directory in (data, data / 'gateway', data / 'bench'):
                directory.mkdir(mode=0o700, exist_ok=True)
            atomic_json(data / '.v3-deployment.json', {'deployment': deployment})
            # 本机历史测试已用尽 Docker 默认地址池；显式选取和现有网络、宿主路由均不重叠的测试网段。
            occupied = [ipaddress.ip_network(item['Subnet']) for network in client.networks.list()
                for item in network.attrs.get('IPAM', {}).get('Config') or [] if item.get('Subnet')]
            routes = json.loads(subprocess.check_output(['ip', '-j', 'route', 'show']))
            occupied.extend(ipaddress.ip_network(item['dst']) for item in routes if item.get('dst') not in (None, 'default'))
            network_count = 3 if fast_transition else 2
            subnets = [ipaddress.ip_network(f'10.233.{index}.0/24') for index in range(200, 250)
                if not any(ipaddress.ip_network(f'10.233.{index}.0/24').overlaps(item) for item in occupied if item.version == 4)][:network_count]
            assert len(subnets) == network_count, '隔离换版缺少独立测试网段'
            for prefix, subnet in zip(('vibebench-v3-', 'flower2api-'), subnets):
                client.networks.create(prefix + deployment, driver='bridge',
                    ipam=docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=str(subnet))]),
                    labels={'vibebench.product': 'v3', 'vibebench.deployment': deployment,
                        'com.docker.compose.project': prefix + deployment, 'com.docker.compose.network': 'v3'})
            subprocess.run(['docker', 'compose', '--env-file', str(env), '-f', str(compose), 'up', '-d'], check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            wait_for(runtime_ready, '初始隔离控制服务未就绪')
            assert prepare_installation(env, folders[initial_index], update_root, public)['status'] == 'planned'
            prepare_installation(env, folders[initial_index], update_root, public, apply=True)
            subprocess.run(['docker', 'compose', '--env-file', str(update_root / 'bootstrap.env'), '-f', str(compose),
                '-f', str(override), 'up', '-d'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wait_for(runtime_ready, '底座控制服务未就绪')
            finalize_installation(update_root / 'policy.json', apply=True)
            if tui_install_inputs:
                pending_tools, install_node = seed_install_tools(subnets[2])
            else:
                seed_accounts()
            catalog_path = None
            for index, folder in enumerate(folders):
                destination = update_root / 'releases' / releases[index]['release']
                if not destination.exists():
                    shutil.copytree(folder, destination)
                next_path = root / ('index-' + str(index) + '.json')
                create_index(folder / 'system-release.json', catalog_path, next_path, key)
                catalog_path = next_path
            state = strict_json(safe_read(update_root / 'state.json'))
            state['catalog'] = strict_json(catalog_path.read_bytes())
            atomic_json(update_root / 'state.json', state)
            if tui_install_inputs:
                refresh_fixed_host()
                report = check_install_tools(pending_tools, install_node)
                atomic_json(output / 'results.json', report)
                return report
            start_worker()
            if candidate or native_root:
                def control(*arguments):
                    """将底座服务控制限定为本次独立进程。:param arguments: 固定动作。@return 状态。"""
                    if arguments[0] == 'show':
                        return str(update_root / 'vibebench-updater.service')
                    if arguments[0] == 'stop':
                        if child.poll() is None:
                            child.terminate()
                            child.wait(timeout=10)
                        return ''
                    if arguments[0] == 'start':
                        start_worker()
                        return ''
                    if arguments[0] == 'is-active':
                        return 'active' if child.poll() is None else 'inactive'
                    raise AssertionError('测试服务动作超出范围')
                upgraded = upgrade(update_root / 'policy.json', REPO, 'isolated-updater.service', apply=True, control=control)
                assert upgraded['status'] == 'upgraded'
                assert status()['migration_capability'] is True
                passed('真实独立进程、Unix接口和安装历史的v2底座接入')
                control('stop', 'isolated-updater.service')
                installed = strict_json(safe_read(update_root / 'state.json'))
                # 接入会清空旧通道；隔离演练直接装入本次签名目录，模拟完成新通道检查。
                atomic_json(update_root / 'state.json', {**installed, 'catalog': strict_json(catalog_path.read_bytes())})
                start_worker()
                probe_source = '''import json,sys
from pathlib import Path
root=Path(sys.argv[1]);sys.path[:0]=[str(root/'source/deploy/v3'),str(root/'source/orchestrator')]
import system_updater
assert Path(system_updater.__file__).is_relative_to(root/'source')
engine=system_updater.SystemUpdater(json.loads((root/'policy.json').read_text()))
assert engine.status()['migration_capability'] is True
'''
                subprocess.run([sys.executable, '-I', '-c', probe_source, str(update_root)], check=True, capture_output=True)
                passed('已复制底座源码在独立解释器中完成导入及状态核验')
            if native_transition_only:
                check_native(1, 'history')
                for index, action, phase in ((2, 'install', 'upgraded'), (1, 'rollback', 'rollback')):
                    submit(index, action)
                    operation = wait_for(finished, '原生账号换版尚未完成')
                    assert operation['phase'] == 'succeeded', operation
                    assert status()['current_release'] == releases[index]['release']
                    check_native(index, phase)
                report = {'deployment': deployment, 'scenes': results, 'real_model_calls': 0}
                atomic_json(output / 'results.json', report)
                return report
            assert request('POST', '/runtime/api/system-updates/install', json={}).status_code == 422
            passed('真实首次底座接入和三层管理桥', installed=status()['current_release'])
            before_accounts = account_rows()
            old_controls = {role: item.id for role, item in controls().items() if role in ('gateway', 'orchestrator')}
            # 真实未知 CLI 子进程必须阻塞切换，取消后保持原进程自然完成。
            cli = controls()['account']
            marker = '/tmp/verification-release-' + uuid.uuid4().hex
            waiting = "from pathlib import Path; import sys,time\nwhile not Path(sys.argv[1]).exists(): time.sleep(0.1)\n"
            # Docker exec 的进程属于管理命令；父进程退出后让子进程由 PID1 接管，才是真实孤儿。
            launcher = ('import subprocess,sys; subprocess.Popen([sys.executable,"-c",sys.argv[1],sys.argv[2]],'
                'stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)')
            assert cli.exec_run(['python3', '-c', launcher, waiting, marker]).exit_code == 0
            wait_for(lambda: json.loads(cli.exec_run(['python3', '-I', '/usr/local/bin/v3-cli-control', 'orphans']).output)['orphans'],
                '真实 CLI 孤儿夹具未出现', timeout=10)
            cancellation = submit(1)
            wait_for(lambda: status()['operation']['phase'] == 'draining', '未观察到实际进程排空阶段', timeout=30)
            wait_for(lambda: any('CLI' in reason for reason in status()['operation'].get('blockers') or []),
                '实际 CLI 活动未形成排空阻塞', timeout=15)
            assert request('POST', '/v1/messages', json={'model': 'synthetic'}).status_code == 503
            response = request('POST', '/runtime/api/system-updates/operations/' + cancellation['operation_id'] + '/cancel',
                json={'expected_revision': status()['revision']})
            assert response.status_code == 202, response.text[:512]
            result = wait_for(finished, '取消等待未收口')
            assert result['phase'] == 'cancelled', result
            assert all(controls()[role].id == identity for role, identity in old_controls.items())
            passed('未知实际 CLI 活动阻断切换、新请求拒绝及取消等待', operation=result)
            assert cli.exec_run(['touch', marker]).exit_code == 0
            wait_for(lambda: json.loads(cli.exec_run(['python3', '-I', '/usr/local/bin/v3-cli-control', 'orphans']).output)['orphans'] == [],
                '受控 CLI 夹具未自然结束', timeout=15)
            if candidate:
                submit(1)
            else:
                with request('POST', '/api/v3-verification', headers={'Authorization': 'Bearer ' + business_token,
                        'User-Agent': 'python-httpx/0.28.1'}, json={'marker': 'slow-kernel', 'stream': True}, stream=True) as stream:
                    assert stream.status_code == 200, stream.text[:512] if stream.status_code != 200 else ''
                    submit(1)
                    wait_for(lambda: status()['operation']['phase'] == 'draining', '长 API 响应未保持排空等待', timeout=30)
                    assert all(controls()[role].id == identity for role, identity in old_controls.items())
                    assert request('POST', '/api/v3-verification', headers={'Authorization': 'Bearer ' + business_token}, json={}).status_code == 503
                    (root / 'proxy/release-kernel').touch()
                    assert b'message_stop' in stream.content
            result = wait_for(finished, '控制更新未结束')
            assert result['phase'] == 'succeeded', result
            if fast_transition:
                assert result['fast_transition'] is False, result
                passed('旧版本首次接入沿兼容流程切换', operation=result)
            assert status()['current_release'] == releases[1]['release']
            assert status()['components']['account']['release'] == releases[1]['account']['release']
            assert all(controls()[role].id != identity for role, identity in old_controls.items())
            assert all(controls()[role].name.startswith('flower2api-' + deployment + '-') for role in ('gateway', 'orchestrator'))
            migrated = account_rows()
            for row, before in zip(migrated[:-1], before_accounts[:-1]):
                old_fingerprint, new_fingerprint = json.loads(before['fingerprint_json']), json.loads(row['fingerprint_json'])
                assert row['generation'] > before['generation'] and row['fingerprint_json'] == before['fingerprint_json'], {
                    'name': row['name'], 'generations': [before['generation'], row['generation']],
                    'changed_fingerprint_fields': sorted(key for key in old_fingerprint.keys() | new_fingerprint.keys()
                        if old_fingerprint.get(key) != new_fingerprint.get(key))}
            assert migrated[-1] == before_accounts[-1]
            assert all(client.containers.get(row[key]).name.startswith('flower2api-') for row in migrated[:-1]
                for key in ('container_id', 'sender_container_id', 'network_container_id'))
            passed('真实旧命名部署迁入 flower2api 正式基线', operation=result)
            if native_root:
                check_native(1, 'history')

            before_accounts = migrated
            if fast_transition:
                address = client.networks.get('flower2api-' + deployment).attrs['IPAM']['Config'][0]['Gateway']
                response = request('POST', '/runtime/api/nodes', json=start_node(address))
                assert response.status_code == 201, response.text[:512]
                node = response.json()
                client.networks.create('flower2api-' + deployment + '-node-' + node['node_key'][:12], driver='bridge',
                    labels={'vibebench.product': 'v3', 'vibebench.deployment': deployment, 'vibebench.cluster-node': node['node_key']},
                    ipam=docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=str(subnets[2]))]))
                response = request('POST', f'/runtime/api/nodes/{node["id"]}/prepare', json={'revision': node['revision']})
                assert response.status_code == 202, response.text[:512]
                wait_for(lambda: prepared_node(node['id'], releases[1]['control']['release']), '原节点组件未就绪')
                os.killpg(node_process.pid, signal.SIGSTOP)
                start_worker('rolling-accounts')
                downloaded = submit(2, 'prepare')
                prepared = wait_for(lambda: status().get('prepared_candidate'), '候选下载未就绪')
                assert prepared['operation_id'] == downloaded['operation_id'] and prepared['fast_transition'] is True
                assert read_gate(update_root / 'gate', deployment)['phase'] == 'idle'
                start_worker('rolling-accounts')
                assert status()['prepared_candidate'] == prepared
                with closing(HTTPConnection('127.0.0.1', values['V3_HOST_PORT'], timeout=60)) as hung:
                    hung.putrequest('POST', '/v1/messages')
                    hung.putheader('Authorization', 'Bearer ' + business_token)
                    hung.putheader('User-Agent', 'claude-cli/2.1.293 (external, cli)')
                    hung.putheader('Content-Type', 'application/json')
                    hung.putheader('Content-Length', '1024')
                    hung.endheaders(b'{')
                    wait_for(lambda: request('GET', '/admin/runtime/system-update/status').json().get('active') == 1,
                        '挂起推理未登记', timeout=15)
                    submit(2, prepared=prepared['operation_id'])
                    assert hung.getresponse().status == 503
                result = wait_for(finished, '节点离线时中央快速更新未完成')
                assert result['phase'] == 'succeeded' and result['fast_transition'] is True, result
                assert result['cluster_nodes']['phase'] == 'background', result
                assert any(item['node_id'] == node['id'] for item in result['cluster_nodes']['nodes']), result
                assert not prepared_node(node['id'], releases[2]['control']['release'])
                assert request('GET', '/v1beta/models', headers={'Authorization': 'Bearer ' + business_token}).status_code == 200
                wait_for(lambda: (update_root / 'rollout-delayed.json').exists(), '慢账号未进入后台更新')
                unchanged = next(row for row in account_rows() if row['name'] == 'synthetic-running')
                assert unchanged == before_accounts[0]
                response = request('POST', '/api/v3-verification', headers={'Authorization': 'Bearer ' + business_token,
                    'User-Agent': 'python-httpx/0.28.1'}, json={'marker': 'account-source-before-rollout'})
                assert response.status_code == 200, response.text[:512]
                assert read_gate(update_root / 'gate', deployment)['phase'] == 'idle'
                # 重新启动独立执行器，持久中间态继续本次账号更新。
                child.terminate()
                child.wait(timeout=10)
                (update_root / 'rollout-continue').touch()
                start_worker('rolling-accounts')

                def rollout_settled():
                    """读取全部后台账号的实际结果。@return 已收口的账号状态。"""
                    pending = status().get('account_rollout')
                    return pending if pending and all(item['state'] not in ('queued', 'updating') for item in pending['accounts']) else None

                batch = wait_for(rollout_settled, '账号后台更新未结束')
                assert {item['name']: item['state'] for item in batch['accounts']} == {
                    'synthetic-running': 'updated', 'synthetic-second': 'needs_check', 'synthetic-slow': 'updated'}, batch
                failed = next(item for item in batch['accounts'] if item['state'] == 'needs_check')
                response = request('POST', f"/runtime/api/system-updates/operations/{batch['operation_id']}/retry-account",
                    json={'environment_id': failed['environment_id'], 'expected_revision': status()['revision']})
                assert response.status_code == 202, response.text[:512]
                batch = wait_for(rollout_settled, '单个账号重试未收口')
                assert all(item['state'] == 'updated' for item in batch['accounts']), batch
                passed('准备回执在重启后保留，旧账号继续接单，账号故障隔离并重试', account_rollout=batch)
                passed('离线节点独立于中央切换，真实悬挂请求中断且恢复准入', operation=result,
                    admission_seconds=(datetime.fromisoformat(result['admission_reopened_at'])
                        - datetime.fromisoformat(result['admission_blocked_at'])).total_seconds())
                resumed = time.monotonic()
                os.killpg(node_process.pid, signal.SIGCONT)
                assert request('POST', '/runtime/api/nodes/synchronize').status_code == 202
                wait_for(lambda: prepared_node(node['id'], releases[2]['control']['release']), '独立节点未完成换版')
                passed('慢节点恢复后沿同一配置独立换版', node_id=node['id'], seconds_after_resume=time.monotonic() - resumed)
            else:
                submit(2)
                result = wait_for(finished, '账号组件重建未结束')
            assert result['phase'] == 'succeeded', result
            after_accounts = account_rows()
            assert after_accounts[0]['generation'] > before_accounts[0]['generation']
            assert all(after_accounts[0][key] != before_accounts[0][key]
                for key in ('container_id', 'sender_container_id', 'network_container_id'))
            assert after_accounts[0]['fingerprint_json'] == before_accounts[0]['fingerprint_json']
            assert all(client.containers.get(after_accounts[0][key]).name.startswith('flower2api-')
                for key in ('container_id', 'sender_container_id', 'network_container_id'))
            assert after_accounts[-1] == before_accounts[-1]
            assert all(row['generation'] > before['generation'] for row, before in zip(after_accounts[:-1], before_accounts[:-1]))
            passed('真实账号组件按需重建与停止环境保留', operation=result)
            if native_root:
                check_native(2, 'upgraded')
            if candidate:
                with closing(sqlite3.connect(data / 'bench/db.sqlite')) as database, database:
                    database.execute("INSERT INTO topics(no,title) VALUES(-91212,'migration-later-business')")
            submit(1, 'rollback')
            result = wait_for(finished, '显式回退未结束')
            assert result['phase'] == 'succeeded', result
            assert status()['current_release'] == releases[1]['release']
            if native_root:
                check_native(1, 'rollback')
            if candidate:
                with closing(sqlite3.connect(data / 'bench/db.sqlite')) as database, database:
                    assert database.execute("SELECT 1 FROM topics WHERE no=-91212 AND title='migration-later-business'").fetchone()
                start_worker('first-database-crash')
                interrupted = submit(2)
                wait_for(lambda: child.poll() == 93, '第一库迁移后故障进程未退出')
                assert read_gate(update_root / 'gate', deployment)['phase'] == 'blocked'
                receipt = strict_json(safe_read(update_root / 'operations' / interrupted['operation_id'] / 'operation.json'))
                assert set(receipt['database_migrations']) == {'bench'}, receipt['database_migrations']
                assert receipt['database_migrations']['bench']['state'] == 'completed'
                start_worker()
                recovery = wait_for(finished, '第一库迁移中断恢复未结束')
                assert recovery['phase'] == 'restored', recovery
                with closing(sqlite3.connect(data / 'bench/db.sqlite')) as database, database:
                    assert database.execute("SELECT 1 FROM topics WHERE no=-91212 AND title='migration-later-business'").fetchone()
                assert read_gate(update_root / 'gate', deployment)['phase'] == 'idle'
                passed('第一库完成后进程掉电，双库与后来写入一起恢复', operation=recovery)
            passed('正式后继版本回退新基线并保留后来业务数据', operation=result)
            start_worker('health')
            submit(2)
            result = wait_for(finished, '候选失败恢复未结束')
            assert result['phase'] == 'restored', result
            assert status()['current_release'] == releases[1]['release']
            assert read_gate(update_root / 'gate', deployment)['phase'] == 'idle'
            passed('候选验收失败后真实控制服务恢复', operation=result)
            if candidate:
                start_worker('restoring-crash')
                submit(2)
                wait_for(lambda: child.poll() == 94, '原程序恢复启动后故障进程未退出')
                assert read_gate(update_root / 'gate', deployment)['phase'] == 'blocked'
                start_worker()
                result = wait_for(finished, '原程序恢复启动后重启续接未结束')
                assert result['phase'] == 'restored', result
                passed('双库恢复完成且原程序启动后掉电，重启继续同一恢复', operation=result)
            start_worker('partial-account')
            submit(2)
            result = wait_for(finished, '账号部分重建失败恢复未结束')
            assert result['phase'] == 'restored', result
            assert account_rows()[0]['state'] == 'ready'
            assert account_rows()[-1]['state'] == 'stopped'
            assert status()['current_release'] == releases[1]['release']
            passed('真实账号缺失部分角色后恢复原镜像和身份', operation=result)
            start_worker('switched-crash')
            submit(3)
            wait_for(lambda: child.poll() == 92, '切换后故障进程未退出')
            assert read_gate(update_root / 'gate', deployment)['phase'] == 'blocked'
            start_worker()
            result = wait_for(finished, '独立执行器重启恢复未结束')
            assert result['phase'] == 'restored', result
            assert status()['current_release'] == releases[1]['release']
            passed('实际切换后进程中断与持久恢复', operation=result)
            retained = client.containers.create(releases[0]['account']['reference'], ['-c', 'pass'], entrypoint='python',
                network_mode='none', labels={'vibebench.product': 'v3', 'vibebench.deployment': deployment,
                    'vibebench.role': 'retention-proof'})
            submit(3)
            result = wait_for(finished, '保留策略验证的最终安装未结束')
            assert result['phase'] == 'succeeded', result
            # 恢复接单后回收异步落盘，等待后台回收回执写入同一操作记录再核对。
            result = wait_for(lambda: (op := status()['operation']) if status()['operation'] and status()['operation'].get('cleanup') else None,
                '保留策略验证的后台回收未完成')
            if candidate:
                snapshots = result['cleanup']['database_snapshots']
                assert snapshots['retained_groups'] == 2 and snapshots['preserved_unverified_groups'] == 0, snapshots
            assert releases[0]['account']['reference'] in result['cleanup']['retained']
            retained.remove()
            installed = strict_json(safe_read(update_root / 'state.json'))
            policy = strict_json(safe_read(update_root / 'policy.json'))
            cleaned = HostDeployment(policy).cleanup(installed['current'], installed['history'], [])
            assert releases[0]['account']['reference'] in cleaned['removed'], cleaned
            for installation in [installed['current'], *installed['history'][:2]]:
                for entry in installation['selection'].values():
                    client.images.get(entry['reference'])
            passed('真实容器引用保护、最近两个完整组合保留和精确旧镜像回收', cleanup=cleaned)
            report = {'deployment': deployment, 'scenes': results, 'real_model_calls': 0}
            atomic_json(output / 'results.json', report)
            return report
        except BaseException as failure:
            facts = []
            # 多账号具有同名角色；逐容器保留证据，避免角色字典覆盖实际失败的发送器。
            for container in client.containers.list(all=True, filters={'label': [
                    'vibebench.product=v3', 'vibebench.deployment=' + deployment]}):
                logs = container.logs(tail=70).decode(errors='replace')
                for key_name in ('V3_ADMIN_PASSWORD', 'V3_INTERNAL_TOKEN', 'V3_SESSION_SECRET'):
                    if values.get(key_name):
                        logs = logs.replace(values[key_name], '[已脱敏]')
                facts.append({'role': container.labels.get('vibebench.role'),
                    'environment_id': container.labels.get('vibebench.environment'),
                    'logs': logs, 'state': container.attrs.get('State')})
            diagnostic = root / 'updates/worker-error.json'
            state = strict_json(safe_read(update_root / 'state.json')) if (update_root / 'state.json').exists() else {}
            last = update_root / 'operations' / state['last_operation'] / 'operation.json' if state.get('last_operation') else None
            launch_error = getattr(failure, 'stderr', b'') or b''
            launch_error = launch_error.decode(errors='replace') if isinstance(launch_error, bytes) else launch_error
            for key_name in ('V3_ADMIN_PASSWORD', 'V3_INTERNAL_TOKEN', 'V3_SESSION_SECRET'):
                if values.get(key_name):
                    launch_error = launch_error.replace(values[key_name], '[已脱敏]')
            atomic_json(output / 'failure.json', {'scenes': results, 'containers': facts,
                'launch_error': launch_error[-8000:],
                'worker_error': strict_json(diagnostic.read_bytes()) if diagnostic.exists() else None,
                'operation': strict_json(safe_read(last)) if last and last.exists() else None,
                'active_operation': state.get('active_operation'),
                'host_errors': {name: strict_json((update_root / name).read_bytes()) for name in
                    ('switch-error.json', 'restore-error.json') if (update_root / name).exists()}})
            raise
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait(timeout=10)
            if node_process is not None and node_process.poll() is None:
                os.killpg(node_process.pid, signal.SIGCONT)
                node_process.terminate()
                node_process.wait(timeout=10)
            clean_fixture_deployment(client, deployment)
            for reference in references:
                try:
                    client.images.remove(reference)
                except docker.errors.ImageNotFound:
                    pass
            client.close()
            session.close()


def main() -> None:
    """提供隔离验收入口与内部子进程入口。@return None。"""
    parser = argparse.ArgumentParser(description='隔离 Docker 验证平台在线安装、回退和进程恢复')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--retention-only', action='store_true', help='只执行独立真实镜像保留与回收场景')
    parser.add_argument('--gateway-binary', type=Path, default=source_path(REPO, 'cc2api/target/release/claude-code-gateway'),
        help='启用v3-verification并兼容测试底座glibc的隔离网关二进制')
    parser.add_argument('--sender-binary', type=Path, default=source_path(REPO, 'sender/target/release/account-sender'),
        help='启用v3-verification并兼容测试底座glibc的隔离发送器二进制')
    parser.add_argument('--native-runtime-root', type=Path, help='已验收293-a 制品目录')
    parser.add_argument('--native-history-control', help='提供双版路由与编排器的历史控制镜像，缺省使用 control-base')
    parser.add_argument('--native-history-account', help='含真实 280、293 及旧 sender 的历史账号镜像，缺省使用 account-base')
    parser.add_argument('--native-history-source', type=Path, help='双版历史镜像对应源码，缺省从镜像提交本地导出')
    parser.add_argument('--native-transition-only', action='store_true', help='仅执行签名双版基线→单版→双版回退演练')
    parser.add_argument('--control-base', help='隔离旧版控制镜像')
    parser.add_argument('--account-base', help='隔离旧版账号镜像')
    parser.add_argument('--migration-manifest', type=Path, help='使用真实旧/新镜像验收迁移底座接入及故障恢复')
    parser.add_argument('--fast-transition', action='store_true', help='验收首次兼容换版、推理关断和离线节点恢复')
    parser.add_argument('--tui-install', nargs=2, type=Path, metavar=('OLD_BINARIES', 'CLI_DIRECTORY'),
        help='从明确指定的 v1.51.0 正式底座演练本机及 SSH 上带旧 V2 工具回执的首次安装')
    parser.add_argument('--tui-install-chain', action='store_true', help='配合 --tui-install，在连续两次换版后回填最早原组')
    parser.add_argument('--tui-install-reuse-account', action='store_true', help='配合 --tui-install-chain，第二次复用账号镜像')
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--fixed-host', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--policy', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--fault', choices=('health', 'switched-crash', 'partial-account', 'first-database-crash', 'restoring-crash', 'rolling-accounts'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args.policy, args.fault, fixed_host=args.fixed_host)
        return
    if not args.output:
        parser.error('需要 --output 脱敏证据目录')
    if args.tui_install_chain and not args.tui_install:
        parser.error('--tui-install-chain 需要 --tui-install')
    if args.tui_install_reuse_account and not args.tui_install_chain:
        parser.error('--tui-install-reuse-account 需要 --tui-install-chain')
    if args.retention_only:
        report = verify_retention(args.output)
        print(json.dumps({'passed': report['passed'], 'real_model_calls': 0}, ensure_ascii=False))
        return
    report = verify(args.output, args.gateway_binary, args.sender_binary, args.migration_manifest, args.native_runtime_root,
        args.control_base, args.account_base, fast_transition=args.fast_transition,
        native_history_control=args.native_history_control, native_history_account=args.native_history_account,
        native_history_source=args.native_history_source, native_transition_only=args.native_transition_only,
        tui_install_inputs=tuple(path.resolve() for path in args.tui_install) if args.tui_install else None,
        tui_install_chain=args.tui_install_chain, tui_install_reuse_account=args.tui_install_reuse_account)
    print(json.dumps({'passed': len(report['scenes']), 'real_model_calls': 0}, ensure_ascii=False))


if __name__ == '__main__':
    main()
