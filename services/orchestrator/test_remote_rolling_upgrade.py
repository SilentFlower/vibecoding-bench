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
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from account_update_identity import compatible_account_origin
from agy_placement import AgyPlacement
from agy_tool_continuation import configured_binding
from cluster_service import ClusterService
from cluster_store import ClusterStore
from cluster_synchronization import NodeSynchronization, NodeSynchronizationWait
from cluster_transport import NodeTransport, NodeTransports, extract_binding_capabilities
from database_migrations import apply_migrations
from runtime_files import atomic_json
from tui_kernel_catalog import ABI
from tui_kernel_update import KERNEL_LABEL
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

    def test_remote_nodes_preserves_distinct_account_release_from_cluster_store_and_db_fallback(self) -> None:
        """纯控制面连续发版后再改账号镜像时，ClusterStore._public 与 stage_local_rollout 兜底均保留真实旧账号批次。"""
        import system_update_host

        prev_control = 'ci-51519537263-1'
        prev_account = 'ci-51465894738-1'
        target_rel = 'ci-51539450074-1'

        data_dir = self.tmp / 'host-data-distinct'
        bench_dir = data_dir / 'bench'
        bench_dir.mkdir(parents=True)
        bench_db = bench_dir / 'db.sqlite'

        def db_factory() -> sqlite3.Connection:
            conn = sqlite3.connect(bench_db)
            conn.row_factory = sqlite3.Row
            return conn

        conn = db_factory()
        try:
            apply_migrations(conn)
            import base64
            valid_host_key = 'ssh-ed25519 ' + base64.b64encode(
                b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 ' + b'\x02' * 32
            ).decode('ascii')
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(id,node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        4, self.node_key, '德国', 'ssh', 1,
                        json.dumps({
                            'name': '德国', 'host': 'de.example.invalid', 'port': 22,
                            'username': 'root', 'auth_method': 'password',
                            'host_key': valid_host_key,
                            'data_root': '/srv/node-de',
                        }),
                        json.dumps({
                            'state': 'prepared', 'phase': 'ready', 'protocol': 1,
                            'release': prev_control, 'current_release': prev_control,
                            'target_release': prev_control, 'account_release': prev_account,
                            'updated_at': time.time(),
                        }),
                        1, time.time(),
                    ),
                )
                conn.execute(
                    "INSERT INTO accounts(id,name,profile_path,cc2api_account_id) VALUES(?,?,?,?)",
                    (11, 'cc-remote', 'profiles/cc-remote', 13),
                )
                conn.execute(
                    "INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) "
                    "VALUES(?,?,?,?,?,?)",
                    (self.env_cc, 'cc-remote', 11, '{}', 8, 'ready'),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO account_node_assignments(account_id,node_id,revision,phase) "
                    "VALUES(?,?,?,?)",
                    (11, 4, 2, 'ready'),
                )
                conn.execute(
                    "INSERT INTO account_environments(environment_id,name,account_id,fingerprint_json,generation,state) "
                    "VALUES(?,?,?,?,?,?)",
                    (self.env_agy, 'agy:27', None, '{}', 49, 'ready'),
                )
                conn.execute(
                    "INSERT INTO platform_api_environments(platform,gateway_account_id,environment_id) "
                    "VALUES(?,?,?)",
                    ('antigravity', 27, self.env_agy),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO agy_node_assignments(account_id,node_id,revision,phase) "
                    "VALUES(?,?,?,?)",
                    (27, 4, 4, 'ready'),
                )
        finally:
            conn.close()

        # 1. 核对真实 ClusterStore.list() 投影保留了 account_release。
        store = ClusterStore(db_factory, threading.RLock())
        ssh_nodes = [row for row in store.list() if row['kind'] == 'ssh']
        self.assertEqual(len(ssh_nodes), 1)
        self.assertEqual(ssh_nodes[0]['preparation'].get('release'), prev_control)
        self.assertEqual(ssh_nodes[0]['preparation'].get('account_release'), prev_account)

        # 2. 分别验证新控制端快照（含 account_release）与旧控制端快照（缺 account_release，从 bench 库兜底）。
        for mode, strip_account_release in (('projected', False), ('legacy_snapshot_fallback', True)):
            with self.subTest(mode=mode):
                gate_dir = self.tmp / f'gate-{mode}'
                gate_dir.mkdir(parents=True, exist_ok=True)
                host = system_update_host.HostDeployment.__new__(system_update_host.HostDeployment)
                host.policy = {'schema_version': 2, 'deployment': self.deployment, 'data_root': str(data_dir)}
                host.data = data_dir
                host.gate = gate_dir
                host.verify_images = Mock(return_value={
                    'account': {'Id': 'sha256:' + '3' * 64, 'Config': {'Labels': {}}},
                    'control': {'Id': 'sha256:' + '4' * 64, 'Config': {'Labels': {}}},
                })
                node_snapshot = json.loads(json.dumps(ssh_nodes[0]))
                if strip_account_release:
                    node_snapshot['preparation'].pop('account_release', None)
                operation = {
                    'operation_id': '33333333-3333-3333-3333-333333333333',
                    'epoch': '44444444-4444-4444-4444-444444444444',
                    'action': 'install',
                    'rolling_accounts': True,
                    'original': {'selection': {
                        'control': {'release': prev_control, 'reference': f'img-ctrl:{prev_control}'},
                        'account': {'release': prev_account, 'reference': f'img-acct:{prev_account}'},
                    }},
                    # 模拟 central_only=True：活跃远端 SSH 环境不在 before.environments 中，完全依赖 bench 库与 prev_account 补齐。
                    'before': {'nodes': [node_snapshot], 'environments': []},
                }
                selected = {'selection': {
                    'control': {'release': target_rel, 'reference': f'img-ctrl:{target_rel}'},
                    'account': {'release': target_rel, 'reference': f'img-acct:{target_rel}'},
                }}
                host.stage_local_rollout(operation, selected)
                with patch.dict(os.environ, {
                    'V3_UPDATE_GATE_DIR': str(gate_dir),
                    'V3_DEPLOYMENT_ID': self.deployment,
                    'V3_RELEASE': target_rel,
                    'V3_ACCOUNT_RELEASE': target_rel,
                }):
                    node_entry = remote_node_rollout(None, self.node_key)
                    self.assertIsNotNone(node_entry)
                    self.assertEqual(prev_control, node_entry['previous_control_release'])
                    self.assertEqual(prev_account, node_entry['previous_account_release'])
                    agy_env = remote_node_environment_rollout(None, self.node_key, self.env_agy)
                    cc_env = remote_node_environment_rollout(None, self.node_key, self.env_cc)
                    self.assertIsNotNone(agy_env)
                    self.assertIsNotNone(cc_env)
                    self.assertEqual(prev_account, agy_env['release_id'])
                    self.assertEqual(prev_account, cc_env['release_id'])

                # 同节点只有 CC 已换版，AGY 仍在原代次。新批次应精确继承 AGY 的授权。
                next_rel = 'ci-51539450075-1'
                node_snapshot['preparation'] = {'phase': 'waiting', 'current_release': target_rel}
                operation['original'] = selected
                with closing(db_factory()) as db:
                    with db:
                        db.execute("UPDATE account_environments SET generation=generation+1 WHERE account_id=11")
                        prep = db.execute('SELECT preparation_json FROM cluster_nodes WHERE id=4').fetchone()[0]
                        db.execute('UPDATE cluster_nodes SET preparation_json=? WHERE id=4',
                            (json.dumps(node_snapshot['preparation']),))
                host.stage_local_rollout(operation, {'selection': {
                    'control': {'release': next_rel}, 'account': {'release': next_rel}}})
                next_entry = json.loads(rollout_path(gate_dir, next_rel).read_text())['remote_nodes'][self.node_key]
                self.assertEqual(prev_account, next_entry['environments'][self.env_agy]['release_id'])
                self.assertEqual(target_rel, next_entry['environments'][self.env_cc]['release_id'])
                with closing(db_factory()) as db:
                    with db:
                        db.execute('UPDATE cluster_nodes SET preparation_json=? WHERE id=4', (prep,))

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
            _row=lambda name, aid, tz=None: {'environment_id': self.env_cc, 'generation': 2, 'state': 'ready', 'fingerprint_json': '{}'},
        )
        svc.synchronization = SimpleNamespace(runtime=runtime, wake=Mock())
        fake_conn = SimpleNamespace(tunnel_alive=lambda _eid: True)
        svc.transports = NodeTransports(store, connection=lambda _nid: fake_conn, account_admitted=svc.node_account_admitted)
        secret = 's' * 40
        svc.transports.register(NodeTransport(
            node_id, self.node_key, 11, self.env_cc, 4, 2,
            self.tmp / 'sender.sock', secret, gateway_account_id=110, release_id=self.old_rel,
            binding_capabilities=extract_binding_capabilities({'sender_body_zstd_protocol': 1}),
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
            self.assertEqual(1, binding.get('sender_body_zstd_protocol'))
            # P1-03：CC V2 新轮传入 prepare_tui=True 时同样复用经 remote_nodes 授权的存活旧远端绑定。
            tui_binding = svc._prepare_remote(account, runtime, Mock(), 'q', cli_only=False, prepare_tui=True)
            self.assertEqual(self.old_rel, tui_binding['release_id'])
            self.assertEqual(secret, tui_binding['secret'])
            self.assertEqual(1, tui_binding.get('sender_body_zstd_protocol'))
            svc.deliver_preparation.assert_not_called()
            # 核对节点侧 AccountRuntime.transport：远端（node_key 非空）在 prepare_tui=True 时允许复用
            # rollout_only 存活绑定；本机（node_key=None）保持原约束不复用旧发行。
            from account_runtime import AccountRuntime
            remote_rt = object.__new__(AccountRuntime)
            remote_rt.node_key = self.node_key
            remote_rt.existing_transport = Mock(return_value={'release_id': self.old_rel, 'secret': secret})
            remote_rt.ensure = Mock(side_effect=AssertionError('远端运行中授权旧绑定不得落入 ensure 触发镜像不匹配 503'))
            self.assertEqual(self.old_rel, remote_rt.transport(account, '', prepare_tui=True)['release_id'])
            local_rt = object.__new__(AccountRuntime)
            local_rt.node_key = None
            local_rt.existing_transport = Mock(return_value={'release_id': self.old_rel, 'secret': secret})
            local_rt.ensure = Mock(side_effect=RuntimeError('reached_local_ensure'))
            with self.assertRaisesRegex(RuntimeError, 'reached_local_ensure'):
                local_rt.transport(account, '', prepare_tui=True)
            # NodeTransports.acquire 对匹配 remote_nodes 的旧版推理流同样 0 拦截。
            entry = svc.transports.acquire(
                self.node_key, self.env_cc, 4, 'Bearer ' + secret, path='internal/send'
            )
            svc.transports.end(entry)

    def test_agy_v2_binding_capabilities_preserved_across_remote_rollout_and_switching_control(self) -> None:
        """远端节点滚动与 switching_control 热换窗期间复用 AGY 通道必须完整保留 V2 协议能力位。"""
        store = ClusterStore(self._db, threading.RLock())
        svc = ClusterService(store, self.tmp / 'cluster', Mock(), self.tmp / 'transports')
        env_agy = 'b' * 32
        conn = self._db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        self.node_key, 'remote-de', 'ssh', 1,
                        json.dumps({'host': '1.2.3.4', 'data_root': '/node-data'}),
                        json.dumps({'state': 'preparing', 'phase': 'switching_control',
                                    'release': self.old_rel, 'current_release': self.old_rel}),
                        1, time.time(),
                    ),
                )
                node_id = conn.execute("SELECT id FROM cluster_nodes WHERE node_key=?", (self.node_key,)).fetchone()[0]
                conn.execute(
                    "INSERT INTO account_environments(environment_id,account_id,name,fingerprint_json,generation,state,isolation_version) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (env_agy, None, 'agy:27', json.dumps({'hostname': 'agy-27'}), 49, 'ready', 2),
                )
                conn.execute(
                    "INSERT INTO platform_api_environments(gateway_account_id,environment_id,platform) VALUES(?,?,?)",
                    (27, env_agy, 'antigravity'),
                )
                conn.execute(
                    "UPDATE agy_node_assignments SET node_id=?, revision=?, phase=? WHERE account_id=?",
                    (node_id, 4, 'ready', 27),
                )
        finally:
            conn.close()

        rollout_rec = {
            'schema_version': 1,
            'deployment': self.deployment,
            'operation_id': 'op-agy-bg',
            'epoch': 'ep-agy-bg',
            'control_release': self.new_rel,
            # 覆盖真实跨账号发行（new_rel != old_rel）下的远端滚动放行。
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
                    'revision': 1,
                    'previous_control_release': self.old_rel,
                    'previous_account_release': self.old_rel,
                    'environments': {
                        env_agy: {
                            'account_id': 27,
                            'gateway_account_id': 27,
                            'kind': 'agy',
                            'generation': 49,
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

        def _update_row(row: dict, **fields) -> None:
            with self._db() as c:
                c.execute(
                    "UPDATE account_environments SET "
                    + ','.join(f'{k}=?' for k in fields)
                    + " WHERE environment_id=?",
                    (*fields.values(), row['environment_id']),
                )

        gateway_mock = Mock()
        lease_owner = {'owner': None}

        def _gw_req(method, path, body=None, **kw):
            if path.endswith('/config'):
                return {
                    'account_id': 27,
                    'platform': 'antigravity',
                    'auth_type': 'oauth',
                    'status': 'active',
                    'api_accepting': True,
                    'work_enabled': True,
                    'credential_state': {'phase': 'ready'},
                }
            if path.endswith('/lease'):
                op = (body or {}).get('operation')
                if op == 'prepare':
                    lease_owner['owner'] = body['owner']
                    return {'active': 0, 'waiting': 0, 'lease': {'owner': body['owner'], 'generation': 'g1', 'phase': 'draining', 'exclusive': True}}
                if op == 'claim':
                    return {'active': 0, 'waiting': 0, 'lease': {'owner': lease_owner['owner'], 'generation': 'g1', 'phase': 'claimed', 'exclusive': True}}
                if op == 'release':
                    lease_owner['owner'] = None
                    return {'active': 0, 'waiting': 0, 'lease': None}
            raise AssertionError(f'意外网关请求: {method} {path}')

        gateway_mock._request.side_effect = _gw_req
        runtime = SimpleNamespace(
            data=self.tmp,
            host_data=self.tmp,
            node_key=None,
            deployment=self.deployment,
            release_id=self.new_rel,
            account_release_id=self.new_rel,
            database=self._db,
            environment_lock=lambda _eid: nullcontext(),
            gateway=gateway_mock,
            _update=_update_row,
        )
        svc.synchronization = SimpleNamespace(runtime=runtime, wake=Mock())
        fake_conn = SimpleNamespace(
            tunnel_alive=lambda _eid: True,
            sender_socket=lambda eid, _addr: self.tmp / f'{eid}.sock',
        )
        svc.connection = lambda _nid: fake_conn
        svc.transports = NodeTransports(store, connection=lambda _nid: fake_conn, account_admitted=svc.node_account_admitted)

        secret = 'k' * 64
        expected_capabilities = {
            'agy_request_backend': 'agy_tui',
            'agy_tool_continuation_protocol': 1,
            'agy_progress_prompt_protocol': 1,
            'agy_subagent_prompt_protocol': 1,
            'agy_auto_compact_protocol': 1,
            'agy_credential_relay_protocol': 1,
            'agy_pdf_render_protocol': 1,
            'agy_generation_seconds': 240,
            'agy_tui_stream_seconds': 1800,
            'sender_body_zstd_protocol': 1,
        }

        def _make_peer_reply(*, state: str = 'ready', caps: dict | None = None, include_binding: bool = True) -> dict:
            env_obj = {
                'platform': 'antigravity',
                'gateway_account_id': 27,
                'account_id': None,
                'environment_id': env_agy,
                'name': 'agy:27',
                'generation': 49,
                'state': state,
                'isolation_version': 2,
                'fingerprint_json': json.dumps({'hostname': 'agy-27'}),
                'container_id': 'cid-cli' if state == 'ready' else None,
                'network_container_id': 'cid-net' if state == 'ready' else None,
                'sender_container_id': 'cid-snd' if state == 'ready' else None,
            }
            binding = (
                {
                    'account_id': 27,
                    'environment_id': env_agy,
                    'generation': 49,
                    'release_id': self.old_rel,
                    'secret': secret,
                    **(caps if caps is not None else expected_capabilities),
                }
                if include_binding
                else None
            )
            return {
                'protocol': 1,
                'node_key': self.node_key,
                'assignment_revision': 4,
                'sender_address': '10.9.0.27',
                'environment': env_obj,
                'binding': binding,
            }

        placement = AgyPlacement(svc, runtime)
        placement.command = Mock(return_value=_make_peer_reply())

        with patch.dict(os.environ, {
            'V3_UPDATE_GATE_DIR': str(self.gate),
            'V3_DEPLOYMENT_ID': self.deployment,
            'V3_RELEASE': self.new_rel,
            'V3_ACCOUNT_RELEASE': self.new_rel,
            'V3_RUNTIME_URL': 'http://orchestrator-green:8000',
        }):
            # 1. 后台预热先走真实 agy-prepare 并向 NodeTransports 登记完整 V2 能力位。
            first = placement.transport(27, wake=True, background=True)
            self.assertEqual('agy_tui', first['agy_request_backend'])
            self.assertEqual(1, placement.command.call_count)

            # 2. 分别在 switching_control 与单独 remote_nodes（prefetching）两种阶段核对复用快路径：
            #    均不得调用 node-control，且必须原样保留 agy_request_backend='agy_tui' 与全部 V2 协议能力位。
            placement.command.side_effect = AssertionError('复用存活 AGY 绑定不得调用 agy-prepare')
            for node_phase in ('switching_control', 'prefetching'):
                with self._db() as c:
                    c.execute(
                        "UPDATE cluster_nodes SET preparation_json=? WHERE id=?",
                        (json.dumps({'state': 'preparing', 'phase': node_phase,
                                     'release': self.old_rel, 'current_release': self.old_rel}), node_id),
                    )
                reused = placement.transport(27, wake=True, background=False)
                final_binding = configured_binding(self.tmp, reused)
                self.assertEqual(27, final_binding['account_id'])
                self.assertEqual(env_agy, final_binding['environment_id'])
                self.assertEqual(49, final_binding['generation'])
                self.assertEqual(self.old_rel, final_binding['release_id'])
                self.assertEqual(secret, final_binding['secret'])
                self.assertTrue(final_binding['endpoint'].startswith('http://orchestrator-green:8000/cluster-transports/v2/'))
                for key, value in expected_capabilities.items():
                    self.assertEqual(value, final_binding.get(key), f'phase={node_phase} 复用绑定丢失能力位 {key}')
                self.assertNotIn('agy_tool_continuation_mode', final_binding)

            # 3. P1-01：同代次执行 kernel-apply 热切后必须定向摘除缓存，下一次前台请求刷新最新能力位。
            updated_caps = {**expected_capabilities, 'agy_pdf_render_protocol': 0}

            def _kernel_or_prepare(_nid, operation, payload):
                if operation == 'agy-control':
                    return {
                        'protocol': 1,
                        'node_key': self.node_key,
                        'account_id': 27,
                        'environment_id': env_agy,
                        'assignment_revision': 4,
                        'generation': 49,
                        'environment': _make_peer_reply()['environment'],
                        'value': {'catalog': {'current': {'source_version': '1.6.1'}}},
                    }
                if operation == 'agy-prepare':
                    return _make_peer_reply(caps=updated_caps)
                raise AssertionError(f'意外操作: {operation}')

            placement.command = Mock(side_effect=_kernel_or_prepare)
            row_for_ctl = {'gateway_account_id': 27, 'environment_id': env_agy, 'generation': 49}
            handled, _ = placement.control(row_for_ctl, 'kernel-apply', {'adapter_revision': 'rev-2'})
            self.assertTrue(handled)
            self.assertIsNone(svc.transports.existing_agy(self.node_key, env_agy, 4, 49, 27))
            # P1-01 回归：双监督器免排空换核在失效快路径缓存的同时，必须保留原热工具轮的中继授权。
            authed = svc.transports.authorize(
                self.node_key, env_agy, 4, 'Bearer ' + secret, path='internal/agy/tools'
            )
            self.assertEqual(27, authed.account_id)
            refreshed = placement.transport(27, wake=True, background=False)
            self.assertEqual(0, refreshed.get('agy_pdf_render_protocol'))

            # P1-02 回归：远端变更派发后回执丢失（异常收口）时，同样必须失效快路径复用缓存且保留在途热工具轮授权。
            placement.command = Mock(side_effect=OSError('ssh receipt lost after remote apply'))
            with self.assertRaises(OSError):
                placement.control(row_for_ctl, 'kernel-apply', {'adapter_revision': 'rev-3'})
            self.assertIsNone(svc.transports.existing_agy(self.node_key, env_agy, 4, 49, 27))
            still_authed = svc.transports.authorize(
                self.node_key, env_agy, 4, 'Bearer ' + secret, path='internal/agy/tools'
            )
            self.assertEqual(27, still_authed.account_id)

            # 4. P1-02：执行 stop 后环境变为 stopped 且摘除缓存；wake=False 返回 None，wake=True 走 agy-prepare 唤醒而非复用死 sender。
            def _stop_or_wake(_nid, operation, payload):
                if operation == 'agy-control':
                    return {
                        'protocol': 1,
                        'node_key': self.node_key,
                        'account_id': 27,
                        'environment_id': env_agy,
                        'assignment_revision': 4,
                        'generation': 49,
                        'environment': _make_peer_reply(state='stopped', include_binding=False)['environment'],
                        'value': {'stopped': True},
                    }
                if operation == 'agy-prepare':
                    if not payload.get('wake'):
                        return _make_peer_reply(state='stopped', include_binding=False)
                    return _make_peer_reply(state='ready', caps=updated_caps)
                raise AssertionError(f'意外操作: {operation}')

            placement.command = Mock(side_effect=_stop_or_wake)
            placement.control(row_for_ctl, 'stop', {})
            self.assertIsNone(placement.transport(27, wake=False, background=False))
            woken = placement.transport(27, wake=True, background=False)
            self.assertIsNotNone(woken)
            self.assertEqual('agy_tui', woken['agy_request_backend'])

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
            agent_health=lambda _n: {'protocol': 1, 'deployment': self.deployment, 'node_key': node_key,
                                     'release': self.old_rel, 'state': 'ready'},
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

    def test_handoff_kernel_preserves_last_active_image_across_control_only_release(self) -> None:
        """连续接管时保留真实回退来源，同镜像重入沿用原内核操作。@return 无。"""
        _, row, _, sync, remote, node, _, _ = self._build_sync_fixture('e')
        del sync._prepare_tui_kernel
        sync._node_tui_kernel = Mock()
        identity = {'abi': ABI, 'manifest_sha256': 'c' * 64, 'sha256': 'd' * 64, 'size': 1024}
        ref = f'acct:{self.old_rel}'
        intermediate = remote.add_image(ref, 'sha256:' + 'b' * 64, {
            'vibebench.product': 'v3', 'vibebench.role': 'account', 'vibebench.release': self.old_rel,
            KERNEL_LABEL: json.dumps(identity), 'vibebench.tui-kernel-abi': ABI})
        pending = {'image': intermediate.id, 'request': {'operation': '1' * 32, 'kernel': identity,
            'original_image': 'sha256:' + 'a' * 64, 'target_image': intermediate.id}}
        job = {'job_id': '2' * 32, 'old_account_release': self.old_rel, 'old_account_reference': ref,
               'pending_kernel': pending}
        for _ in range(2):
            sync._prepare_tui_kernel(node, remote, row, job, intermediate.attrs)
            self.assertEqual(pending['request'], job['tui_kernel']['request'])
        job.pop('tui_kernel')
        target = {**intermediate.attrs, 'Id': 'sha256:' + 'e' * 64}
        sync._prepare_tui_kernel(node, remote, row, job, target)
        self.assertEqual('2' * 32, job['tui_kernel']['request']['operation'])
        self.assertEqual(target['Id'], job['tui_kernel']['request']['target_image'])
        self.assertEqual(pending['request']['original_image'], job['tui_kernel']['request']['original_image'])
        self.assertEqual(['verify'] * 3, [c.args[-1] for c in sync._node_tui_kernel.call_args_list])

    def test_rolling_handoff_keeps_busy_sender_and_prior_recovery_separate(self) -> None:
        """模拟跨两版热换控制组件，检查原隔离、忙碌兄弟、回退和同账号镜像重入。@return 无。"""
        node_id, row, svc, sync, remote, node, name, net = self._build_sync_fixture('b')
        svc.private_root = node.private.parent
        node.private = svc.private_root / row['node_key']
        journal = node.private / 'maintenance/current.json'
        journal.parent.mkdir(parents=True, mode=0o700)
        svc.synchronization = sync
        control = remote.containers.get(name)
        old = 'ci-90-1'
        old_id = '5' * 32
        ref = f'acct:{self.old_rel}'
        image = remote.add_image(ref, 'sha256:' + 'a' * 64, {})
        new_ctrl = remote.add_image('new-ctrl', 'sha256:' + 'c' * 64, {'vibebench.remote-node-rolling': '1'})
        env = {'environment_id': self.env_agy, 'generation': 57, 'state': 'ready'}
        for column, role in [('container_id', 'account'), ('network_container_id', 'account-network'),
                             ('sender_container_id', 'account-sender')]:
            env[column] = role + '-27'
            remote.add_container(_FakeContainer(env[column], env[column], 'sha256:' + 'b' * 64,
                {**control.labels, 'vibebench.environment': self.env_agy, 'vibebench.role': role,
                 'vibebench.release': old}, network=net))
        pending = {'account_id': 27, 'assignment_revision': 2, 'environment': env}
        sibling = {'account_id': 29, 'assignment_revision': 3,
                   'environment': {'environment_id': '9' * 32, 'generation': 26, 'state': 'ready'}}
        retired = {'account_id': 31, 'assignment_revision': 2,
                   'environment': {**env, 'environment_id': '1' * 32}}
        rebuilt = {'account_id': 32, 'assignment_revision': 2,
                   'environment': {**env, 'environment_id': '2' * 32}}
        fresh = {**rebuilt['environment'], 'generation': 58}
        for column, role in [('container_id', 'account'), ('network_container_id', 'account-network'),
                             ('sender_container_id', 'account-sender')]:
            fresh[column] = role + '-32'
            remote.add_container(_FakeContainer(fresh[column], fresh[column], image.id,
                {**control.labels, 'vibebench.environment': fresh['environment_id'], 'vibebench.role': role}, network=net))
        with closing(self._db()) as db, db:
            for item in (pending, retired, {**rebuilt, 'environment': fresh}):
                account_id = item['account_id']
                source = item['environment']
                db.execute("INSERT INTO account_environments(environment_id,name,fingerprint_json,generation,state,"
                    "container_id,network_container_id,sender_container_id) VALUES(?,?,'{}',?,?,?,?,?)",
                    (source['environment_id'], f'agy:{account_id}', source['generation'],
                     'stopped' if account_id == 31 else 'ready',
                     *(None if account_id == 31 else source[column] for column in
                       ('container_id', 'network_container_id', 'sender_container_id'))))
                db.execute("INSERT INTO platform_api_environments(platform,gateway_account_id,environment_id) "
                    "VALUES('antigravity',?,?)", (account_id, source['environment_id']))
                db.execute("INSERT OR REPLACE INTO agy_node_assignments(account_id,node_id,revision,phase) "
                    "VALUES(?,?,2,'ready')", (account_id, node_id))
        self.assertTrue(svc.store.retire_agy_assignment({'account_id': 31, 'node_id': node_id, 'revision': 2,
            'generation': 57, 'environment_id': retired['environment']['environment_id']}))
        cc = {'account': {'id': 11, 'assignment_revision': 1, 'cc2api_account_id': 12},
              'environment': {'environment_id': self.env_cc, 'generation': 8, 'state': 'ready'}}
        job = {'node_id': node_id, 'node_key': row['node_key'], 'revision': 1, 'job_id': old_id,
               'config_sha256': hashlib.sha256(row['config_json'].encode()).hexdigest(),
               'journal': str(journal), 'phase': 'rolling', 'rolling_mode': True, 'rebuild_needed': True,
               'target_release': self.old_rel, 'target_account_release': self.old_rel,
               'old_account_release': old, 'old_account_reference': f'acct:{old}',
               'control_result': {'container_id': control.id, 'release': self.old_rel, 'account_release': self.old_rel},
               'agy_accounts': [pending, sibling, rebuilt, retired], 'agy_restored': ['29'], 'accounts': [cc],
               'fences': {'11': {'operation_id': old_id}}, 'agy_fences': {},
               'account_failures': {'agy:27': {'code': 'waiting'}, 'agy:31': {'code': 'waiting'},
                                    'agy:32': {'code': 'waiting'}}, 'tui_install': {'operation_id': 'old'}}
        atomic_json(journal, job)
        sync._rows = lambda *args, **kwargs: [cc]
        sync._fence_marker = Mock(return_value=None)
        sync._account_busy_for_rolling = lambda account: account == 27
        sync._lease = Mock(return_value=nullcontext(lambda: None))
        sync._agy_lease = lambda *args: nullcontext(lambda: None)
        restored = []

        def restore(_node, _name, current, *, only_account_keys, **kwargs):
            key, = only_account_keys
            restored.append((current['target_release'], key))
            current.setdefault('restored_accounts' if key == '11' else 'agy_restored', []).append(key)

        sync._restore_accounts = sync._restore_agy_accounts = restore
        node.agy_environment = lambda _, scope, verb: {'phase': 'fenced', 'operation_id': scope['operation_id']}
        records = []
        node._command = lambda cmd, **kw: records.append(json.loads(kw['data'])) if 'data' in kw else None
        installer = SimpleNamespace(release=self.new_rel, account_release=self.old_rel,
            prefetch_images=lambda *a, **k: (self.old_rel, new_ctrl, image),
            prepare=Mock(side_effect=ValueError('合成控制切换失败')))
        with patch('cluster_synchronization.notify_remote_node_completed') as notify:
            for mismatch in ({'revision': 2}, {'platform_operation': 'foreign'}, {'config_sha256': '0' * 64},
                             {'control_result': {**job['control_result'], 'container_id': 'foreign'}}):
                with self.subTest(mismatch=mismatch):
                    atomic_json(journal, {**job, **mismatch})
                    with self.assertRaisesRegex(ValueError, '原节点维护目标或配置已变化'):
                        sync.install(installer, node_id, 1)
                    self.assertEqual({**job, **mismatch}, json.loads(journal.read_text()))
                    self.assertEqual([], restored)
                    installer.prepare.assert_not_called()
            atomic_json(journal, job)
            # 控制组件尚未切换时，源角色被替换或代次变化必须保留原任务。
            with patch.object(sync, '_agy_rows', return_value=[
                    {**pending, 'environment': {**env, 'generation': 58}}, sibling]):
                with self.assertRaisesRegex(NodeSynchronizationWait, '归属、代次'):
                    sync.install(installer, node_id, 1)
                self.assertEqual(old_id, json.loads(journal.read_text())['job_id'])
                installer.prepare.assert_not_called()
            with self.assertRaises(NodeSynchronizationWait):
                sync.install(installer, node_id, 1)
            self.assertEqual(old_id, json.loads(journal.read_text())['job_id'])
            self.assertEqual([(self.old_rel, '11')], restored)
            self.assertFalse(sync._lease.call_args.kwargs['allow_install_scope'])
            self.assertEqual('running', control.status)
            notify.assert_not_called()

            def switch(*args, **kwargs):
                remote.add_container(_FakeContainer('new', name, new_ctrl.id,
                    {**control.labels, 'vibebench.release': self.new_rel}, network=net))
                return {'state': 'prepared', 'release': self.new_rel, 'account_release': self.old_rel,
                        'container_id': 'new'}

            installer.prepare = switch
            with self.assertRaises(NodeSynchronizationWait):
                sync.install(installer, node_id, 1)
            active = json.loads(journal.read_text())
            self.assertEqual('rolling', active['phase'])
            self.assertEqual(self.new_rel, active['target_release'])
            self.assertEqual('waiting', active['account_failures']['agy:27']['code'])
            self.assertEqual(f'acct:{old}', records[-1]['environments'][self.env_agy]['origin']['reference'])
            self.assertEqual({self.env_agy}, set(active['carried_origins']))
            self.assertEqual(58, records[-1]['environments'][fresh['environment_id']]['generation'])
            self.assertEqual(ref, records[-1]['environments'][fresh['environment_id']]['origin']['reference'])
            self.assertNotIn(retired['environment']['environment_id'], records[-1]['environments'])
            self.assertIn('31', json.loads((journal.parent / (old_id + '.json')).read_text())['agy_cleared'])
            self.assertEqual(0, remote.containers.get(env['sender_container_id']).stopped)
            self.assertEqual([(self.old_rel, '11')], restored)
            self.assertTrue(svc.node_account_admitted(svc.store.get(node_id), kind='agy', account_id=29,
                environment_id=sibling['environment']['environment_id'], target_release=self.new_rel))
            sync._apply_tui_kernel.assert_not_called()
            sync._account_busy_for_rolling = lambda _: False
            result = sync.install(installer, node_id, 1)
            self.assertEqual(self.new_rel, result['current_release'])
            self.assertEqual([(self.old_rel, '11'), (self.new_rel, '27')], restored)
            self.assertEqual('completed', json.loads(journal.read_text())['phase'])
            sync._apply_tui_kernel.assert_called_once()
            self.assertEqual([self.old_rel, self.new_rel], [c.args[-1] for c in notify.call_args_list])

    def test_stopped_handoff_preserves_stop_and_clears_only_retained_old_roles(self) -> None:
        """等待期间管理员停止和重建账号，跨批完成交接后两者都保持停机。@return 无。"""
        node_id, row, _, sync, remote, node, name, net = self._build_sync_fixture('f')
        control = remote.containers.get(name)
        image = remote.add_image(f'acct:{self.old_rel}', 'sha256:' + 'a' * 64, {})
        new_ctrl = remote.add_image('ctrl', 'sha256:' + 'b' * 64, {'vibebench.remote-node-rolling': '1'})
        old_roles = {'container_id': 'cli', 'network_container_id': 'net', 'sender_container_id': 'sender'}
        pending = []
        with closing(self._db()) as db, db:
            for aid in (27, 29):
                eid = f'{aid:032x}'
                env = {'environment_id': eid, 'generation': 5, 'state': 'ready',
                       **{k: f'{v}-{aid}' for k, v in old_roles.items()}}
                pending.append({'account_id': aid, 'assignment_revision': 2, 'environment': env})
                db.execute("INSERT INTO account_environments(environment_id,name,fingerprint_json,generation,state,"
                    "container_id,network_container_id,sender_container_id,isolation_version) "
                    "VALUES(?,?,'{}',5,'stopped',?,?,?,2)", (eid, f'agy:{aid}',
                     *(env[k] if aid == 27 else None for k in old_roles)))
                db.execute("INSERT INTO platform_api_environments(platform,gateway_account_id,environment_id) "
                    "VALUES('antigravity',?,?)", (aid, eid))
                db.execute("INSERT OR REPLACE INTO agy_node_assignments(account_id,node_id,revision,phase) "
                    "VALUES(?,?,2,'ready')", (aid, node_id))
        for cid, role in [('cli-27', 'account'), ('net-27', 'account-network'), ('sender-27', 'account-sender')]:
            remote.add_container(_FakeContainer(cid, cid, 'old-image', {**control.labels, 'vibebench.role': role,
                'vibebench.environment': pending[0]['environment']['environment_id'], 'vibebench.release': 'ci-90-1'},
                status='exited', network=net))
        journal = node.private / 'maintenance/current.json'
        journal.parent.mkdir(mode=0o700)
        atomic_json(journal, {'node_id': node_id, 'node_key': row['node_key'], 'revision': 1, 'job_id': '7' * 32,
            'config_sha256': hashlib.sha256(row['config_json'].encode()).hexdigest(), 'journal': str(journal),
            'phase': 'rolling', 'rolling_mode': True, 'rebuild_needed': True, 'old_account_release': 'ci-90-1',
            'old_account_reference': 'acct:ci-90-1', 'target_release': self.old_rel, 'target_account_release': self.old_rel,
            'control_result': {'container_id': control.id, 'release': self.old_rel, 'account_release': self.old_rel},
            'accounts': [], 'agy_accounts': pending, 'agy_fences': {}, 'fences': {}})
        sync._fence_marker = Mock(return_value=None)
        sync._account_busy_for_rolling = lambda _: False
        sync._agy_lease = lambda *args: nullcontext(lambda: None)
        cleared = []
        records = []
        node._command = lambda cmd, **kw: records.append(json.loads(kw['data'])) if 'data' in kw else None

        def handle(_name, scope, verb):
            if verb == 'agy-fence':
                return {'phase': 'fenced', 'operation_id': scope['operation_id']}
            if verb == 'agy-restore-source':
                return {}
            self.assertEqual(('agy-control', 'rebuild'), (verb, scope['action']))
            cleared.append(scope['account_id'])
            return {'environment': {'environment_id': scope['environment_id'], 'generation': 5, 'account_id': None,
                'gateway_account_id': 27, 'platform': 'antigravity', 'name': 'agy:27', 'fingerprint_json': '{}',
                'state': 'stopped', 'isolation_version': 2, **dict.fromkeys(old_roles)}}

        def switch(*args, **kwargs):
            remote.add_container(_FakeContainer('new', name, new_ctrl.id,
                {**control.labels, 'vibebench.release': self.new_rel}, network=net, env=control.attrs['Config']['Env']))
            return {'state': 'prepared', 'release': self.new_rel, 'account_release': self.old_rel, 'container_id': 'new'}

        node.agy_environment = handle
        installer = SimpleNamespace(release=self.new_rel, account_release=self.old_rel, prepare=switch,
            prefetch_images=lambda *args, **kwargs: (self.old_rel, new_ctrl, image))
        with patch('cluster_synchronization.notify_remote_node_completed'):
            remote.containers.get('sender-27').start()
            with self.assertRaisesRegex(NodeSynchronizationWait, '停止回执'):
                sync.install(installer, node_id, 1)
            remote.containers.get('sender-27').stop()
            self.assertEqual('ready', sync.install(installer, node_id, 1)['phase'])
        self.assertEqual([27], cleared)
        self.assertEqual({}, records[-1]['environments'])
        self.assertEqual(['27', '29'], json.loads(journal.read_text())['agy_cleared'])
        with closing(self._db()) as db:
            self.assertEqual(2, db.execute("SELECT count(*) FROM account_environments WHERE state='stopped' "
                "AND sender_container_id IS NULL").fetchone()[0])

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

    def test_rolling_reentry_skips_refence_after_source_restored_and_compensates_residual_lease(self) -> None:
        """P0-01 + P0-02 回归：
        1) 已完成 restore-source 后重入 _install_rolling 不再重复 fence，直接续办恢复；
        2) 已恢复账号遗留 lease_release_failed 时，重入先补归还租约再推进 completed，不再永久卡死。"""
        import uuid

        node_id, row, _svc, sync, remote, fake_node, ctrl_name, _net_name = self._build_sync_fixture('d')
        node_key = row['node_key']
        journal = fake_node.private / 'maintenance/current.json'
        journal.parent.mkdir(parents=True, exist_ok=True)
        env_agy = '1' * 32
        env_cc = '2' * 32

        # 1. P0-01：上一轮仅落盘了 agy_fences / fences（模拟节点已写 cancelled 墓碑但回执丢失、中央尚未记
        #    agy_source_restored / source_restored），重入时严禁再次 fence，直接进入恢复流程幂等续办。
        fake_node.agy_environment = Mock(side_effect=AssertionError('agy_fences 已登记，不得重复调用 agy-fence'))
        fake_node.fence_environment = Mock(side_effect=AssertionError('fences 已登记，不得重复调用 fence'))
        restored_calls: list[tuple[str, set[str]]] = []

        def _fake_restore_agy(_n, _name, j, *, preserve=True, lease_checks=None, release_lease=None, only_account_keys=None):
            restored_calls.append(('agy', set(only_account_keys or ())))
            for k in (only_account_keys or ()):
                j.setdefault('agy_restored', []).append(k)
                if release_lease:
                    release_lease('agy', k)

        def _fake_restore_cc(_n, _name, j, *, preserve=True, lease_checks=None, release_lease=None, only_account_keys=None):
            restored_calls.append(('claude', set(only_account_keys or ())))
            for k in (only_account_keys or ()):
                j.setdefault('restored_accounts', []).append(k)
                if release_lease:
                    release_lease('claude', k)

        sync._restore_agy_accounts = _fake_restore_agy
        sync._restore_accounts = _fake_restore_cc
        sync._apply_tui_kernel = Mock()
        sync._clear_remote_node_rollout = Mock()
        sync._account_busy_for_rolling = lambda _gid: False
        sync._agy_lease = lambda _item, _j: nullcontext(lambda: None)
        sync._lease = lambda _acct, _j: nullcontext(lambda: None)
        sync.version = None

        job_p01 = {
            'job_id': uuid.uuid4().hex,
            'node_id': node_id,
            'node_key': node_key,
            'journal': str(journal),
            'phase': 'rolling',
            'rolling_mode': True,
            'rolling_started_at': time.time(),
            'rebuild_needed': True,
            'old_release': self.old_rel,
            'target_release': self.new_rel,
            'target_account_release': self.new_rel,
            'control_result': {'state': 'prepared', 'release': self.new_rel, 'account_release': self.new_rel, 'container_id': 'c-new'},
            'agy_accounts': [{'account_id': 27, 'assignment_revision': 1, 'environment': {'environment_id': env_agy, 'generation': 5, 'state': 'ready'}}],
            'accounts': [{'account': {'id': 1, 'name': 'cc1', 'cc2api_account_id': 101, 'assignment_revision': 1}, 'environment': {'environment_id': env_cc, 'generation': 3, 'state': 'ready'}}],
            'agy_fences': {'27': {'operation_id': 'op', 'account_id': 27}},
            'fences': {'1': {'operation_id': 'op', 'account_id': 1}},
            'agy_source_restored': [],
            'source_restored': [],
            'agy_restored': [],
            'agy_cleared': [],
            'restored_accounts': [],
            'account_failures': {'agy:27': {'code': 'restore_failed'}, 'claude:1': {'code': 'restore_failed'}},
        }
        installer = SimpleNamespace(release=self.new_rel, account_release=self.new_rel)
        with patch('cluster_synchronization.notify_remote_node_completed'):
            res1 = sync._install_rolling(installer, node_id, 1, row, fake_node, remote, ctrl_name, None, job_p01, None)
        self.assertEqual('ready', res1['phase'])
        self.assertEqual('completed', job_p01['phase'])
        self.assertEqual([('agy', {'27'}), ('claude', {'1'})], restored_calls)
        fake_node.agy_environment.assert_not_called()
        fake_node.fence_environment.assert_not_called()

        # 2. P0-02：账号已恢复但残留租约（lease_release_failed），重入必须先补归还租约并完成作业，绝不永久卡死。
        released_paths: list[tuple[str, dict]] = []
        sync._release_residual_lease = lambda path, proof: released_paths.append((path, proof))
        job_p02 = {
            'job_id': uuid.uuid4().hex,
            'node_id': node_id,
            'node_key': node_key,
            'journal': str(journal),
            'phase': 'rolling',
            'rolling_mode': True,
            'rolling_started_at': time.time(),
            'rebuild_needed': True,
            'old_release': self.old_rel,
            'target_release': self.new_rel,
            'target_account_release': self.new_rel,
            'control_result': {'state': 'prepared', 'release': self.new_rel, 'account_release': self.new_rel, 'container_id': 'c-new'},
            'agy_accounts': [{'account_id': 27, 'assignment_revision': 1, 'environment': {'environment_id': env_agy, 'generation': 5, 'state': 'ready'}}],
            'accounts': [{'account': {'id': 1, 'name': 'cc1', 'cc2api_account_id': 101, 'assignment_revision': 1}, 'environment': {'environment_id': env_cc, 'generation': 3, 'state': 'ready'}}],
            'agy_restored': ['27'],
            'agy_cleared': [],
            'restored_accounts': ['1'],
            'agy_leases': {'27': {'owner': 'node-sync:27', 'generation': 'g-agy'}},
            'leases': {'1': {'owner': 'node-sync:1', 'generation': 'g-cc'}},
            'account_failures': {
                'agy:27': {'account_id': 27, 'kind': 'agy', 'code': 'lease_release_failed', 'reason': '等待补归还'},
                'claude:1': {'account_id': 1, 'kind': 'claude', 'code': 'lease_release_failed', 'reason': '等待补归还'},
            },
        }
        with patch('cluster_synchronization.notify_remote_node_completed'):
            res2 = sync._install_rolling(installer, node_id, 1, row, fake_node, remote, ctrl_name, None, job_p02, None)
        self.assertEqual('ready', res2['phase'])
        self.assertEqual('completed', job_p02['phase'])
        self.assertEqual({}, job_p02['agy_leases'])
        self.assertEqual({}, job_p02['leases'])
        self.assertEqual({}, job_p02['account_failures'])
        self.assertEqual(
            [('/admin/runtime/accounts/27/lease', {'owner': 'node-sync:27', 'generation': 'g-agy'}),
             ('/admin/runtime/accounts/101/lease', {'owner': 'node-sync:1', 'generation': 'g-cc'})],
            released_paths,
        )

    def test_rolling_restored_cc_account_emits_predecessor_proof_while_sibling_waits(self) -> None:
        """P1-04 回归：节点处于 rolling 且兄弟号等待时，已滚完且已归还租约的 CC 账号必须生成前驱证明，未滚完账号不得生成。"""
        store = ClusterStore(self._db, threading.RLock())
        svc = ClusterService(store, self.tmp / 'cluster', Mock(), self.tmp / 'transports')
        env_done = '3' * 32
        env_wait = '4' * 32
        node_cfg = json.dumps({'host': '1.2.3.4', 'data_root': '/node-data'})
        conn = self._db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO cluster_nodes(node_key,name,kind,enabled,config_json,preparation_json,revision,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        self.node_key, 'remote-cc', 'ssh', 1, node_cfg,
                        json.dumps({'state': 'preparing', 'phase': 'rolling',
                                    'release': self.new_rel, 'current_release': self.new_rel}),
                        1, time.time(),
                    ),
                )
                node_id = conn.execute("SELECT id FROM cluster_nodes WHERE node_key=?", (self.node_key,)).fetchone()[0]
                for aid, name, gid, eid in ((1, 'cc1', 101, env_done), (2, 'cc2', 102, env_wait)):
                    conn.execute(
                        "INSERT INTO accounts(id,name,profile_path,cc2api_account_id) VALUES(?,?,?,?)",
                        (aid, name, f'profiles/{name}', gid),
                    )
                    conn.execute(
                        "INSERT INTO account_environments(environment_id,account_id,name,fingerprint_json,generation,state,isolation_version) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (eid, aid, name, '{}', 9, 'ready', 2),
                    )
                    conn.execute(
                        "UPDATE account_node_assignments SET node_id=?, revision=?, phase=? WHERE account_id=?",
                        (node_id, 4, 'ready', aid),
                    )
        finally:
            conn.close()

        node_private = svc.private_root / self.node_key
        node_private.mkdir(parents=True, exist_ok=True)
        svc.connection = lambda _nid: SimpleNamespace(private=node_private)
        acct_done = {'id': 1, 'cc2api_account_id': 101}
        acct_wait = {'id': 2, 'cc2api_account_id': 102}
        journal = {
            'phase': 'rolling',
            'rolling_mode': True,
            'node_id': node_id,
            'node_key': self.node_key,
            'target_release': self.new_rel,
            'config_sha256': hashlib.sha256(node_cfg.encode()).hexdigest(),
            'target_account_release': self.new_rel,
            'old_account_release': self.old_rel,
            'accounts': [{'account': acct_done}, {'account': acct_wait}],
            'fences': {
                '1': {'environment_id': env_done, 'assignment_revision': 4, 'generation': 8},
                '2': {'environment_id': env_wait, 'assignment_revision': 4, 'generation': 8},
            },
            'restored_accounts': ['1'],
            'leases': {},
            'account_failures': {'claude:2': {'account_id': 2, 'kind': 'claude', 'code': 'waiting', 'reason': 'busy'}},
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
        atomic_json(node_private / 'maintenance/current.json', journal)
        runtime = SimpleNamespace(deployment=self.deployment, release_id=self.new_rel, account_release_id=self.new_rel)
        svc.synchronization = SimpleNamespace(runtime=runtime, wake=Mock())

        with patch.dict(os.environ, {
            'V3_UPDATE_GATE_DIR': str(self.gate),
            'V3_DEPLOYMENT_ID': self.deployment,
            'V3_RELEASE': self.new_rel,
            'V3_ACCOUNT_RELEASE': self.new_rel,
        }):
            proofs_done = svc.tui_transport_predecessors(
                acct_done, runtime, {'environment_id': env_done, 'generation': 9, 'release_id': self.new_rel}
            )
            proofs_wait = svc.tui_transport_predecessors(
                acct_wait, runtime, {'environment_id': env_wait, 'generation': 9, 'release_id': self.new_rel}
            )
            # 该账号在更早一批次中已经恢复，另一账号等待导致任务被下一批接管。
            older = 'ci-80-1'
            archived = {**journal, 'job_id': 'a' * 32, 'superseded_by': 'b' * 32,
                        'old_account_release': older, 'target_account_release': self.old_rel,
                        'fences': {'1': {**journal['fences']['1'], 'generation': 7}}}
            archive_path = node_private / 'maintenance' / (archived['job_id'] + '.json')
            atomic_json(archive_path, archived)
            binding = {'environment_id': env_done, 'generation': 9, 'release_id': self.new_rel}
            chain = svc.tui_transport_predecessors(acct_done, runtime, binding)
            self.assertEqual([(8, self.old_rel), (7, older)], [(p['generation'], p['release_id']) for p in chain])
            atomic_json(archive_path, {**archived, 'leases': {'1': {'owner': 'held'}}})
            self.assertEqual(proofs_done, svc.tui_transport_predecessors(acct_done, runtime, binding))
            # 同一账号若直接越过了中间版本，前驱发行以原三角色来源为准。
            origin = {'account_id': 1, 'gateway_account_id': 101, 'generation': 8, 'revision': 4, 'release': older}
            atomic_json(node_private / 'maintenance/current.json', {**journal, 'carried_origins': {env_done: origin}})
            chain = svc.tui_transport_predecessors(acct_done, runtime, binding)
            self.assertEqual([(8, older)], [(p['generation'], p['release_id']) for p in chain])
            # 只接管其他账号时，本账号没有新的隔离动作，仍须核对旧作业的前驱回执。
            atomic_json(archive_path, {**journal, 'job_id': 'a' * 32, 'superseded_by': 'b' * 32,
                                       'target_release': self.old_rel})
            inherited = {**journal, 'job_id': 'b' * 32, 'previous_rolling': 'a' * 32, 'carry_only': True,
                         'old_release': self.old_rel, 'carried_origins': {env_wait: {}},
                         'restored_accounts': [], 'fences': {}}
            atomic_json(node_private / 'maintenance/current.json', inherited)
            self.assertEqual(proofs_done, svc.tui_transport_predecessors(acct_done, runtime, binding))
            atomic_json(node_private / 'maintenance/current.json', {**inherited, 'job_id': 'c' * 32})
            self.assertEqual([], svc.tui_transport_predecessors(acct_done, runtime, binding))
        self.assertEqual(1, len(proofs_done), '已滚完且已归还租约的 CC 账号必须产出前驱证明')
        self.assertEqual((101, 8, self.old_rel), (proofs_done[0]['account_id'], proofs_done[0]['generation'], proofs_done[0]['release_id']))
        self.assertEqual([], proofs_wait, '尚未滚完的兄弟 CC 账号不得提前产出前驱证明')


if __name__ == '__main__':
    unittest.main()
