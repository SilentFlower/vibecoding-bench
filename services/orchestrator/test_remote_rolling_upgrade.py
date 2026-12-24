"""验证 Wave 3 远端节点预热放行、热换 node-control、v3-network-guard 刷新、逐号滚动与宿主唯一写入闭环。"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from account_update_identity import compatible_account_origin
from agy_placement import AgyPlacement
from cluster_service import ClusterService
from cluster_store import ClusterStore
from cluster_synchronization import NodeSynchronization, NodeSynchronizationWait
from cluster_transport import NodeTransport, NodeTransports
from database_migrations import apply_migrations
from runtime_files import atomic_json
from system_update_rollout import (
    REMOTE_NODE_COMPLETED_PATH,
    build_node_rollout_record,
    notify_remote_node_completed,
    remote_node_environment_rollout,
    remote_node_rollout,
    rollout_path,
)


class _FakeContainer:
    """模拟远端 Docker 容器以核对控制容器热换、网络白名单刷新与账号容器零中断。"""

    def __init__(self, cid: str, name: str, image_id: str, labels: dict, *,
                 status: str = 'running', ip: str = '10.9.0.2', network: str = 'net-1',
                 env: list[str] | None = None, data_root: str = '/node-data') -> None:
        self.id = cid
        self.name = name
        self.status = status
        self.labels = dict(labels)
        self.stopped = 0
        self.started = 0
        self.removed = False
        self.exec_calls: list[tuple[list[str], dict | None]] = []
        self.attrs = {
            'Image': image_id,
            'Config': {'Labels': dict(labels), 'Env': list(env or [])},
            'Mounts': [{'Destination': '/data', 'Source': data_root, 'RW': True}],
            'State': {'Running': status == 'running', 'Pid': 123 if status == 'running' else 0},
            'NetworkSettings': {'Networks': {network: {'IPAddress': ip}}},
        }

    def reload(self) -> None:
        self.attrs['State']['Running'] = self.status == 'running'
        self.attrs['State']['Pid'] = 123 if self.status == 'running' else 0

    def stop(self, timeout: int = 5) -> None:
        self.stopped += 1
        self.status = 'exited'
        self.reload()

    def start(self) -> None:
        self.started += 1
        self.status = 'running'
        self.reload()

    def rename(self, new_name: str) -> None:
        self.name = new_name

    def remove(self) -> None:
        self.removed = True

    def exec_run(self, cmd: list[str], environment: dict | None = None):
        self.exec_calls.append((list(cmd), dict(environment) if environment else None))
        return SimpleNamespace(exit_code=0, output=b'')


class _FakeRemoteDocker:
    """最小内存 Docker 替身，按名称/ID/标签精确跟踪容器与网络。"""

    def __init__(self, network_name: str, gateway_ip: str = '10.9.0.1') -> None:
        self._containers: list[_FakeContainer] = []
        self._images: dict[str, SimpleNamespace] = {}
        self._network = SimpleNamespace(
            name=network_name,
            attrs={'IPAM': {'Config': [{'Gateway': gateway_ip}]}},
        )
        self.containers = SimpleNamespace(get=self._get_container, list=self._list_containers)
        self.images = SimpleNamespace(get=self._get_image)
        self.networks = SimpleNamespace(get=lambda _name: self._network)

    def add_container(self, container: _FakeContainer) -> None:
        self._containers.append(container)

    def add_image(self, ref: str, image_id: str, labels: dict) -> SimpleNamespace:
        img = SimpleNamespace(id=image_id, attrs={'Id': image_id, 'Config': {'Labels': dict(labels)}})
        self._images[ref] = img
        self._images[image_id] = img
        return img

    def _get_container(self, key: str) -> _FakeContainer:
        from docker.errors import NotFound
        for item in self._containers:
            if not item.removed and (item.id == key or item.name == key):
                return item
        raise NotFound(key)

    def _list_containers(self, *, all: bool = False, filters: dict | None = None) -> list[_FakeContainer]:
        filters = filters or {}
        want_labels = filters.get('label') or []
        out = []
        for item in self._containers:
            if item.removed:
                continue
            if not all and item.status != 'running':
                continue
            ok = True
            for expr in want_labels:
                k, _, v = expr.partition('=')
                if item.labels.get(k) != v:
                    ok = False
                    break
            if ok:
                out.append(item)
        return out

    def _get_image(self, key: str) -> SimpleNamespace:
        return self._images[key]


class RemoteRollingUpgradeTests(unittest.TestCase):
    """实测 Wave 3 远端预热放行、热换控制容器、防火墙白名单刷新、单号滚动与宿主更新器唯一写入。"""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.gate = self.tmp / 'gate'
        self.gate.mkdir(mode=0o700)
        self.sock_dir = self.tmp / 'sock'
        self.sock_dir.mkdir(mode=0o700)
        self.db_path = self.tmp / 'bench.sqlite'
        conn = self._db()
        try:
            apply_migrations(conn)
        finally:
            conn.close()
        self.deployment = 'dep-rolling'
        self.node_key = 'a' * 32
        self.env_cc = 'c' * 32
        self.env_agy = 'd' * 32
        self.old_rel = 'ci-100-1'
        self.new_rel = 'ci-200-1'

    def _db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_standard_node_rollout_passes_account_update_identity_verification(self) -> None:
        """节点侧复用标准 account-rollout 格式，直接通过 account_update_identity.compatible_account_origin 核验。"""
        image_id = 'sha256:' + '1' * 64
        origin = {
            'schema_version': 1,
            'environment_id': self.env_cc,
            'release': self.old_rel,
            'reference': f'ghcr.io/silentflower/flower2api-account:v3-{self.old_rel}',
            'image_id': image_id,
            'protocol': 1,
        }
        roles = {'cli': 'cid-cli', 'network': 'cid-net', 'sender': 'cid-snd'}
        record = build_node_rollout_record(
            self.deployment,
            'op-1',
            'ep-1',
            self.new_rel,
            self.new_rel,
            'sha256:' + '2' * 64,
            {
                self.env_cc: {
                    'account_id': 7,
                    'gateway_account_id': 70,
                    'generation': 3,
                    'origin': origin,
                    'roles': roles,
                }
            },
        )
        atomic_json(rollout_path(self.gate, self.new_rel), record)
        env_root = self.tmp / 'env-cc'
        (env_root / 'runtime').mkdir(parents=True)
        atomic_json(env_root / 'runtime/account-image.json', origin)
        runtime = SimpleNamespace(
            deployment=self.deployment,
            release_id=self.new_rel,
            account_release_id=self.new_rel,
            _root=lambda _row: env_root,
        )
        row = {
            'environment_id': self.env_cc,
            'account_id': 7,
            'generation': 3,
            'state': 'ready',
            'container_id': 'cid-cli',
            'network_container_id': 'cid-net',
            'sender_container_id': 'cid-snd',
        }
        with patch.dict(os.environ, {'V3_UPDATE_GATE_DIR': str(self.gate)}):
            verified = compatible_account_origin(runtime, row, 70)
        self.assertEqual(origin, verified)

    def test_host_updater_sole_writer_stages_and_removes_remote_nodes_via_unix_socket(self) -> None:
        """宿主更新器在 stage_local_rollout 登记 remote_nodes，经 updater.sock 收到完成回执后原子移除。"""
        import system_update_host
        import system_updater

        data_dir = self.tmp / 'host-data'
        (data_dir / 'bench').mkdir(parents=True)
        policy = {
            'schema_version': 2,
            'deployment': self.deployment,
            'data_root': str(data_dir),
            'update_root': str(self.tmp / 'upd'),
            'compose_file': str(self.tmp / 'compose.yml'),
        }
        host = system_update_host.HostDeployment.__new__(system_update_host.HostDeployment)
        host.policy = policy
        host.data = data_dir
        host.gate = self.gate
        host.verify_images = Mock(return_value={
            'account': {'Id': 'sha256:' + '3' * 64, 'Config': {'Labels': {}}},
            'control': {'Id': 'sha256:' + '4' * 64, 'Config': {'Labels': {}}},
        })

        operation = {
            'operation_id': '11111111-1111-1111-1111-111111111111',
            'epoch': '22222222-2222-2222-2222-222222222222',
            'action': 'install',
            'rolling_accounts': True,
            'original': {'selection': {
                'control': {'release': self.old_rel, 'reference': f'img-ctrl:{self.old_rel}'},
                'account': {'release': self.old_rel, 'reference': f'img-acct:{self.old_rel}'},
            }},
            'before': {
                'nodes': [{
                    'id': 2,
                    'node_key': self.node_key,
                    'revision': 5,
                    'preparation': {'state': 'prepared', 'release': self.old_rel, 'account_release': self.old_rel},
                }],
                'environments': [{
                    'environment_id': self.env_agy,
                    'account_id': None,
                    'gateway_account_id': 29,
                    'platform': 'antigravity',
                    'generation': 4,
                    'state': 'ready',
                    'node_kind': 'ssh',
                    'node_id': 2,
                    'origin': {'release': self.old_rel, 'image_id': 'sha256:' + '5' * 64, 'protocol': 1},
                    'roles': {'cli': {'id': 'c1'}, 'network': {'id': 'n1'}, 'sender': {'id': 's1'}},
                }],
            },
        }
        selected = {'selection': {
            'control': {'release': self.new_rel, 'reference': f'img-ctrl:{self.new_rel}'},
            'account': {'release': self.new_rel, 'reference': f'img-acct:{self.new_rel}'},
        }}
        host.stage_local_rollout(operation, selected)
        with patch.dict(os.environ, {
            'V3_UPDATE_GATE_DIR': str(self.gate),
            'V3_DEPLOYMENT_ID': self.deployment,
            'V3_RELEASE': self.new_rel,
            'V3_ACCOUNT_RELEASE': self.new_rel,
        }):
            node_entry = remote_node_rollout(None, self.node_key)
            self.assertIsNotNone(node_entry)
            self.assertEqual(self.old_rel, node_entry['previous_control_release'])
            env_entry = remote_node_environment_rollout(None, self.node_key, self.env_agy)
            self.assertEqual(29, env_entry['gateway_account_id'])
            self.assertEqual('agy', env_entry['kind'])
            self.assertEqual(self.old_rel, env_entry['release_id'])

        # 起真实 Unix domain socket UpdateServer，验证编排经 updater.sock 报送完成回执并移除 remote_nodes。
        token = 'f' * 64
        (self.sock_dir / 'token').write_text(token)
        (self.sock_dir / 'token').chmod(0o600)
        sock_path = self.sock_dir / 'updater.sock'
        engine = SimpleNamespace(
            lock=threading.Lock(),
            complete_remote_node_rollout=lambda body: host.complete_remote_node_rollout(body),
        )
        server = system_updater.UpdateServer(str(sock_path), system_updater.UpdateHTTPHandler)
        server.engine = engine
        server.token = token
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {'V3_UPDATE_SOCKET_DIR': str(self.sock_dir)}):
                ok = notify_remote_node_completed(self.deployment, self.node_key, self.new_rel)
            self.assertTrue(ok)
        finally:
            server.shutdown()
            server.server_close()

        with patch.dict(os.environ, {
            'V3_UPDATE_GATE_DIR': str(self.gate),
            'V3_DEPLOYMENT_ID': self.deployment,
            'V3_RELEASE': self.new_rel,
            'V3_ACCOUNT_RELEASE': self.new_rel,
        }):
            self.assertIsNone(remote_node_rollout(None, self.node_key))

    def test_cross_version_prewarm_admission_and_switching_control_binding_reuse(self) -> None:
        """预热与 switching_control 阶段跨版本 CC/AGY 均零 503 放行，并直接复用运行中隧道不调 node-control。"""
        store = ClusterStore(self._db, threading.RLock())
        svc = ClusterService(store, self.tmp / 'cluster', Mock(), self.tmp / 'transports')
        conn = self._db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        self.node_key, 'remote-1', 'ssh', 1,
                        json.dumps({'host': '1.2.3.4', 'data_root': '/node-data'}),
                        json.dumps({'state': 'preparing', 'phase': 'switching_control',
                                    'release': self.old_rel, 'current_release': self.old_rel}),
                        3, time.time(),
                    ),
                )
                node_id = conn.execute("SELECT id FROM cluster_nodes WHERE node_key=?", (self.node_key,)).fetchone()[0]
                conn.execute(
                    "INSERT INTO accounts(id,name,profile_path,cc2api_account_id) VALUES(?,?,?,?)",
                    (11, 'cc11', 'profiles/cc11', 110),
                )
                conn.execute(
                    "INSERT INTO account_environments(environment_id,account_id,name,fingerprint_json,generation,state,isolation_version) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (self.env_cc, 11, 'cc11', '{}', 2, 'ready', 2),
                )
                conn.execute(
                    "UPDATE account_node_assignments SET node_id=?, revision=?, phase=? WHERE account_id=?",
                    (node_id, 4, 'ready', 11),
                )
        finally:
            conn.close()

        rollout_rec = {
            'schema_version': 1,
            'deployment': self.deployment,
            'operation_id': 'op-prewarm',
            'epoch': 'ep-prewarm',
            'control_release': self.new_rel,
            'account_release': self.new_rel,
            'target_image_id': 'sha256:' + '9' * 64,
            'environments': {},
            'stopped_environments': {},
            'rebuilt_environments': {},
            'tui_install_nodes': {},
            'remote_nodes': {
                self.node_key: {
                    'node_id': node_id,
                    'node_key': self.node_key,
                    'revision': 3,
                    'previous_control_release': self.old_rel,
                    'previous_account_release': self.old_rel,
                    'environments': {
                        self.env_cc: {
                            'account_id': 11,
                            'gateway_account_id': 110,
                            'kind': 'claude',
                            'generation': 2,
                            'release_id': self.old_rel,
                            'image_id': 'sha256:' + '8' * 64,
                            'roles': {},
                        }
                    },
                }
            },
        }
        atomic_json(self.gate / 'admission.json', {
            'schema_version': 1,
            'deployment': self.deployment,
            'operation_id': None,
            'epoch': '11111111-1111-1111-1111-111111111111',
            'phase': 'idle',
            'target_release': None,
            'revision': '22222222-2222-2222-2222-222222222222',
            'created_at': '2026-12-23T00:00:00Z',
        })
        atomic_json(rollout_path(self.gate, self.new_rel), rollout_rec)
        runtime = SimpleNamespace(
            deployment=self.deployment,
            release_id=self.new_rel,
            account_release_id=self.new_rel,
            environment_lock=lambda _eid: nullcontext(),
            _row=lambda name, aid, tz=None: {'environment_id': self.env_cc, 'generation': 2, 'fingerprint_json': '{}'},
        )
        svc.synchronization = SimpleNamespace(runtime=runtime, wake=Mock())
        fake_conn = SimpleNamespace(tunnel_alive=lambda _eid: True)
        svc.transports = NodeTransports(store, connection=lambda _nid: fake_conn, account_admitted=svc.node_account_admitted)
        secret = 's' * 40
        svc.transports.register(NodeTransport(
            node_id, self.node_key, 11, self.env_cc, 4, 2,
            self.tmp / 'sender.sock', secret, gateway_account_id=110, release_id=self.old_rel,
        ))
        svc.deliver_preparation = Mock(side_effect=AssertionError('热换窗命中存活绑定不得调用 node-control'))

        with patch.dict(os.environ, {
            'V3_UPDATE_GATE_DIR': str(self.gate),
            'V3_DEPLOYMENT_ID': self.deployment,
            'V3_RELEASE': self.new_rel,
            'V3_ACCOUNT_RELEASE': self.new_rel,
        }):
            node_row = store.get(node_id)
            self.assertTrue(svc.node_account_admitted(
                node_row, kind='claude', account_id=11, environment_id=self.env_cc, target_release=self.new_rel
            ))
            account = {'id': 11, 'name': 'cc11', 'profile_path': 'profiles/cc11', 'cc2api_account_id': 110}
            binding = svc._prepare_remote(account, runtime, Mock(), 'q', cli_only=False)
            self.assertEqual(self.old_rel, binding['release_id'])
            self.assertEqual(secret, binding['secret'])
            svc.deliver_preparation.assert_not_called()
            # NodeTransports.acquire 对匹配 remote_nodes 的旧版推理流同样 0 拦截。
            entry = svc.transports.acquire(
                self.node_key, self.env_cc, 4, 'Bearer ' + secret, path='internal/send'
            )
            svc.transports.end(entry)

    def test_rolling_control_only_hot_swap_refreshes_guard_skips_rebuilds_and_wakes_immediately(self) -> None:
        """账号镜像内容不变时：热换 node-control + 刷新 v3-network-guard，0 账号容器重建，且 wake_synchronization 毫秒级唤醒。"""
        from cluster_deployment import node_container_name, node_network_name

        store = ClusterStore(self._db, threading.RLock())
        svc = ClusterService(store, self.tmp / 'cluster2', Mock(), self.tmp / 'transports2')
        conn = self._db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        self.node_key, 'remote-2', 'ssh', 1,
                        json.dumps({'host': '1.2.3.4', 'data_root': '/node-data'}),
                        json.dumps({'state': 'prepared', 'release': self.old_rel, 'account_release': self.old_rel}),
                        1, time.time(),
                    ),
                )
                node_id = conn.execute("SELECT id FROM cluster_nodes WHERE node_key=?", (self.node_key,)).fetchone()[0]
        finally:
            conn.close()

        net_name = node_network_name(self.deployment, self.node_key)
        ctrl_name = node_container_name(self.deployment, self.node_key)
        remote = _FakeRemoteDocker(net_name, gateway_ip='10.9.0.1')
        acct_img = remote.add_image(
            f'acct:{self.old_rel}', 'sha256:' + 'a' * 64,
            {'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': self.old_rel,
             'vibebench.account-content-sha256': 'same-content-sha'},
        )
        new_acct_img = remote.add_image(
            f'acct:{self.new_rel}', 'sha256:' + 'b' * 64,
            {'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': self.new_rel,
             'vibebench.account-content-sha256': 'same-content-sha'},
        )
        new_ctrl_img = remote.add_image(
            f'ctrl:{self.new_rel}', 'sha256:' + 'c' * 64,
            {'vibebench.product': 'v3', 'vibebench.role': 'control', 'vibebench.release': self.new_rel,
             'vibebench.remote-node-rolling': '1'},
        )
        old_ctrl = _FakeContainer(
            'cid-ctrl-old', ctrl_name, 'sha256:' + '0' * 64,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': self.node_key, 'vibebench.role': 'node-control',
             'vibebench.release': self.old_rel},
            ip='10.9.0.10', network=net_name,
            env=[f'V3_ACCOUNT_RELEASE={self.old_rel}', f'V3_ACCOUNT_IMAGE=acct:{self.old_rel}'],
        )
        running_net = _FakeContainer(
            'cid-acct-net', 'acct-net-1', acct_img.id,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': self.node_key, 'vibebench.role': 'account-network',
             'vibebench.environment': self.env_cc, 'vibebench.release': self.old_rel},
            ip='10.9.0.21', network=net_name,
        )
        running_snd = _FakeContainer(
            'cid-acct-snd', 'acct-snd-1', acct_img.id,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': self.node_key, 'vibebench.role': 'account-sender',
             'vibebench.environment': self.env_cc, 'vibebench.release': self.old_rel},
            ip='10.9.0.22', network=net_name,
        )
        remote.add_container(old_ctrl)
        remote.add_container(running_net)
        remote.add_container(running_snd)

        node_commands: list[str] = []
        fake_node = SimpleNamespace(
            private=self.tmp / 'node-priv',
            _command=lambda cmd, data=b'', timeout=10, maximum_output=1024: (node_commands.append(cmd), '{}')[1],
            agent_health=lambda _n: {'protocol': 1, 'node_key': self.node_key, 'release': self.new_rel, 'state': 'ready'},
        )
        fake_node.private.mkdir(parents=True)
        svc.connection = lambda _nid: fake_node
        svc.docker = lambda _nid: remote

        runtime = SimpleNamespace(deployment=self.deployment, release_id=self.new_rel, account_release_id=self.new_rel)
        sync = NodeSynchronization(svc, runtime, Mock(), lambda _a: 'q')
        svc.synchronization = sync

        # 核对 wake_synchronization() 毫秒级唤醒。
        woke = threading.Event()
        def waiter():
            sync.wakeup.wait(10)
            woke.set()
        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        t0 = time.monotonic()
        svc.wake_synchronization()
        self.assertTrue(woke.wait(1.0))
        self.assertLess(time.monotonic() - t0, 0.5)

        def fake_prepare(_nid, _rev, *, prefetched=None, allow_running_accounts=False):
            self.assertTrue(allow_running_accounts)
            new_ctrl = _FakeContainer(
                'cid-ctrl-new', ctrl_name, new_ctrl_img.id,
                {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
                 'vibebench.cluster-node': self.node_key, 'vibebench.role': 'node-control',
                 'vibebench.release': self.new_rel},
                ip='10.9.0.11', network=net_name,
                env=[f'V3_ACCOUNT_RELEASE={self.new_rel}', f'V3_ACCOUNT_IMAGE=acct:{self.new_rel}'],
            )
            remote.add_container(new_ctrl)
            return {'state': 'prepared', 'release': self.new_rel, 'account_release': self.new_rel, 'container_id': new_ctrl.id}

        installer = SimpleNamespace(
            release=self.new_rel,
            account_release=self.new_rel,
            prefetch_images=lambda _node, record=None: (self.new_rel, new_ctrl_img, new_acct_img),
            prepare=fake_prepare,
        )
        sync._preload_node_cli = Mock()
        sync._prepare_tui_kernel = Mock()
        sync._apply_tui_kernel = Mock()
        with patch('cluster_synchronization.notify_remote_node_completed') as notified:
            result = sync.install(installer, node_id, 1)

        self.assertEqual('ready', result['phase'])
        self.assertEqual(self.new_rel, result['current_release'])
        # 账号容器严格 0 停机、0 重建！
        self.assertEqual(0, running_net.stopped)
        self.assertEqual(0, running_snd.stopped)
        # account-network 的 v3-network-guard 已用新 node-control IP 10.9.0.11 刷新！
        self.assertEqual(1, len(running_net.exec_calls))
        cmd, env = running_net.exec_calls[0]
        self.assertEqual(['python3', '/usr/local/bin/v3-network-guard'], cmd)
        self.assertEqual(['10.9.0.1', '10.9.0.11'], json.loads(env['V3_MANAGEMENT_ADDRESSES']))
        # 已清理节点 rollout 并通知宿主移除中央 remote_nodes。
        notified.assert_called_once_with(self.deployment, self.node_key, self.new_rel)
        sync._apply_tui_kernel.assert_called_once()

    def test_rolling_skips_busy_account_defers_tui_kernel_and_rolls_back_control_on_swap_failure(self) -> None:
        """需重建账号镜像时：单号滚动跳过忙碌号先滚空闲号，全部旧 sender 收口后再 _apply_tui_kernel；热换失败还原旧控制与防火墙。"""
        from cluster_deployment import node_container_name, node_network_name

        store = ClusterStore(self._db, threading.RLock())
        svc = ClusterService(store, self.tmp / 'cluster3', Mock(), self.tmp / 'transports3')
        conn = self._db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        self.node_key, 'remote-3', 'ssh', 1,
                        json.dumps({'host': '1.2.3.4', 'data_root': '/node-data'}),
                        json.dumps({'state': 'prepared', 'release': self.old_rel, 'account_release': self.old_rel}),
                        1, time.time(),
                    ),
                )
                node_id = conn.execute("SELECT id FROM cluster_nodes WHERE node_key=?", (self.node_key,)).fetchone()[0]
        finally:
            conn.close()

        net_name = node_network_name(self.deployment, self.node_key)
        ctrl_name = node_container_name(self.deployment, self.node_key)
        remote = _FakeRemoteDocker(net_name, gateway_ip='10.9.0.1')
        old_acct_img = remote.add_image(
            f'acct:{self.old_rel}', 'sha256:' + 'a' * 64,
            {'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': self.old_rel,
             'vibebench.account-content-sha256': 'sha-v1'},
        )
        new_acct_img = remote.add_image(
            f'acct:{self.new_rel}', 'sha256:' + 'b' * 64,
            {'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': self.new_rel,
             'vibebench.account-content-sha256': 'sha-v2'},
        )
        new_ctrl_img = remote.add_image(
            f'ctrl:{self.new_rel}', 'sha256:' + 'c' * 64,
            {'vibebench.product': 'v3', 'vibebench.role': 'control', 'vibebench.release': self.new_rel,
             'vibebench.remote-node-rolling': '1'},
        )
        old_ctrl = _FakeContainer(
            'cid-ctrl-old-3', ctrl_name, 'sha256:' + '0' * 64,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': self.node_key, 'vibebench.role': 'node-control',
             'vibebench.release': self.old_rel},
            ip='10.9.0.10', network=net_name,
            env=[f'V3_ACCOUNT_RELEASE={self.old_rel}', f'V3_ACCOUNT_IMAGE=acct:{self.old_rel}'],
        )
        running_net = _FakeContainer(
            'cid-acct-net-3', 'acct-net-3', old_acct_img.id,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': self.node_key, 'vibebench.role': 'account-network',
             'vibebench.environment': self.env_agy, 'vibebench.release': self.old_rel},
            ip='10.9.0.21', network=net_name,
        )
        remote.add_container(old_ctrl)
        remote.add_container(running_net)

        fake_node = SimpleNamespace(
            private=self.tmp / 'node-priv-3',
            _command=lambda cmd, data=b'', timeout=10, maximum_output=1024: '{}',
            agent_health=lambda _n: {'protocol': 1, 'node_key': self.node_key, 'release': self.old_rel, 'state': 'ready'},
            agy_environment=Mock(return_value={'phase': 'fenced', 'operation_id': 'op'}),
        )
        fake_node.private.mkdir(parents=True)
        svc.connection = lambda _nid: fake_node
        svc.docker = lambda _nid: remote
        runtime = SimpleNamespace(deployment=self.deployment, release_id=self.new_rel, account_release_id=self.new_rel)
        gateway = Mock()
        sync = NodeSynchronization(svc, runtime, gateway, lambda _a: 'q')
        sync._preload_node_cli = Mock()
        sync._prepare_tui_kernel = Mock()
        sync._apply_tui_kernel = Mock()
        sync._rows = Mock(return_value=[])
        sync._agy_rows = Mock(return_value=[])

        # 1. 热换 node-control 失败时立即恢复旧控制容器与原白名单 [10.9.0.1, 10.9.0.10]，不触碰账号容器。
        failing_installer = SimpleNamespace(
            release=self.new_rel,
            account_release=self.new_rel,
            prefetch_images=lambda _node, record=None: (self.new_rel, new_ctrl_img, new_acct_img),
            prepare=Mock(side_effect=RuntimeError('模拟新控制容器启动失败')),
        )
        with self.assertRaisesRegex(RuntimeError, '模拟新控制容器启动失败'):
            sync.install(failing_installer, node_id, 1)
        self.assertEqual(ctrl_name, old_ctrl.name)
        self.assertEqual('running', old_ctrl.status)
        self.assertEqual(0, running_net.stopped)
        self.assertEqual(['10.9.0.1', '10.9.0.10'], json.loads(running_net.exec_calls[-1][1]['V3_MANAGEMENT_ADDRESSES']))

        # 2. 两只 AGY 账号（#27 忙碌、#29 空闲）需重建镜像：第一轮跳过 #27（waiting）先滚完 #29，
        #    此时绝不提前调用 _apply_tui_kernel；#27 空闲后第二轮滚完再统一 _apply_tui_kernel。
        busy_map = {27: True, 29: False}
        gateway._request.side_effect = lambda _m, path, *a, **kw: {
            'active': 1 if busy_map[int(path.split('/')[-2])] else 0, 'waiting': 0, 'lease': None
        }
        agy_items = [
            {'account_id': 27, 'assignment_revision': 1, 'environment': {'environment_id': '1' * 32, 'generation': 2, 'state': 'ready'}},
            {'account_id': 29, 'assignment_revision': 1, 'environment': {'environment_id': '2' * 32, 'generation': 2, 'state': 'ready'}},
        ]
        sync._agy_rows = Mock(return_value=agy_items)
        rolled_ids: list[int] = []

        def fake_agy_lease(item, _job):
            return nullcontext(lambda: None)

        def fake_agy_env(_name, scope, action):
            self.assertEqual('agy-fence', action)
            return {'phase': 'fenced', 'operation_id': scope['operation_id']}

        def fake_restore_agy(_node, _name, view_job, *, only_account_keys=None, **_kw):
            for it in view_job['agy_accounts']:
                if only_account_keys is not None and str(it['account_id']) not in only_account_keys:
                    continue
                rolled_ids.append(it['account_id'])
                view_job.setdefault('agy_restored', []).append(str(it['account_id']))

        fake_node.agy_environment = fake_agy_env
        sync._agy_lease = fake_agy_lease
        sync._restore_agy_accounts = fake_restore_agy
        sync._verify_leases_released_before_complete = Mock()

        def ok_prepare(_nid, _rev, *, prefetched=None, allow_running_accounts=False):
            new_ctrl = _FakeContainer(
                'cid-ctrl-new-3', ctrl_name, new_ctrl_img.id,
                {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
                 'vibebench.cluster-node': self.node_key, 'vibebench.role': 'node-control',
                 'vibebench.release': self.new_rel},
                ip='10.9.0.12', network=net_name,
                env=[f'V3_ACCOUNT_RELEASE={self.new_rel}', f'V3_ACCOUNT_IMAGE=acct:{self.new_rel}'],
            )
            remote.add_container(new_ctrl)
            return {'state': 'prepared', 'release': self.new_rel, 'account_release': self.new_rel, 'container_id': new_ctrl.id}

        ok_installer = SimpleNamespace(
            release=self.new_rel,
            account_release=self.new_rel,
            prefetch_images=lambda _node, record=None: (self.new_rel, new_ctrl_img, new_acct_img),
            prepare=ok_prepare,
        )
        # 第一轮：#29 空闲已滚完，#27 忙碌标 waiting 抛出 NodeSynchronizationWait，_apply_tui_kernel 尚未调用。
        with self.assertRaises(NodeSynchronizationWait):
            sync.install(ok_installer, node_id, 1)
        self.assertEqual([29], rolled_ids)
        sync._apply_tui_kernel.assert_not_called()

        # 第二轮：#27 空闲，滚完 #27 后统一调用 _apply_tui_kernel 并通知宿主移除 remote_nodes。
        busy_map[27] = False
        with patch('cluster_synchronization.notify_remote_node_completed') as notified:
            done = sync.install(ok_installer, node_id, 1)
        self.assertEqual('ready', done['phase'])
        self.assertEqual([29, 27], rolled_ids)
        sync._apply_tui_kernel.assert_called_once()
        notified.assert_called_once_with(self.deployment, self.node_key, self.new_rel)

    def _build_sync_fixture(self, suffix: str):
        """构造独立远端同步测试夹具，返回 `(node_id, row, svc, sync, remote, fake_node, ctrl_name, net_name)`。"""
        from cluster_deployment import node_container_name, node_network_name
        store = ClusterStore(self._db, threading.RLock())
        svc = ClusterService(store, self.tmp / f'cluster-{suffix}', Mock(), self.tmp / f'transports-{suffix}')
        node_key = (suffix * 32)[:32]
        conn = self._db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        node_key, f'remote-{suffix}', 'ssh', 1,
                        json.dumps({'host': '1.2.3.4', 'data_root': '/node-data'}),
                        json.dumps({'state': 'prepared', 'release': self.old_rel, 'account_release': self.old_rel}),
                        1, time.time(),
                    ),
                )
                row = dict(conn.execute("SELECT * FROM cluster_nodes WHERE node_key=?", (node_key,)).fetchone())
        finally:
            conn.close()
        node_id = row['id']
        net_name = node_network_name(self.deployment, node_key)
        ctrl_name = node_container_name(self.deployment, node_key)
        remote = _FakeRemoteDocker(net_name, gateway_ip='10.9.0.1')
        old_ctrl = _FakeContainer(
            f'cid-ctrl-old-{suffix}', ctrl_name, 'sha256:' + '0' * 64,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': node_key, 'vibebench.role': 'node-control',
             'vibebench.release': self.old_rel},
            ip='10.9.0.10', network=net_name,
            env=[f'V3_ACCOUNT_RELEASE={self.old_rel}', f'V3_ACCOUNT_IMAGE=acct:{self.old_rel}'],
        )
        remote.add_container(old_ctrl)
        fake_node = SimpleNamespace(
            private=self.tmp / f'node-priv-{suffix}',
            _command=lambda cmd, data=b'', timeout=10, maximum_output=1024: '{}',
            agent_health=lambda _n: {'protocol': 1, 'node_key': node_key, 'release': self.old_rel, 'state': 'ready'},
            agy_environment=Mock(return_value={'phase': 'fenced', 'operation_id': 'op'}),
        )
        fake_node.private.mkdir(parents=True)
        svc.connection = lambda _nid: fake_node
        svc.docker = lambda _nid: remote
        runtime = SimpleNamespace(deployment=self.deployment, release_id=self.new_rel, account_release_id=self.new_rel)
        sync = NodeSynchronization(svc, runtime, Mock(), lambda _a: 'q')
        sync._preload_node_cli = Mock()
        sync._prepare_tui_kernel = Mock()
        sync._apply_tui_kernel = Mock()
        return node_id, row, svc, sync, remote, fake_node, ctrl_name, net_name

    def test_stage_remote_node_rollout_uses_real_docker_role_labels_and_passes_identity_check(self) -> None:
        """P1-02 回归：直接调用 `_stage_remote_node_rollout` 枚举真实 `account`/`account-network`/`account-sender` 标签，
        生成的节点标准 rollout 文件经 `read_rollout` + `compatible_account_origin` 校验全部命中。"""
        from account_update_identity import compatible_account_origin
        from system_update_rollout import read_rollout

        node_id, row, _svc, sync, remote, fake_node, _ctrl_name, _net_name = self._build_sync_fixture('a')
        node_key = row['node_key']
        env_id = 'e' * 32
        old_img_id = 'sha256:' + '3' * 64
        target_img_id = 'sha256:' + '4' * 64
        for role_label, cid in (
            ('account', 'cid-cli-real'),
            ('account-network', 'cid-net-real'),
            ('account-sender', 'cid-snd-real'),
        ):
            remote.add_container(_FakeContainer(
                cid, f'{role_label}-real', old_img_id,
                {
                    'vibebench.product': 'v3',
                    'vibebench.deployment': self.deployment,
                    'vibebench.cluster-node': node_key,
                    'vibebench.environment': env_id,
                    'vibebench.role': role_label,
                    'vibebench.release': self.old_rel,
                },
            ))
        captured_payload = {}

        def capture_cmd(cmd, *, data=None, **_kw):
            if data and 'account-rollout-' in cmd:
                captured_payload['raw'] = data
            return b''

        import uuid
        fake_node._command = capture_cmd
        job = {
            'job_id': str(uuid.uuid4()),
            'backup_epoch': str(uuid.uuid4()),
            'old_account_release': self.old_rel,
            'old_account_reference': f'ghcr.io/silentflower/vibebench-v3-account:v3-{self.old_rel}',
            'accounts': [{'account': {'id': 1, 'cc2api_account_id': 27}, 'environment': {'environment_id': env_id, 'generation': 5}}],
            'agy_accounts': [],
        }
        sync._stage_remote_node_rollout(fake_node, remote, row, job, self.new_rel, self.new_rel, target_img_id)
        self.assertIn('raw', captured_payload)
        parsed = json.loads(captured_payload['raw'].decode('utf-8'))
        self.assertIn(env_id, parsed['environments'])
        self.assertEqual(parsed['environments'][env_id]['roles'], {
            'cli': 'cid-cli-real', 'network': 'cid-net-real', 'sender': 'cid-snd-real',
        })
        # 写入真实门禁目录后由标准 read_rollout + compatible_account_origin 校验通过。
        node_gate = self.tmp / 'node-gate-p102'
        node_gate.mkdir(mode=0o700)
        atomic_json(node_gate / f'account-rollout-{self.new_rel}.json', parsed)
        loaded = read_rollout(node_gate, self.deployment, self.new_rel, self.new_rel)
        self.assertIsNotNone(loaded)
        self.assertIn(env_id, loaded['environments'])

        env_root = self.tmp / 'env-p102'
        (env_root / 'runtime').mkdir(parents=True)
        atomic_json(env_root / 'runtime/account-image.json', parsed['environments'][env_id]['origin'])
        env_row = {
            'environment_id': env_id, 'account_id': 1, 'generation': 5, 'state': 'ready',
            'container_id': 'cid-cli-real', 'network_container_id': 'cid-net-real', 'sender_container_id': 'cid-snd-real',
        }
        rt = SimpleNamespace(
            deployment=self.deployment, release_id=self.new_rel, account_release_id=self.new_rel,
            _root=lambda _row: env_root,
        )
        with patch.dict(os.environ, {'V3_UPDATE_GATE_DIR': str(node_gate)}):
            origin = compatible_account_origin(rt, env_row, 27)
        self.assertIsNotNone(origin)
        self.assertEqual(origin['release'], self.old_rel)
        self.assertEqual(origin['image_id'], old_img_id)

    def test_rolling_waiting_and_partial_failure_keep_healthy_sibling_admitted_and_preserve_full_journal(self) -> None:
        """P1-03 + P1-04 + P1-06 回归：
        1) 单号 waiting / restoring_partial 不阻断同节点健康兄弟账号；
        2) 单账号恢复期间持久化写入保持完整 job 账号清单不截断；
        3) 热换 node-control 失败且回滚校验失败时保持 switching_control，不虚报 rolled_back。"""
        import uuid
        node_id, row, svc, sync, remote, fake_node, ctrl_name, _net_name = self._build_sync_fixture('b')
        node_key = row['node_key']
        env_busy = 'a' * 32
        env_ok = 'b' * 32
        # 1. P1-03：节点进入 waiting / restoring_partial 时，健康账号 29 仍可正常接单，失败账号 27 被拒绝。
        atomic_json(self.gate / 'admission.json', {
            'schema_version': 1, 'deployment': self.deployment,
            'operation_id': None, 'epoch': '11111111-1111-1111-1111-111111111111',
            'phase': 'idle', 'target_release': None,
            'revision': '22222222-2222-2222-2222-222222222222',
            'created_at': '2026-12-23T00:00:00Z',
        })
        atomic_json(rollout_path(self.gate, self.new_rel), {
            'schema_version': 1, 'deployment': self.deployment,
            'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()),
            'control_release': self.new_rel, 'account_release': self.new_rel,
            'target_image_id': 'sha256:' + '2' * 64,
            'environments': {}, 'stopped_environments': {}, 'rebuilt_environments': {},
            'remote_nodes': {
                node_key: {
                    'node_id': node_id, 'node_key': node_key, 'revision': 1,
                    'previous_control_release': self.old_rel, 'previous_account_release': self.old_rel,
                    'environments': {
                        env_busy: {'account_id': None, 'gateway_account_id': 27, 'kind': 'agy', 'generation': 3, 'release_id': self.old_rel, 'image_id': 'sha256:' + '1' * 64, 'roles': {}},
                        env_ok: {'account_id': None, 'gateway_account_id': 29, 'kind': 'agy', 'generation': 4, 'release_id': self.old_rel, 'image_id': 'sha256:' + '1' * 64, 'roles': {}},
                    },
                }
            },
        })
        maint = svc.private_root / node_key / 'maintenance'
        maint.mkdir(parents=True, exist_ok=True)
        atomic_json(maint / 'current.json', {
            'node_key': node_key,
            'target_release': self.new_rel,
            'rolling_mode': True,
            'phase': 'rolling',
            'agy_leases': {},
            'account_failures': {
                'agy:27': {'account_id': 27, 'kind': 'agy', 'code': 'failed', 'reason': '单号重建失败'},
            },
        })
        for phase_name in ('waiting', 'restoring_partial'):
            node_row = {
                'id': node_id, 'node_key': node_key, 'revision': 1,
                'preparation_json': json.dumps({'state': 'preparing', 'phase': phase_name, 'current_release': self.new_rel}),
            }
            with patch.dict(os.environ, {
                'V3_UPDATE_GATE_DIR': str(self.gate),
                'V3_DEPLOYMENT_ID': self.deployment,
                'V3_RELEASE': self.new_rel,
                'V3_ACCOUNT_RELEASE': self.new_rel,
            }):
                self.assertTrue(
                    svc.node_account_admitted(node_row, target_release=self.new_rel, kind='agy', account_id=29, environment_id=env_ok),
                    f'phase={phase_name} 下同节点健康兄弟账号 29 必须保持准入',
                )
                self.assertFalse(
                    svc.node_account_admitted(node_row, target_release=self.new_rel, kind='agy', account_id=27, environment_id=env_busy),
                    f'phase={phase_name} 下自身失败账号 27 必须拒绝',
                )

        # 2. P1-04：调用 _restore_agy_accounts(..., only_account_keys={'29'}) 时，_save_job 写入的始终是完整双账号 job。
        saved_jobs: list[dict] = []
        sync._save_job = lambda j: saved_jobs.append(json.loads(json.dumps(j)))
        full_job = {
            'job_id': str(uuid.uuid4()), 'node_id': node_id, 'node_key': node_key,
            'old_account_release': self.old_rel, 'old_account_reference': f'acct:{self.old_rel}',
            'accounts': [{'account': {'id': 1}, 'environment': {'environment_id': 'c' * 32, 'generation': 1}}],
            'agy_accounts': [
                {'account_id': 27, 'assignment_revision': 1, 'environment': {'environment_id': env_busy, 'generation': 3, 'state': 'stopped'}},
                {'account_id': 29, 'assignment_revision': 1, 'environment': {'environment_id': env_ok, 'generation': 4, 'state': 'stopped'}},
            ],
            'agy_fences': {'29': {'operation_id': 'op', 'account_id': 29}},
            'account_failures': {'agy:27': {'code': 'waiting', 'reason': 'busy'}},
            'agy_restored': [], 'agy_cleared': [],
        }
        fake_node.agy_environment = lambda *_a, **_kw: {'ok': True}
        sync._restore_agy_accounts(fake_node, ctrl_name, full_job, preserve=True, only_account_keys={'29'})
        self.assertTrue(saved_jobs)
        for snap in saved_jobs:
            self.assertEqual(len(snap['agy_accounts']), 2, '单号恢复持久化绝不可截断其余账号')
            self.assertEqual(len(snap['accounts']), 1)
            self.assertIn('agy:27', snap['account_failures'])

        # 3. P1-06：node-control 热换失败且回滚 agent_health 抛错时，绝不能虚假写入 phase='rolled_back'。
        (maint / 'current.json').unlink(missing_ok=True)
        new_ctrl_img = SimpleNamespace(
            id='sha256:' + 'b' * 64,
            labels={'vibebench.remote-node-rolling': '1'},
            attrs={'Config': {'Labels': {'vibebench.remote-node-rolling': '1'}}},
        )
        same_acct_img = SimpleNamespace(
            id='sha256:' + '1' * 64,
            labels={},
            attrs={'Config': {'Labels': {}}},
        )
        sync._rows = lambda _nid, allow_api_streams=False: []
        sync._agy_rows = lambda _nid, allow_api_streams=False: []
        fake_node.agent_health = lambda _name: (_ for _ in ()).throw(RuntimeError('原控制恢复健康探针失败'))
        broken_installer = SimpleNamespace(
            release=self.new_rel,
            account_release=self.old_rel,
            prefetch_images=lambda _node, record=None: (self.old_rel, new_ctrl_img, same_acct_img),
            prepare=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('新控制启动失败')),
        )
        with self.assertRaises(RuntimeError):
            sync.install(broken_installer, node_id, 1)
        persisted = json.loads((fake_node.private / 'maintenance/current.json').read_text())
        self.assertEqual(persisted['phase'], 'switching_control', '回滚失败时绝不可虚假登记 rolled_back')

        # 4. P1-03 CLI 作业保护回归：allow_api_streams=True 仅豁免 API 在途流，仍阻止活跃 CLI 作业期间热换 node-control！
        cc_account = {'id': 9, 'assignment_phase': 'ready', 'deleted_at': None}
        svc.transports.account_streams = lambda _aid, agy=False: 2
        with patch('cluster_synchronization.NodeExecutions.active', return_value=False):
            # 仅有 API 在途流时放行。
            sync._check_cc_idle(cc_account, allow_api_streams=True)
        with patch('cluster_synchronization.NodeExecutions.active', return_value=True):
            # 存在真实活跃 CLI/项目终端作业时必须阻塞！
            with self.assertRaises(NodeSynchronizationWait):
                sync._check_cc_idle(cc_account, allow_api_streams=True)

        # 5. P1-06 重入前向恢复：旧容器已被移除且新控制容器健康运行时，重入 switching_control 必须直接推进至 rolling 绝不误删新控制。
        remote._containers.clear()
        healthy_new = _FakeContainer(
            'cid-ctrl-new-only', ctrl_name, new_ctrl_img.id,
            {'vibebench.product': 'v3', 'vibebench.deployment': self.deployment,
             'vibebench.cluster-node': node_key, 'vibebench.role': 'node-control',
             'vibebench.release': self.new_rel},
            ip='10.9.0.15', network=_net_name,
            env=[f'V3_ACCOUNT_RELEASE={self.old_rel}', f'V3_ACCOUNT_IMAGE=acct:{self.old_rel}'],
        )
        remote.add_container(healthy_new)
        fake_node.agent_health = lambda _n: {'protocol': 1, 'node_key': node_key, 'release': self.new_rel, 'state': 'ready'}
        reentry_installer = SimpleNamespace(
            release=self.new_rel,
            account_release=self.old_rel,
            prefetch_images=lambda _node, record=None: (self.old_rel, new_ctrl_img, same_acct_img),
            prepare=Mock(side_effect=AssertionError('已有健康新控制容器时不应重复 prepare')),
        )
        with patch('cluster_synchronization.notify_remote_node_completed'):
            reentry_done = sync.install(reentry_installer, node_id, 1)
        self.assertEqual(reentry_done['phase'], 'ready')
        self.assertEqual(healthy_new.stopped, 0, '重入恢复绝不可停止或删除唯一的健康新控制容器')

    def test_agy_pending_and_claim_503_release_draining_lease_and_wait_cleanly(self) -> None:
        """回归：AGY 存在未收口回执时滚动跳过；即便进入 _agy_lease 且 claim 返 503，也必须立刻归还 draining 租约并转为温和等待。"""
        import uuid
        from urllib.error import HTTPError

        node_id, row, _svc, sync, _remote, fake_node, _ctrl_name, _net_name = self._build_sync_fixture('c')
        node_key = row['node_key']
        journal = fake_node.private / 'maintenance/current.json'
        journal.parent.mkdir(parents=True, exist_ok=True)

        # 1. _account_busy_for_rolling 识别 agy_pending / tui_pending。
        for field in ('agy_pending', 'tui_pending'):
            sync.gateway._request.side_effect = lambda m, p, b=None, f=field: {'active': 0, 'waiting': 0, 'lease': None, f: True}
            self.assertTrue(sync._account_busy_for_rolling(27), f'{field}=True 必须判为忙碌跳过')

        # 2. GET /lease 直接返回 agy_pending=True 时，_agy_lease 不发起 prepare 直接温和等待。
        calls: list[tuple] = []

        def gw_pending_get(method, path, body=None, **kw):
            calls.append((method, path, body))
            return {'holders': [], 'active': 0, 'importing': 0, 'lease': None, 'agy_pending': True}

        sync.gateway._request.side_effect = gw_pending_get
        job = {'job_id': uuid.uuid4().hex, 'node_id': node_id, 'node_key': node_key, 'journal': str(journal)}
        with self.assertRaisesRegex(NodeSynchronizationWait, '活跃回执'):
            with sync._agy_lease({'account_id': 27}, job):
                self.fail('agy_pending=True 时不得进入临界区')
        self.assertEqual([c[0] for c in calls], ['GET'], 'agy_pending=True 时绝不应调用 POST prepare')

        # 3. 竞态下 prepare 成功、claim 遭遇 503（经 ConnectionError 包装 HTTPError(503)）：必须立即 release 并清空 agy_leases，再抛 NodeSynchronizationWait。
        calls.clear()
        held_lease: dict | None = None

        def gw_claim_503(method, path, body=None, **kw):
            nonlocal held_lease
            calls.append((method, path, body))
            if method == 'GET':
                return {
                    'holders': [held_lease] if held_lease else [],
                    'lease': held_lease,
                    'active': 0,
                    'importing': 0,
                    'agy_pending': held_lease is not None,
                }
            op = (body or {}).get('operation')
            if op == 'prepare':
                held_lease = {'owner': body['owner'], 'generation': 'gen-1', 'phase': 'draining', 'exclusive': True}
                return {'holders': [held_lease], 'lease': held_lease, 'active': 0, 'importing': 0}
            if op == 'claim':
                err = ConnectionError('cc2api 请求失败：原 AGY 活跃回执仍需在源节点收口')
                raise err from HTTPError(path, 503, 'Service Unavailable', {}, None)
            if op == 'release':
                held_lease = None
                return {'holders': [], 'lease': None, 'active': 0, 'importing': 0}
            raise AssertionError(f'意外租约操作: {op}')

        sync.gateway._request.side_effect = gw_claim_503
        job2 = {'job_id': uuid.uuid4().hex, 'node_id': node_id, 'node_key': node_key, 'journal': str(journal)}
        with self.assertRaisesRegex(NodeSynchronizationWait, '活跃回执'):
            with sync._agy_lease({'account_id': 27}, job2):
                self.fail('claim 503 时不得进入临界区')
        ops = [(c[0], (c[2] or {}).get('operation')) for c in calls]
        self.assertEqual(ops, [('GET', None), ('POST', 'prepare'), ('POST', 'claim'), ('GET', None), ('POST', 'release')])
        self.assertIsNone(held_lease, 'claim 503 后必须立即释放刚建的 draining 排他租约，杜绝遗留孤儿租约锁死账号')
        self.assertEqual(job2.get('agy_leases'), {}, '释放成功后必须同步清理持久化 agy_leases 证明')


if __name__ == '__main__':
    unittest.main()
