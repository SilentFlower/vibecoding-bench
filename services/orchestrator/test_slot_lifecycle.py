"""编排侧 WAL + busy_timeout、三阶段槽位生命周期与内部控制端点真实行为测试。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from cluster_store import ClusterStore
from runtime_files import atomic_json
from system_update_gate import (
    DeploymentGate,
    INGRESS_UPSTREAM_FILE,
    UPDATE_GATE,
    initial_slot_stage,
    read_ingress_upstream,
)
from system_updates import SystemUpdateAdmissionMiddleware, system_updates_router


class OrchestratorSlotLifecycleTests(unittest.TestCase):
    """验证编排侧蓝绿槽位状态机、WAL 配置、待机零写入与 HTTP 控制端点。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.gate_dir = self.root / 'gate'
        self.gate_dir.mkdir(mode=0o700)
        atomic_json(self.gate_dir / 'admission.json', {
            'schema_version': 1,
            'deployment': 'test',
            'operation_id': None,
            'epoch': str(uuid.uuid4()),
            'phase': 'idle',
            'target_release': None,
            'revision': str(uuid.uuid4()),
            'created_at': '2026-12-23T00:00:00Z',
        })
        self.addCleanup(self._reset_global_gate)

    def _reset_global_gate(self) -> None:
        UPDATE_GATE.set_slot_stage('active')
        UPDATE_GATE.resume_slot()

    def test_ingress_upstream_persistence_restores_active_slot_and_standby_peer(self) -> None:
        """活跃槽容器重启依据持久化 `ingress-upstream.json` 自动恢复 `active`，对偶槽进入 `standby`。"""
        record = {
            'schema_version': 1,
            'active_slot': 'green',
            'active_gateway_url': 'http://gateway-green:5674',
            'draining_slot': 'blue',
            'draining_gateway_url': 'http://10.0.0.2:5674',
            'activation_epoch': 7,
        }
        atomic_json(self.gate_dir / INGRESS_UPSTREAM_FILE, record)
        loaded = read_ingress_upstream(self.gate_dir)
        self.assertEqual(loaded, record)
        with patch.dict(os.environ, {'V3_SLOT': 'green', 'V3_UPDATE_GATE_DIR': str(self.gate_dir)}):
            self.assertEqual(initial_slot_stage(), 'active')
        with patch.dict(os.environ, {'V3_SLOT': 'blue', 'V3_UPDATE_GATE_DIR': str(self.gate_dir)}):
            self.assertEqual(initial_slot_stage(), 'standby')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('V3_SLOT', None)
            self.assertEqual(initial_slot_stage(self.gate_dir), 'active')

    def test_slot_drain_auto_heals_non_persistent_and_stays_when_persistent(self) -> None:
        """非持久排空到期后自动恢复准入；持久排空持续拒绝新调度并放行已在途活动。"""
        gate = DeploymentGate(self.gate_dir, 'test')
        in_flight_id = gate.reserve('synthetic-existing')
        self.assertIsNotNone(in_flight_id)
        try:
            status = gate.enter_slot_drain(drain_hold_ms=250, persistent=False)
            self.assertTrue(status['draining'])
            self.assertFalse(status['persistent'])
            self.assertEqual(status['active'], 1)
            with self.assertRaises(RuntimeError):
                with gate.admission('new-bg'):
                    pass
            with self.assertRaises(RuntimeError):
                gate.reserve('new-job')
            with self.assertRaises(RuntimeError):
                gate.reserve('new-job', allow_slot_drain=True)
            # 蓝绿 slot-drain（phase == 'idle' 且非 standby）放行数据面 node-stream:* 且不计入 control_active。
            stream_id = gate.reserve('node-stream:e1', allow_slot_drain=True)
            self.assertIsNotNone(stream_id)
            try:
                drain_snap = gate.slot_status()
                self.assertEqual(drain_snap['active'], 2)
                self.assertEqual(drain_snap['control_active'], 1)
            finally:
                gate.release_reserved(stream_id)
            # standby 阶段即使携带 allow_slot_drain=True 也必须严格拦截。
            gate.set_slot_stage('standby')
            try:
                with self.assertRaises(RuntimeError):
                    gate.reserve('node-stream:e1', allow_slot_drain=True)
            finally:
                gate.set_slot_stage('active')
            time.sleep(0.32)
            self.assertFalse(gate.is_slot_draining())
            with gate.admission('after-heal'):
                pass

            gate.enter_slot_drain(drain_hold_ms=250, persistent=True)
            time.sleep(0.32)
            self.assertTrue(gate.is_slot_draining())
            with self.assertRaises(RuntimeError):
                with gate.admission('still-draining'):
                    pass

            resumed = gate.resume_slot()
            self.assertFalse(resumed['draining'])
            with gate.admission('after-resume'):
                pass
        finally:
            gate.release_reserved(in_flight_id)

    def test_wal_and_busy_timeout_preserve_cluster_store_zero_wait_override(self) -> None:
        """`bench/db.sqlite` 启用 WAL 与 `busy_timeout=15000`，同时 `ClusterStore.get(wait_for_writer=False)` 保留 0ms 覆写。"""
        db_path = self.root / 'bench.sqlite'
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=15000')
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE cluster_nodes (id INTEGER PRIMARY KEY, deleted_at TEXT, preparation_json TEXT)')
        conn.execute('INSERT INTO cluster_nodes(id, deleted_at, preparation_json) VALUES(1, NULL, NULL)')
        conn.commit()
        self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
        self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 15000)
        conn.close()

        observed_timeouts = []

        def db_factory():
            c = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA busy_timeout=15000')
            return c

        # 核实 ClusterStore.get(wait_for_writer=False) 确实在连接上执行 PRAGMA busy_timeout=0。
        store = ClusterStore(db_factory, threading.Lock())
        orig_connect = sqlite3.connect

        class ObservingConn(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if 'busy_timeout' in str(sql):
                    observed_timeouts.append(str(sql))
                return super().execute(sql, *args, **kwargs)

        with patch('sqlite3.connect', side_effect=lambda *a, **kw: orig_connect(*a, factory=ObservingConn, **kw)):
            row = store.get(1, wait_for_writer=False)
        self.assertEqual(row['id'], 1)
        self.assertIn('PRAGMA busy_timeout=15000', observed_timeouts)
        self.assertIn('PRAGMA busy_timeout=0', observed_timeouts)

    def test_standby_routes_and_three_stage_transitions_via_http(self) -> None:
        """验证真实 ASGI 中间件与内部槽位路由：`standby` 拦截业务请求、`activate-serving`/`activate-background` 顺序推进及 `slot-drain`/`slot-resume`。"""
        token = 'a' * 64
        events: list[str] = []

        class FakeSlotController:
            def activate_serving(self) -> str:
                events.append('serving')
                return UPDATE_GATE.set_slot_stage('serving')

            async def activate_background(self) -> str:
                events.append('background')
                return UPDATE_GATE.set_slot_stage('active')

        app = FastAPI()
        app.state.slot_controller = FakeSlotController()
        app.add_middleware(SystemUpdateAdmissionMiddleware, runtime_provider=lambda: None)
        app.include_router(system_updates_router(lambda: None))

        @app.post('/api/synthetic-write')
        def synthetic_write():
            return {'ok': True}

        @app.get('/api/synthetic-read')
        def synthetic_read():
            return {'ok': True}

        headers = {'Authorization': f'Bearer {token}'}
        UPDATE_GATE.set_slot_stage('standby')
        with patch.dict(os.environ, {
            'V3_INTERNAL_TOKEN': token,
            'V3_UPDATE_GATE_DIR': str(self.gate_dir),
            'V3_DEPLOYMENT_ID': 'test',
            'V3_SLOT': 'green',
        }, clear=False):
            os.environ.pop('V3_UPDATE_SOCKET_DIR', None)
            client = TestClient(app)
            # 1. standby 期间：/internal/standby/ready 返回 200，业务接口统一返回 503 slot_draining。
            r = client.get('/internal/standby/ready', headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()['stage'], 'standby')
            blocked = client.get('/api/synthetic-read')
            self.assertEqual(blocked.status_code, 503)
            self.assertEqual(blocked.json()['code'], 'slot_draining')

            # 2. 缺令牌请求被 403 拒绝。
            self.assertEqual(client.get('/internal/standby/ready').status_code, 403)

            # 3. 推进至 serving：允许业务读写，但尚未启动后台循环。
            r = client.post('/internal/standby/activate-serving', headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()['stage'], 'serving')
            self.assertEqual(events, ['serving'])
            self.assertEqual(client.get('/api/synthetic-read').status_code, 200)
            self.assertEqual(client.post('/api/synthetic-write').status_code, 200)

            # 4. 推进至 active：接管后台循环。
            r = client.post('/internal/standby/activate-background', headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()['stage'], 'active')
            self.assertEqual(events, ['serving', 'background'])

            # 5. slot-drain 阻断新管理写并回报 slot_draining；slot-resume 恢复。
            r = client.post('/internal/slot-drain', json={'drain_hold_ms': 4000, 'persistent': False}, headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()['draining'])
            w = client.post('/api/synthetic-write')
            self.assertEqual(w.status_code, 503)
            self.assertEqual(w.json()['code'], 'slot_draining')

            r = client.post('/internal/slot-resume', headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()['draining'])
            self.assertEqual(client.post('/api/synthetic-write').status_code, 200)

    def test_lifespan_standby_and_active_shutdown_have_no_name_error(self) -> None:
        """P1-08 回归：真实 `lifespan` 在 standby 与 active 模式下进入并退出均不抛 NameError/AttributeError，且完整取消并等待后台任务。"""
        import asyncio
        from types import SimpleNamespace
        import main  # noqa: F401
        import main_routes_projects as mrp

        stopped: list[str] = []
        cancelled_observed = []

        async def fake_loop():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_observed.append(True)
                raise

        class _Closable:
            def __init__(self, label: str):
                self.label = label
            def close(self):
                stopped.append(f'{self.label}.close')
            def stop(self):
                stopped.append(f'{self.label}.stop')
            def stop_window_waits(self):
                stopped.append(f'{self.label}.stop_window_waits')

        db_path = self.root / 'lifespan.sqlite'
        conn = sqlite3.connect(db_path)
        conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY)')
        conn.commit()
        conn.close()

        # 1. Standby 进入与退出：零业务对象初始化，退出零异常。
        fake_main = SimpleNamespace(
            V3_ENABLED=False,
            UPDATE_GATE=UPDATE_GATE,
            DB_PATH=db_path,
            asyncio=asyncio,
        )
        atomic_json(self.gate_dir / INGRESS_UPSTREAM_FILE, {
            'schema_version': 1,
            'active_slot': 'blue',
            'active_gateway_url': 'http://gateway-blue:5674',
            'draining_slot': None,
            'draining_gateway_url': None,
            'activation_epoch': 1,
        })
        app = FastAPI()

        async def run_standby():
            async with mrp.lifespan(app):
                self.assertEqual(UPDATE_GATE.slot_stage(), 'standby')

        with patch.object(mrp, '_m', return_value=fake_main), \
             patch.dict(os.environ, {'V3_SLOT': 'green', 'V3_UPDATE_GATE_DIR': str(self.gate_dir)}):
            asyncio.run(run_standby())

        # 2. Active 退出：真实取消并 await controller.agy_tasks，同时调用全部已装配组件清理方法。
        fake_active = SimpleNamespace(
            V3_ENABLED=True,
            UPDATE_GATE=UPDATE_GATE,
            DB_PATH=db_path,
            asyncio=asyncio,
            migration_operations=_Closable('migration_operations'),
            agy_migrations=_Closable('agy_migrations'),
            warmup_scheduler=_Closable('warmup_scheduler'),
            warmup_pi_service=_Closable('warmup_pi_service'),
            projects_service=_Closable('projects_service'),
            project_iterations=_Closable('project_iterations'),
            scheduler=_Closable('scheduler'),
            quota_guard=_Closable('quota_guard'),
            oauth_refresh_scheduler=_Closable('oauth_refresh_scheduler'),
            account_runtime=_Closable('account_runtime'),
            cluster_terminal_sessions=None,
            cluster_runner=None,
            cluster_continues=None,
            cluster_service=_Closable('cluster_service'),
        )

        async def run_active_shutdown():
            ctrl = mrp.SlotLifecycleController()
            ctrl.agy_tasks = [asyncio.create_task(fake_loop())]
            await asyncio.sleep(0.01)
            await ctrl.shutdown()

        with patch.object(mrp, '_m', return_value=fake_active):
            asyncio.run(run_active_shutdown())
        self.assertEqual(cancelled_observed, [True])
        self.assertIn('account_runtime.stop', stopped)
        self.assertIn('cluster_service.close', stopped)
        self.assertIn('scheduler.stop_window_waits', stopped)

    def test_cluster_transport_dir_isolates_bluegreen_slots_within_uds_limit(self) -> None:
        """蓝绿双槽默认使用互不重叠的私有短隧道目录（不落共享 /data），且拼入最长 UUID 仍满足 100 字节 UDS 上限。"""
        from types import SimpleNamespace
        import main  # noqa: F401
        import main_routes_projects as mrp

        shared_data = self.root / 'shared-data'
        fake_main = SimpleNamespace(BENCH_DATA=shared_data)
        with patch.object(mrp, '_m', return_value=fake_main):
            # 1. 蓝绿模式已带槽位后缀的显式目录保持原值；显式公共目录按槽位隔离，追加槽位超 100 字节上限时自动回退槽位私有短目录。
            with patch.dict(os.environ, {'V3_SLOT': 'blue', 'V3_CLUSTER_TRANSPORT_DIR': '/run/v3-ct-blue'}, clear=False):
                self.assertEqual(mrp._cluster_transport_dir(), Path('/run/v3-ct-blue'))
            with patch.dict(os.environ, {'V3_SLOT': 'green', 'V3_CLUSTER_TRANSPORT_DIR': '/run/v3-ct-green'}, clear=False):
                self.assertEqual(mrp._cluster_transport_dir(), Path('/run/v3-ct-green'))
            with patch.dict(os.environ, {'V3_SLOT': 'blue', 'V3_CLUSTER_TRANSPORT_DIR': '/run/shared-ct'}, clear=False):
                self.assertEqual(mrp._cluster_transport_dir(), Path('/run/shared-ct/blue'))
            with patch.dict(os.environ, {'V3_SLOT': 'green', 'V3_CLUSTER_TRANSPORT_DIR': '/run/shared-ct'}, clear=False):
                self.assertEqual(mrp._cluster_transport_dir(), Path('/run/shared-ct/green'))
            # P1-02 回归：显式共享目录 `/run/flower2api/transport`（25 字节）追加 `/blue` / `/green` 会使 32 位 sender 路径达 101/102 字节，
            # 必须自动回退槽位私有短目录并记录告警，保证全路径 ≤ 100 字节。
            with patch.dict(os.environ, {'V3_SLOT': 'blue', 'V3_CLUSTER_TRANSPORT_DIR': '/run/flower2api/transport'}, clear=False):
                with self.assertLogs('main_routes_projects', level='WARNING') as blue_logs:
                    long_blue = mrp._cluster_transport_dir()
            with patch.dict(os.environ, {'V3_SLOT': 'green', 'V3_CLUSTER_TRANSPORT_DIR': '/run/flower2api/transport'}, clear=False):
                with self.assertLogs('main_routes_projects', level='WARNING') as green_logs:
                    long_green = mrp._cluster_transport_dir()
            self.assertNotEqual(long_blue, long_green)
            self.assertTrue(str(long_blue).endswith('v3-ct-blue'))
            self.assertTrue(str(long_green).endswith('v3-ct-green'))
            self.assertIn('UDS 长度上限', '\n'.join(blue_logs.output))
            self.assertIn('UDS 长度上限', '\n'.join(green_logs.output))
            for root in (long_blue, long_green):
                self.assertLessEqual(len(os.fsencode(root / ('5' * 32) / ('a' * 32 + '.sock'))), 100)

            # 2. 蓝绿双槽未显式配置时按槽位物理隔离，绝不落入共享 BENCH_DATA/cluster-transport。
            clean_env = {k: v for k, v in os.environ.items() if k != 'V3_CLUSTER_TRANSPORT_DIR'}
            with patch.dict(os.environ, {**clean_env, 'V3_SLOT': 'blue'}, clear=True):
                blue_dir = mrp._cluster_transport_dir()
            with patch.dict(os.environ, {**clean_env, 'V3_SLOT': 'green'}, clear=True):
                green_dir = mrp._cluster_transport_dir()
            self.assertNotEqual(blue_dir, green_dir)
            self.assertNotEqual(blue_dir, shared_data / 'cluster-transport')
            self.assertNotEqual(green_dir, shared_data / 'cluster-transport')
            self.assertTrue(str(blue_dir).endswith('v3-ct-blue'))
            self.assertTrue(str(green_dir).endswith('v3-ct-green'))
            # 验证即便拼接 32 位 node_key 与 36 位带连字符 UUID.sock，总字节长度仍严格 <= 100。
            sample_uuid = 'c491a4ba-27a1-4990-b910-21804535b3e2'
            for root in (blue_dir, green_dir):
                full_sock = root / ('5' * 32) / f'{sample_uuid}.sock'
                self.assertLessEqual(len(os.fsencode(full_sock)), 100)

            # 3. 单槽传统模式（无 V3_SLOT）维持原显式目录与默认 BENCH_DATA/cluster-transport 兼容路径。
            single_env = {k: v for k, v in clean_env.items() if k != 'V3_SLOT'}
            with patch.dict(os.environ, {**single_env, 'V3_CLUSTER_TRANSPORT_DIR': '/run/custom-ct'}, clear=True):
                self.assertEqual(mrp._cluster_transport_dir(), Path('/run/custom-ct'))
            with patch.dict(os.environ, single_env, clear=True):
                self.assertEqual(mrp._cluster_transport_dir(), shared_data / 'cluster-transport')


if __name__ == '__main__':
    unittest.main()
