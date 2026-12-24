"""Wave 4 控制面蓝绿切流、在线热备隔离、活跃账号延后滚动与 schema 2 同协议刷新真实测试。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from install_system_updater import REPO, SOURCE_FILES
from runtime_files import atomic_json, atomic_text
from source_layout import source_path
from system_update_bluegreen import (
    FallbackToOfflinePath,
    ONLINE_DDL_MAX_DURATION_MS,
    TRANSIENT_ENV_LOCK_BLOCKER,
    check_additive_schema_only,
    describe_orchestrator_blockers,
    drain_retired_slot,
    has_only_transient_env_lock_blockers,
    inspect_bluegreen_migrations,
    online_backup_databases,
    orchestrator_has_long_tasks,
    read_sqlite_schema_snapshot,
    reconcile_bluegreen_commit,
    supports_bluegreen_images,
    supports_online_ddl_image,
    wait_source_orchestrator_quiesced,
    write_ingress_upstream,
    zero_ddl_migrations_required,
)
from system_update_database import restore_snapshot, verify_snapshot
from system_update_gate import INGRESS_UPSTREAM_FILE, read_ingress_upstream
from system_update_host import HostDeployment
from system_update_image_records import _managed_control
import system_updater as system_updater_mod
from system_updater import SystemUpdater, UpdateConflict
from upgrade_system_updater import adopt_bluegreen, recover_upgrade, upgrade
import test_system_updater as updater_tests
import test_system_upgrade as upgrade_tests


def _init_migrated_sqlite(path: Path, steps: list[tuple[str, int, str]]) -> None:
    """在临时目录建立带 `system_schema_migrations` 台账的真实 WAL SQLite 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute(
            'CREATE TABLE system_schema_migrations (migration_id TEXT PRIMARY KEY, version INTEGER NOT NULL, checksum TEXT NOT NULL)'
        )
        conn.executemany(
            'INSERT INTO system_schema_migrations(migration_id, version, checksum) VALUES(?, ?, ?)',
            steps,
        )
        conn.execute('CREATE TABLE sample_data (id INTEGER PRIMARY KEY, val TEXT)')
        conn.execute("INSERT INTO sample_data(id, val) VALUES(1, 'live-row')")
        conn.commit()
    finally:
        conn.close()


class BlueGreenDeploymentStub(updater_tests.FakeDeployment):
    """覆盖完整控制面蓝绿生命周期的受控宿主测试桩，精确记录每一次调用顺序与失败注入点。"""

    def __init__(self, root: Path, data: Path, *, fail_at: str | None = None,
                 fallback_after_backup: bool = False, blue_active_accounts: list[int] | None = None,
                 local_account_id: int = 27, blue_orch_ready_sequence: list[dict] | None = None) -> None:
        super().__init__()
        self.root = root
        self.data = data
        self.gate = root / 'gate'
        self.fail_at = fail_at
        self.fallback_after_backup = fallback_after_backup
        self.local_account_id = local_account_id
        self.blue_active_accounts = list(blue_active_accounts or [])
        self.blue_orch_ready_sequence = list(blue_orch_ready_sequence or [])
        self.blue_orch_ready_calls = 0
        self.blue_drain_polls = 0
        self.events: list[tuple] = []
        self.rollout_calls: list[str] = []
        self.firewall_updates: list[list[str]] = []
        self.env_committed = False
        self.blue_released = threading.Event()

    def supports_local_rollout(self, original, selected) -> bool:
        return True

    def fast_transition(self, original, selected) -> bool:
        return True

    def capture(self, *args, **kwargs):
        return {'controls': {}, 'environments': [], 'metadata': {}, 'env_sha256': 'a' * 64}

    def cancel_inference(self, *args):
        return True

    def can_bluegreen_cutover(self, operation, selected, plan):
        self.events.append(('can_bluegreen_cutover',))
        if hasattr(self, 'cutover_verdict') and self.cutover_verdict is not None:
            return self.cutover_verdict
        return {
            'decision': 'bluegreen',
            'source_slot': 'blue',
            'reason': '数据库迁移台账已与目标版本一致',
            'migration_mode': 'zero',
            'pending_migrations': {'bench': [], 'gateway': []},
        }

    def online_backup_databases(self, operation):
        self.events.append(('online_backup_databases',))
        return online_backup_databases(self, operation)

    def zero_ddl_migrations_ok(self, operation, selected, plan, *, database_dir=None):
        self.events.append(('zero_ddl_migrations_ok', database_dir.name if database_dir else None))
        if self.fallback_after_backup:
            return False
        return True

    def prepare_standby_slot(self, operation, selected, source_slot, target_slot):
        self.events.append(('prepare_standby_slot', source_slot, target_slot))
        if self.fail_at == 'prepare_standby':
            raise ValueError('合成待机启动失败')
        return 'V3_RELEASE=ci-124-1\n'

    def wait_standby_ready(self, slot, deadline):
        self.events.append(('wait_standby_ready', slot))
        if self.fail_at == 'standby_ready':
            raise TimeoutError('合成待机就绪超时')
        return {'gateway': {'ready': True, 'stage': 'standby'}, 'orchestrator': {'ready': True, 'stage': 'standby'}}

    def slot_controls(self, slot=None, *, require_both=True):
        ip_prefix = '10.88.0.' if slot == 'blue' else '10.88.1.'
        return {
            'gateway': {'Id': f'gw-{slot}', 'State': {'Running': True, 'Status': 'running'},
                        'NetworkSettings': {'Networks': {'flower2api-test': {'IPAddress': ip_prefix + '2'}}}},
            'orchestrator': {'Id': f'orch-{slot}', 'State': {'Running': True, 'Status': 'running'},
                             'NetworkSettings': {'Networks': {'flower2api-test': {'IPAddress': ip_prefix + '3'}}}},
        }

    def refresh_account_firewall(self, control_containers, *, timeout=10):
        ids = sorted(item['Id'] for item in control_containers)
        self.firewall_updates.append(ids)
        self.events.append(('refresh_account_firewall', ids))
        return set(ids)

    def ingress_request(self, path, body=None, timeout=10.0):
        self.events.append(('ingress_request', path, body))
        if path == '/_ingress/switch' and self.fail_at == 'after_release_switch':
            raise RuntimeError('合成提交后切流网络异常')
        if path == '/_ingress/status':
            busy = 1 if (self.blue_active_accounts and not self.blue_released.is_set()) else 0
            return {'upstreams': {'http://gateway-blue:5674': {'http_active': 0, 'sse_active': busy, 'ws_active': 0}}}
        return {'ok': True}

    def slot_request(self, slot, service, path, body=None, timeout=15.0):
        self.events.append(('slot_request', slot, service, path, body))
        if (path == '/internal/slot-drain' and service == 'orchestrator'
                and isinstance(body, dict) and body.get('drain_hold_ms') == 4000
                and body.get('persistent') is False and self.fail_at == 'orch_slot_drain_in_hold'):
            raise RuntimeError('合成暂存窗内编排排空失败')
        if path == '/internal/standby/activate-serving' and self.fail_at == 'activate_serving':
            raise ValueError('合成绿组 serving 激活失败')
        if path == '/internal/standby/ready':
            if slot == 'blue' and service == 'orchestrator' and self.blue_orch_ready_sequence:
                idx = min(self.blue_orch_ready_calls, len(self.blue_orch_ready_sequence) - 1)
                self.blue_orch_ready_calls += 1
                return dict(self.blue_orch_ready_sequence[idx])
            return {'ready': True, 'stage': 'active', 'control_active': 0, 'draining': True, 'activities': []}
        if path == '/admin/runtime/system-update/status':
            self.blue_drain_polls += 1
            if self.blue_active_accounts and not self.blue_released.is_set():
                return {'sse_active': 1, 'ws_active': 0, 'active': 1, 'active_accounts': list(self.blue_active_accounts)}
            return {'sse_active': 0, 'ws_active': 0, 'active': 0, 'active_accounts': []}
        return {'ok': True}

    def verify_slot_health(self, slot, operation, selected, plan=None):
        self.events.append(('verify_slot_health', slot))
        if self.fail_at == 'verify_slot_health':
            raise ValueError('合成绿组槽位健康验收失败')
        return {'gateway': {'ready': True, 'stage': 'serving'}, 'orchestrator': {'ready': True, 'stage': 'serving'}}

    def stage_local_rollout(self, operation, selected, *, rebuilt=None):
        self.events.append(('stage_local_rollout',))
        if self.local_account_id:
            return {
                'a' * 32: {
                    'environment_id': 'a' * 32,
                    'name': 'acct-27',
                    'generation': 1,
                    'gateway_account_id': self.local_account_id,
                    'state': 'queued',
                }
            }
        return {}

    def rollout_environment(self, operation, item):
        self.rollout_calls.append(item['environment_id'])
        self.events.append(('rollout_environment', item['environment_id']))
        return {'environment_id': item['environment_id'], 'state': 'updated'}

    def commit_bluegreen_env_and_upstream(self, candidate, *, source_slot, target_slot):
        self.env_committed = True
        self.events.append(('commit_bluegreen_env_and_upstream', source_slot, target_slot))
        return write_ingress_upstream(
            self.gate,
            active_slot=target_slot,
            draining_slot=source_slot,
            draining_gateway_url='http://10.88.0.2:5674',
            activation_epoch=2,
        )

    def destroy_slot(self, slot, *, graceful_seconds=15):
        self.events.append(('destroy_slot', slot, graceful_seconds))

    def drain_retired_slot(self, source_slot, target_slot, *, on_active_accounts=None, stop_event=None):
        self.events.append(('drain_retired_slot_start', source_slot, target_slot))
        return drain_retired_slot(
            self,
            source_slot,
            target_slot,
            grace_seconds=5.0,
            poll_interval=0.05,
            on_active_accounts=on_active_accounts,
            stop_event=stop_event,
        )

    def restore(self, operation, save):
        self.events.append(('offline_restore_called',))
        super().restore(operation, save)


class BlueGreenUpgradeTests(unittest.TestCase):
    """验证 Wave 4 蓝绿热切主链路、失败隔离、在线热备与 schema 2 底座同协议刷新。"""

    def _new_updater_base(self, **stub_kwargs):
        base = updater_tests.SystemUpdaterTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        data = Path(base.policy['data_root'])
        _init_migrated_sqlite(data / 'bench/db.sqlite', [('0001_init', 1, 'a' * 64)])
        _init_migrated_sqlite(data / 'gateway/gateway.sqlite', [('0001_gw', 1, 'b' * 64)])
        stub = BlueGreenDeploymentStub(base.root, data, **stub_kwargs)
        stub.policy = base.policy
        engine = base.new_engine(base.policy, stub)
        self.addCleanup(lambda: (engine.blue_drain_stop.set(), engine.blue_drain_worker.join(5) if engine.blue_drain_worker else None))
        return base, engine, stub

    def _wait_terminal(self, engine: SystemUpdater, operation_id: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            op = engine.operation(operation_id)
            if op['phase'] in ('succeeded', 'failed', 'restored', 'reconcile', 'cancelled'):
                return op
            time.sleep(0.05)
        raise AssertionError('操作未在超时内到达终态: ' + str(engine.operation(operation_id)))

    def test_online_backup_isolated_and_rejected_by_restore_snapshot(self) -> None:
        """WAL 在线热备落盘独立 `online-backup` 目录（不触碰 `database-snapshot`），且 `restore_snapshot` 严格拒绝。"""
        base, _, stub = self._new_updater_base()
        op = {
            'operation_id': str(uuid.uuid4()),
            'epoch': str(uuid.uuid4()),
            'original': {'release': base.old},
            'release_started': False,
        }
        (base.root / 'operations' / op['operation_id']).mkdir(parents=True, exist_ok=True)
        # 模拟蓝组并发开启 WAL 读事务期间执行在线热备。
        live_conn = sqlite3.connect(Path(base.policy['data_root']) / 'bench/db.sqlite')
        try:
            live_conn.execute('BEGIN')
            live_conn.execute('SELECT COUNT(*) FROM sample_data').fetchone()
            manifest = online_backup_databases(stub, op)
        finally:
            live_conn.close()
        backup_dir = base.root / 'operations' / op['operation_id'] / 'online-backup'
        self.assertTrue((backup_dir / 'manifest.json').is_file())
        self.assertFalse((base.root / 'operations' / op['operation_id'] / 'database-snapshot').exists())
        verified = verify_snapshot(backup_dir, base.policy['deployment'], op)
        self.assertEqual(verified['databases']['bench']['sha256'], manifest['databases']['bench']['sha256'])
        with self.assertRaisesRegex(ValueError, '在线热备目录'):
            restore_snapshot(Path(base.policy['data_root']), backup_dir, base.policy['deployment'], op, lambda: None)

    def test_bluegreen_happy_path_defers_blue_active_account_then_retires_blue(self) -> None:
        """零迁移蓝绿完整闭环：防火墙并集→暂存热切→活跃账号延后滚动→蓝组退场清空 draining_gateway_url→收敛防火墙→续滚完成。"""
        base, engine, stub = self._new_updater_base(blue_active_accounts=[27], local_account_id=27)
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'succeeded')
        self.assertTrue(stub.env_committed)

        # 确认切流时序：先 firewall 并集，再 hold → 非持久 drain → activate-serving → verify_slot_health → commit → switch → 持久 drain → activate-background！
        names = [e[0] for e in stub.events]
        self.assertIn('online_backup_databases', names)
        self.assertIn('verify_slot_health', names)
        self.assertNotIn('offline_restore_called', names)
        self.assertEqual(stub.firewall_updates[0], ['gw-blue', 'gw-green', 'orch-blue', 'orch-green'])
        switch_idx = stub.events.index(('ingress_request', '/_ingress/switch', {'upstream': 'http://gateway-green:5674'}))
        persistent_drain_idx = stub.events.index(
            ('slot_request', 'blue', 'gateway', '/admin/runtime/system-update/slot-drain', {'drain_hold_ms': 4000, 'persistent': True})
        )
        self.assertLess(switch_idx, persistent_drain_idx, 'P0-03：必须先完成 /_ingress/switch 切流，再将蓝组置为持久排空')

        # 切流后蓝组仍活跃持有账号 27，持久化记录带 draining_gateway_url，且账号 27 被延后滚动。
        time.sleep(0.25)
        self.assertEqual(stub.rollout_calls, [], '蓝组仍在途的账号 27 必须延后滚动，绝不能在绿组抢锁')
        upstream_mid = read_ingress_upstream(base.root / 'gate')
        self.assertEqual(upstream_mid['active_slot'], 'green')
        self.assertEqual(upstream_mid['draining_slot'], 'blue')
        self.assertEqual(upstream_mid['draining_gateway_url'], 'http://10.88.0.2:5674')

        # 释放蓝组长连接 → 蓝组优雅退场、draining_slot 清空、防火墙收敛为绿组、账号 27 自动续滚完成！
        stub.blue_released.set()
        if engine.blue_drain_worker:
            engine.blue_drain_worker.join(5)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not stub.rollout_calls:
            time.sleep(0.05)
        self.assertEqual(stub.rollout_calls, ['a' * 32])
        upstream_after = read_ingress_upstream(base.root / 'gate')
        self.assertEqual(upstream_after['active_slot'], 'green')
        self.assertIsNone(upstream_after['draining_slot'])
        self.assertIsNone(upstream_after['draining_gateway_url'])
        self.assertEqual(stub.firewall_updates[-1], ['gw-green', 'orch-green'])
        self.assertIn(('destroy_slot', 'blue', 30), stub.events)

    def test_pre_commit_green_verify_failure_rolls_back_zero_side_effects(self) -> None:
        """绿组 serving/健康验收在 /_ingress/hold 之前执行：失败时零入口暂存、零网关排空，仅销毁绿组、恢复蓝组编排并收敛防火墙。"""
        base, engine, stub = self._new_updater_base(fail_at='verify_slot_health')
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'failed')
        self.assertFalse(stub.env_committed)
        self.assertNotIn('offline_restore_called', [e[0] for e in stub.events])
        self.assertIn(('destroy_slot', 'green', 5), stub.events)
        self.assertIn(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}), stub.events)
        self.assertFalse(any(e[0] == 'ingress_request' and e[1] == '/_ingress/hold' for e in stub.events))
        self.assertFalse(any(e[:4] == ('slot_request', 'blue', 'gateway', '/admin/runtime/system-update/slot-drain') for e in stub.events))
        self.assertEqual(stub.firewall_updates[-1], ['gw-blue', 'orch-blue'])

    def test_post_release_started_failure_never_rolls_back_and_marks_reconcile(self) -> None:
        """跨过 `release_started=True` 提交点后异常：严禁回滚或恢复快照，必须进入 `reconcile`。"""
        base, engine, stub = self._new_updater_base(fail_at='after_release_switch')
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'reconcile')
        self.assertTrue(stub.env_committed)
        self.assertNotIn('offline_restore_called', [e[0] for e in stub.events])

    def test_ledger_drift_after_online_backup_falls_back_to_offline_path(self) -> None:
        """在线热备后检测到迁移台账变化时，无缝转入既有离线路径并完成升级。"""
        base, engine, stub = self._new_updater_base(fallback_after_backup=True, local_account_id=0)
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'succeeded')
        self.assertIn(('zero_ddl_migrations_ok', 'online-backup'), stub.events)
        self.assertNotIn('prepare_standby_slot', [e[0] for e in stub.events])

    def test_zero_ddl_and_long_task_predicates_and_ingress_protection(self) -> None:
        """核验零 DDL 判定、编排长任务拦截（不拦网关 API）、镜像标签校验与 `ingress` 镜像保护。"""
        self.assertTrue(supports_bluegreen_images(
            {'vibebench.control-bluegreen': '1'}, {'vibebench.control-bluegreen': '1'}
        ))
        self.assertFalse(supports_bluegreen_images({}, {'vibebench.control-bluegreen': '1'}))
        self.assertFalse(orchestrator_has_long_tasks({'gate': {'control_active': 0, 'activities': []}, 'environments': []}))
        self.assertTrue(orchestrator_has_long_tasks({'gate': {'control_active': 1, 'activities': ['job:cli:1']}, 'environments': []}))
        self.assertTrue(_managed_control({'vibebench.product': 'v3', 'vibebench.role': 'ingress'}))

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            _init_migrated_sqlite(data / 'bench/db.sqlite', [('0001_init', 1, 'a' * 64)])
            _init_migrated_sqlite(data / 'gateway/gateway.sqlite', [('0001_gw', 1, 'b' * 64)])
            rel = {
                'schema_version': 2,
                'data_compatibility': {'bench': {'contract': 6}, 'gateway': {'contract': 32}},
            }
            op = {'action': 'install', 'original': {'release': rel}}
            sel = {'release': rel}
            matching_plan = {
                'databases': {
                    'bench': {'steps': [{'id': '0001_init', 'version': 1, 'checksum': 'a' * 64}]},
                    'gateway': {'steps': [{'id': '0001_gw', 'version': 1, 'checksum': 'b' * 64}]},
                }
            }
            extra_ddl_plan = {
                'databases': {
                    'bench': {'steps': [
                        {'id': '0001_init', 'version': 1, 'checksum': 'a' * 64},
                        {'id': '0002_new_col', 'version': 2, 'checksum': 'c' * 64},
                    ]},
                    'gateway': {'steps': [{'id': '0001_gw', 'version': 1, 'checksum': 'b' * 64}]},
                }
            }
            self.assertTrue(zero_ddl_migrations_required(data, op, sel, matching_plan))
            self.assertFalse(zero_ddl_migrations_required(data, op, sel, extra_ddl_plan))

    def test_schema2_same_protocol_refresh_updates_templates_and_supports_recover(self) -> None:
        """`upgrade_system_updater.py` 支持 schema 2 同协议源码/模板/`policy.json` 摘要原子刷新与 `--recover` 回滚。"""
        base = upgrade_tests.UpdaterUpgradeTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        # 将底座策略指向 source/ 内的真实 compose 模板并置于 schema_version == 2。
        compose_src = base.root / 'source/deploy/v3/compose.yml'
        override_src = base.root / 'source/deploy/v3/compose-updates.yml'
        original_override = override_src.read_bytes()
        policy_v2 = {
            **base.policy,
            'schema_version': 2,
            'compose_file': str(compose_src),
            'compose_file_sha256': hashlib.sha256(compose_src.read_bytes()).hexdigest(),
            'override_file': str(override_src),
            'override_file_sha256': hashlib.sha256(original_override).hexdigest(),
        }
        atomic_json(base.root / 'policy.json', policy_v2)

        # 修改候选源码中的 compose-updates.yml 与 system_update_bluegreen.py，验证同协议刷新生效且保留 catalog。
        cand_override = base.source_root / 'deploy/v3/compose-updates.yml'
        new_override_text = cand_override.read_text() + '\n# 合成蓝绿模板同协议刷新标记\n'
        atomic_text(cand_override, new_override_text)
        expected_override_sha = hashlib.sha256(new_override_text.encode()).hexdigest()

        preview = base.apply(False)
        self.assertEqual(preview['status'], 'planned')
        self.assertEqual(preview['from_protocol'], 2)
        self.assertEqual(preview['to_protocol'], 2)

        upgraded = base.apply(True)
        self.assertEqual(upgraded['status'], 'upgraded')
        refreshed_policy = json.loads((base.root / 'policy.json').read_text())
        self.assertEqual(refreshed_policy['schema_version'], 2)
        self.assertEqual(refreshed_policy['override_file_sha256'], expected_override_sha)
        refreshed_state = json.loads((base.root / 'state.json').read_text())
        self.assertEqual(refreshed_state['catalog'], base.state['catalog'])

        # 再次运行无差异时返回 already-current。
        self.assertEqual(base.apply(False)['status'], 'already-current')

        # 模拟中断/待核验后的 --recover：能够精确还原 schema 2 原模板与原 policy 摘要。
        op_id = upgraded['operation_id']
        journal_path = base.root / 'updater-upgrades' / op_id / 'upgrade.json'
        journal = json.loads(journal_path.read_text())
        journal['state'] = 'needs-verification'
        atomic_json(journal_path, journal)
        recovered = recover_upgrade(
            base.root / 'policy.json',
            'synthetic-updater.service',
            op_id,
            apply=True,
            control=base.control,
            probe=base.probe,
        )
        self.assertEqual(recovered['status'], 'recovered')
        self.assertEqual(json.loads((base.root / 'policy.json').read_text()), policy_v2)
        self.assertEqual(override_src.read_bytes(), original_override)

    def test_isolated_source_files_import_bluegreen_module(self) -> None:
        """固定 `SOURCE_FILES` 独立目录经 `python -I` 可冷加载 `system_update_bluegreen` 零缺漏。"""
        with tempfile.TemporaryDirectory() as tmp:
            isolated = Path(tmp) / 'source'
            for name in SOURCE_FILES:
                target = isolated / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source_path(REPO, name).read_bytes())
            script = (
                "import importlib, sys; from pathlib import Path; "
                "src = Path(sys.argv[1]); sys.path.insert(0, str(src / 'deploy/v3')); "
                "assert sys.flags.isolated; "
                "mod = importlib.import_module('system_update_bluegreen'); "
                "assert Path(mod.__file__).is_relative_to(src)"
            )
            res = subprocess.run([sys.executable, '-I', '-c', script, str(isolated)],
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_p0_03_post_commit_crash_recovers_forward_idempotently(self) -> None:
        """P0-03 回归：提交点后切流异常落入 reconcile，使用真实 `reconcile_bluegreen_commit` 幂等前向收口，
        且 `resume()` 在存在未完成恢复操作时绝不并发启动旧槽排空线程。"""
        base, engine, stub = self._new_updater_base(fail_at='after_release_switch', local_account_id=0)
        submitted = engine.submit('install', base.request())
        reconcile_op = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(reconcile_op['phase'], 'reconcile')

        # 模拟重启前 ingress 尚未切向绿槽、门禁记录已登记 draining_slot='blue'，验证 resume() 不并发启动蓝组排空。
        self.assertIsNone(engine.blue_drain_worker)
        restarted = base.new_engine(base.policy, stub)
        self.addCleanup(lambda: (restarted.blue_drain_stop.set(), restarted.blue_drain_worker.join(5) if restarted.blue_drain_worker else None))
        stub.fail_at = None
        target_img_id = 'sha256:' + '9' * 64
        stub.verify_images = lambda sel: {'control': {'Id': target_img_id}}
        orig_slot_controls = stub.slot_controls

        def controls_with_image(slot=None, *, require_both=True):
            res = orig_slot_controls(slot, require_both=require_both)
            for item in res.values():
                item['Image'] = target_img_id
            return res

        stub.slot_controls = controls_with_image
        stub.reconcile_bluegreen_commit = lambda op, sel: reconcile_bluegreen_commit(stub, op, sel)
        with patch.object(restarted, '_recover') as mock_recover:
            restarted.resume()
            if restarted.worker:
                restarted.worker.join(5)
            mock_recover.assert_called_once()
        self.assertIsNone(restarted.blue_drain_worker, '存在未完成恢复操作时 resume() 严禁并发启动旧槽排空线程')

        # 真实调用 reconcile_bluegreen_commit 完成前向切流、持久排空、后台激活及旧槽退场！
        engine._recover(engine._operation(submitted['operation_id']))
        done = engine.operation(submitted['operation_id'])
        self.assertEqual(done['phase'], 'succeeded')
        self.assertNotIn('offline_restore_called', [e[0] for e in stub.events])
        if engine.blue_drain_worker:
            engine.blue_drain_worker.join(5)
        self.assertIn(('destroy_slot', 'blue', 30), stub.events)

    def test_p1_07_top_level_long_task_snapshot_and_strict_quiesce_proof(self) -> None:
        """P1-07 回归：识别顶层 `control_active`/`activities`（与 `runtime_snapshot` 实际结构一致），且未确认静止时绝不静默放行后台激活。"""
        self.assertFalse(orchestrator_has_long_tasks({'control_active': 0, 'activities': [], 'environments': []}))
        self.assertTrue(orchestrator_has_long_tasks({'control_active': 1, 'activities': [], 'environments': []}))
        self.assertTrue(orchestrator_has_long_tasks({'control_active': 0, 'activities': ['job:cli:abc'], 'environments': []}))
        # 仅含短周期后台巡检（background:*）与远端转发流（job:node-stream:*）时允许蓝绿切流；
        # 未知漏报活动、写管理请求、NodeJobThread 后台作业、定时批任务与真实长任务均严格拦截。
        self.assertFalse(orchestrator_has_long_tasks({
            'control_active': 1,
            'activities': ['job:node-stream:c491a4ba', 'background:QuotaGuard.tick'],
            'environments': [],
        }))
        self.assertFalse(orchestrator_has_long_tasks({
            'control_active': 2,
            'activities': ['background:QuotaGuard.tick', 'background:OAuthRefreshScheduler._tick'],
            'environments': [],
        }))
        self.assertTrue(orchestrator_has_long_tasks({
            'control_active': 2,
            'activities': ['background:QuotaGuard.tick'],
            'environments': [],
        }))
        for blocking_activity in (
            'http:management',
            'job:node-background',
            'scheduler:_execute',
            'job:cluster-node-install:4',
        ):
            self.assertTrue(
                orchestrator_has_long_tasks({
                    'control_active': 1,
                    'activities': [blocking_activity],
                    'environments': [],
                }),
                f'{blocking_activity} 必须阻塞蓝绿切流',
            )
        self.assertTrue(orchestrator_has_long_tasks({
            'control_active': 1,
            'activities': ['job:cluster-node-install:4', 'continuation', 'background:QuotaGuard.tick'],
            'environments': [],
        }))

        class _BusyBlueBackend:
            def slot_controls(self, slot, require_both=False):
                return {'orchestrator': {'Id': 'orch-blue', 'State': {'Running': True}}}

            def slot_request(self, slot, role, path, body=None, timeout=2.0):
                return {'ready': True, 'stage': 'active', 'control_active': 2, 'draining': True}

        with self.assertRaisesRegex(RuntimeError, '尚未确认静止'):
            wait_source_orchestrator_quiesced(_BusyBlueBackend(), 'blue', timeout=0.25, poll_interval=0.05)

        class _NodeFetchBlueBackend:
            def slot_controls(self, slot, require_both=False):
                return {'orchestrator': {'Id': 'orch-blue', 'State': {'Running': True}}}

            def slot_request(self, slot, role, path, body=None, timeout=2.0):
                # P1-02：node_image_fetch 期间 control_active 临时归零，但 activities 仍留有真实节点安装活动。
                return {
                    'ready': True, 'stage': 'active', 'control_active': 0, 'draining': True,
                    'activities': ['job:cluster-node-install:4', 'continuation'],
                }

        with self.assertRaisesRegex(RuntimeError, 'job:cluster-node-install:4'):
            wait_source_orchestrator_quiesced(_NodeFetchBlueBackend(), 'blue', timeout=0.25, poll_interval=0.05)

        class _NodeStreamOnlyBlueBackend:
            def slot_controls(self, slot, require_both=False):
                return {'orchestrator': {'Id': 'orch-blue', 'State': {'Running': True}}}

            def slot_request(self, slot, role, path, body=None, timeout=2.0):
                return {
                    'ready': True, 'stage': 'active', 'control_active': 0, 'draining': True,
                    'activities': ['job:node-stream:c491a4ba'],
                }

        wait_source_orchestrator_quiesced(_NodeStreamOnlyBlueBackend(), 'blue', timeout=0.25, poll_interval=0.05)

    def test_p1_01_adopt_bluegreen_and_topology_aware_offline_startup(self) -> None:
        """P1-01 回归：`adopt_bluegreen` 完成首次单槽到 `ingress + blue` 接管，且已接管部署走离线切换/恢复时不启动冲突的旧 `gateway`。"""
        base = upgrade_tests.UpdaterUpgradeTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        policy_v2 = {**base.policy, 'schema_version': 2}
        atomic_json(base.root / 'policy.json', policy_v2)
        calls: list[tuple] = []

        class _AdoptBackend:
            fail_wait = False
            created_ingress = False

            def __init__(self, policy):
                self.policy = policy
                self.gate = Path(policy['state_root']) / 'gate'

            def active_slot(self):
                return None

            def ingress_container(self, *, include_stopped: bool = False):
                if include_stopped and self.created_ingress:
                    return {'Id': 'created-ingress', 'State': {'Running': False, 'Status': 'created'}}
                return None

            def controls(self, require_both=False):
                return {
                    'gateway': {'Id': 'legacy-gw', 'Config': {'Labels': {'vibebench.role': 'gateway'}}},
                    'orchestrator': {'Id': 'legacy-orch', 'Config': {'Labels': {'vibebench.role': 'orchestrator'}}},
                }

            def verify_images(self, selection):
                return {'control': {'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}}

            def _stop_controls(self):
                # 必须先停旧单槽再落盘 ingress-upstream.json，否则 HostDeployment.controls() 会按蓝绿路由漏停旧单槽。
                if read_ingress_upstream(self.gate) is not None:
                    raise AssertionError('停止旧单槽前绝不能先写入 ingress-upstream.json')
                calls.append(('stop_legacy',))

            def _compose(self, *args):
                calls.append(('compose', args))
                if 'ingress' in args:
                    self.created_ingress = True

            def wait_standby_ready(self, slot, deadline):
                calls.append(('wait_ready', slot))
                if self.fail_wait:
                    raise TimeoutError('合成首次接管启动超时')

            def ingress_request(self, path, body=None, timeout=10.0):
                calls.append(('ingress', path, body))
                return {'active_upstream': 'http://gateway-blue:5674'}

            def slot_controls(self, slot, require_both=True):
                return {'gateway': {'Id': 'gw-blue'}, 'orchestrator': {'Id': 'orch-blue'}}

            def refresh_account_firewall(self, containers):
                calls.append(('firewall', sorted(c['Id'] for c in containers)))

            def destroy_slot(self, slot, *, graceful_seconds=5):
                calls.append(('destroy_slot', slot))

            def remove_containers(self, ids):
                calls.append(('remove_containers', sorted(ids)))
                if 'created-ingress' in ids:
                    self.created_ingress = False

            def start_containers(self, ids):
                calls.append(('start_containers', sorted(ids)))

        preview = adopt_bluegreen(base.root / 'policy.json', apply=False, backend_type=_AdoptBackend)
        self.assertEqual(preview['status'], 'adopt-planned')
        self.assertEqual(calls, [])

        # 失败回滚路径：移除半拉起蓝槽与 Created 态 ingress、删去新路由并重新拉起原单槽控制容器。
        _AdoptBackend.fail_wait = True
        with self.assertRaises(TimeoutError):
            adopt_bluegreen(base.root / 'policy.json', apply=True, backend_type=_AdoptBackend)
        self.assertIsNone(read_ingress_upstream(base.root / 'gate'))
        self.assertIn(('destroy_slot', 'blue'), calls)
        self.assertIn(('remove_containers', ['created-ingress']), calls)
        self.assertIn(('start_containers', ['legacy-gw', 'legacy-orch']), calls)
        calls.clear()
        _AdoptBackend.fail_wait = False

        # 成功接管路径：验收通过后精确清理已停机的旧单槽容器。
        adopted = adopt_bluegreen(base.root / 'policy.json', apply=True, backend_type=_AdoptBackend)
        self.assertEqual(adopted['status'], 'adopted')
        self.assertEqual(read_ingress_upstream(base.root / 'gate')['active_slot'], 'blue')
        self.assertIn(('compose', ('--profile', 'bluegreen', 'up', '-d', '--no-deps', 'ingress', 'gateway-blue', 'orchestrator-blue')), calls)
        self.assertIn(('firewall', ['gw-blue', 'orch-blue']), calls)
        self.assertIn(('remove_containers', ['legacy-gw', 'legacy-orch']), calls)

        # 验证已接管部署的 HostDeployment._start_controls_for_topology() 绝不拉起冲突的旧 gateway。
        host = HostDeployment(policy_v2)
        compose_invocations: list[tuple] = []
        with patch.object(host, 'active_slot', return_value='green'), \
             patch.object(host, '_compose', side_effect=lambda *a: compose_invocations.append(a)):
            host._start_controls_for_topology()
        self.assertEqual(
            compose_invocations,
            [('--profile', 'bluegreen', 'up', '-d', '--no-deps', 'ingress', 'gateway-green', 'orchestrator-green')],
        )

    def test_pre_commit_orch_quiesce_delayed_clear_timeout_and_node_fetch(self) -> None:
        """P1-01/P1-02 回归：在途后台巡检延迟归零顺利无感切流；超期或预热期进入 node_image_fetch 均在提交前干净回退，绝不落入 reconcile。"""
        # 场景 1：QuotaGuard.tick 在切前静止等待内延迟收口 → 切流成功，且在 /_ingress/hold 前已静止，后台激活严格在静止后执行。
        base, engine, stub = self._new_updater_base(
            local_account_id=0,
            blue_orch_ready_sequence=[
                {'ready': True, 'stage': 'active', 'control_active': 1, 'draining': True,
                 'activities': ['background:QuotaGuard.tick']},
                {'ready': True, 'stage': 'active', 'control_active': 1, 'draining': True,
                 'activities': ['background:QuotaGuard.tick', 'job:node-stream:aa11']},
                {'ready': True, 'stage': 'active', 'control_active': 0, 'draining': True,
                 'activities': ['job:node-stream:aa11']},
            ],
        )
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'succeeded')
        self.assertGreaterEqual(stub.blue_orch_ready_calls, 3)
        hold_idx = stub.events.index(('ingress_request', '/_ingress/hold', {'hold_timeout_ms': 5000}))
        pre_drain_idx = stub.events.index(
            ('slot_request', 'blue', 'orchestrator', '/internal/slot-drain',
             {'drain_hold_ms': system_updater_mod.BLUE_ORCH_QUIESCE_HOLD_MS, 'persistent': False})
        )
        bg_idx = stub.events.index(('slot_request', 'green', 'orchestrator', '/internal/standby/activate-background', {}))
        self.assertLess(pre_drain_idx, hold_idx, '原编排预排空必须在 /_ingress/hold 之前完成，不拖慢入口流量')
        self.assertLess(hold_idx, bg_idx)
        if engine.blue_drain_worker:
            engine.blue_drain_worker.join(5)

        # 场景 2：QuotaGuard.tick 超过切前静止窗口（例如远端 20s SSH 超时）→ 在不可逆提交与 hold 之前干净回退，不落 reconcile。
        base2, engine2, stub2 = self._new_updater_base(
            local_account_id=0,
            blue_orch_ready_sequence=[
                {'ready': True, 'stage': 'active', 'control_active': 1, 'draining': True,
                 'activities': ['background:QuotaGuard.tick']},
            ],
        )
        with patch.object(system_updater_mod, 'BLUE_ORCH_QUIESCE_TIMEOUT_SECONDS', 0.25):
            submitted2 = engine2.submit('install', base2.request())
            result2 = self._wait_terminal(engine2, submitted2['operation_id'])
        self.assertEqual(result2['phase'], 'failed')
        self.assertFalse(stub2.env_committed)
        self.assertFalse(any(e[0] == 'ingress_request' and e[1] == '/_ingress/hold' for e in stub2.events))
        self.assertIn(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}), stub2.events)
        self.assertIn(('destroy_slot', 'green', 5), stub2.events)
        self.assertEqual(stub2.firewall_updates[-1], ['gw-blue', 'orch-blue'])

        # 场景 3：预热期间新进节点安装进入 node_image_fetch（control_active=0 但 activities 含 job:cluster-node-install:4）→ 切前拦截回退。
        base3, engine3, stub3 = self._new_updater_base(
            local_account_id=0,
            blue_orch_ready_sequence=[
                {'ready': True, 'stage': 'active', 'control_active': 0, 'draining': True,
                 'activities': ['job:cluster-node-install:4', 'continuation']},
            ],
        )
        with patch.object(system_updater_mod, 'BLUE_ORCH_QUIESCE_TIMEOUT_SECONDS', 0.25):
            submitted3 = engine3.submit('install', base3.request())
            result3 = self._wait_terminal(engine3, submitted3['operation_id'])
        self.assertEqual(result3['phase'], 'failed')
        self.assertFalse(stub3.env_committed)
        self.assertIn('job:cluster-node-install:4', result3.get('error') or '')
        self.assertIn(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}), stub3.events)

    def test_p1_04_partial_slot_drain_failure_resumes_gateway_before_abort_hold(self) -> None:
        """P1-04 回归：暂存窗内网关排空成功但编排排空失败时，必须先恢复蓝组网关接单再解除入口暂存，杜绝 503 窗口。"""
        base, engine, stub = self._new_updater_base(local_account_id=0, fail_at='orch_slot_drain_in_hold')
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'failed')
        self.assertFalse(stub.env_committed)
        gw_resume_idx = stub.events.index(('slot_request', 'blue', 'gateway', '/admin/runtime/system-update/slot-resume', {}))
        orch_resume_idx = stub.events.index(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}))
        abort_hold_idx = stub.events.index(('ingress_request', '/_ingress/abort-hold', {}))
        self.assertLess(gw_resume_idx, abort_hold_idx, '必须先恢复蓝组网关接单再 abort-hold，避免暂存请求打到排空态网关返回 503')
        self.assertLess(orch_resume_idx, abort_hold_idx)

    def test_p1_03_block_consecutive_install_during_drain_and_guard_slot_ownership(self) -> None:
        """P1-03 回归：旧槽排空期间拒绝连续安装复用旧槽，且排空退场销毁前复核槽位归属绝不误毁已重新启用的槽位。"""
        base, engine, stub = self._new_updater_base(blue_active_accounts=[27], local_account_id=0)
        submitted = engine.submit('install', base.request())
        result = self._wait_terminal(engine, submitted['operation_id'])
        if engine.worker:
            engine.worker.join(5)
        self.assertEqual(result['phase'], 'succeeded')
        self.assertIsNotNone(engine.blue_drain_worker)
        self.assertTrue(engine.blue_drain_worker.is_alive())

        # 旧槽仍在排空时再次提交安装必须被拒绝，防止覆盖正在排空的蓝槽或被旧排空线程误毁。
        second_req = {**base.request(), 'operation_id': str(uuid.uuid4()), 'expected_revision': engine.state['revision']}
        with self.assertRaisesRegex(UpdateConflict, '仍在排空退场'):
            engine.submit('install', second_req)

        # 释放原连接并等排空线程自然收口后，核验 drain_retired_slot 的归属守卫：若槽位已被重新激活为 active，绝不调用 destroy_slot。
        stub.blue_released.set()
        engine.blue_drain_worker.join(5)
        stub.events.clear()
        write_ingress_upstream(
            stub.gate,
            active_slot='blue',
            draining_slot='green',
            draining_gateway_url='http://10.88.1.2:5674',
            activation_epoch=3,
        )
        outcome = drain_retired_slot(stub, 'blue', 'green', grace_seconds=0.2, poll_interval=0.05)
        self.assertFalse(outcome['retired'])
        self.assertEqual(outcome['reason'], 'ownership_changed')
        self.assertFalse(any(e[0] == 'destroy_slot' and e[1] == 'blue' for e in stub.events))

    def test_p1_05_can_bluegreen_cutover_retries_transient_env_lock_contention(self) -> None:
        """P1-05 回归：更新页只读轮询引发的瞬时环境锁竞争经有界短重读后正常通过蓝绿预检，持续阻断或真实长任务继续拦截。"""
        transient = {
            'control_active': 0,
            'activities': [],
            'environments': [{'environment_id': 'e1', 'blockers': [TRANSIENT_ENV_LOCK_BLOCKER]}],
        }
        mixed_long_task = {
            'control_active': 1,
            'activities': ['job:cluster-node-install:4'],
            'environments': [{'environment_id': 'e1', 'blockers': [TRANSIENT_ENV_LOCK_BLOCKER]}],
        }
        other_blocker = {
            'control_active': 0,
            'activities': [],
            'environments': [{'environment_id': 'e1', 'blockers': ['账号角色或镜像归属待核对']}],
        }
        self.assertTrue(has_only_transient_env_lock_blockers(transient))
        self.assertFalse(has_only_transient_env_lock_blockers(mixed_long_task))
        self.assertFalse(has_only_transient_env_lock_blockers(other_blocker))

        base = updater_tests.SystemUpdaterTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        host = HostDeployment(base.policy)
        op = {
            'action': 'install',
            'rolling_accounts': True,
            'original': {'selection': {'control': {'reference': 'img-old'}}, 'release': {'schema_version': 2, 'data_compatibility': {'bench': {'contract': 'a' * 64, 'rollback_compatible': ['a' * 64]}, 'gateway': {'contract': 'b' * 64, 'rollback_compatible': ['b' * 64]}}}},
        }
        sel = {
            'selection': {'control': {'reference': 'img-new'}},
            'release': {'schema_version': 2, 'data_compatibility': {'bench': {'contract': 'a' * 64, 'rollback_compatible': ['a' * 64]}, 'gateway': {'contract': 'b' * 64, 'rollback_compatible': ['b' * 64]}}},
        }
        snapshots = iter([
            transient,
            {'control_active': 1, 'activities': ['background:QuotaGuard.tick'], 'environments': [{'environment_id': 'e1', 'blockers': []}]},
        ])
        with patch.object(host, 'active_slot', return_value='blue'), \
             patch.object(host, 'verify_images', return_value={'control': {'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}}), \
             patch.object(host, '_image_inspect', return_value={'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}), \
             patch('system_update_host.inspect_bluegreen_migrations', return_value={'mode': 'zero', 'reason': '零迁移', 'pending': {'bench': [], 'gateway': []}}), \
             patch.object(host, 'ingress_container', return_value={'Id': 'ing-1'}), \
             patch.object(host, 'ingress_request', return_value={'active_upstream': 'http://gateway-blue:5674'}), \
             patch.object(host, '_runtime_snapshot', side_effect=lambda **kwargs: next(snapshots)), \
             patch('system_update_host.time.sleep', return_value=None):
            verdict = host.can_bluegreen_cutover(op, sel, None)
        self.assertEqual(verdict['decision'], 'bluegreen')
        self.assertEqual(verdict['source_slot'], 'blue')
        self.assertEqual(verdict['migration_mode'], 'zero')

        # 存在未清理的 draining_slot 时，can_bluegreen_cutover 必须返回 abort（保持原槽在线，绝不静默降级离线）。
        write_ingress_upstream(host.gate, active_slot='blue', draining_slot='green', draining_gateway_url='http://10.88.1.2:5674', activation_epoch=2)
        with patch.object(host, 'active_slot', return_value='blue'), \
             patch.object(host, 'verify_images', return_value={'control': {'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}}), \
             patch.object(host, '_image_inspect', return_value={'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}), \
             patch('system_update_host.inspect_bluegreen_migrations', return_value={'mode': 'zero', 'reason': '零迁移', 'pending': {'bench': [], 'gateway': []}}), \
             patch.object(host, 'ingress_container', return_value={'Id': 'ing-1'}):
            verdict2 = host.can_bluegreen_cutover(op, sel, None)
        self.assertEqual(verdict2['decision'], 'abort')
        self.assertEqual(verdict2['source_slot'], 'blue')

        # P1-07：capture(control_only=True) 首次撞锁（含并发 agy-environment-preparation）时同样执行有界重读，
        # 确保写入 operation['before'] 的环境角色完整；若 before 仍留有阻断项，can_bluegreen_cutover 必须 abort 保持在线。
        complete_env = {
            'environment_id': 'e1', 'generation': 1, 'state': 'ready', 'name': 'acct-1',
            'account_id': 1, 'gateway_account_id': 27,
            'roles': {'sender': {'id': 's1', 'image_id': 'img-acct', 'state': 'running'}},
            'origin': {'release': 'ci-123-1'},
            'blockers': [],
        }
        capture_snapshots = iter([
            {'phase': 'idle', 'control_active': 1, 'activities': ['agy-environment-preparation'],
             'environments': [{'environment_id': 'e1', 'roles': {}, 'origin': None, 'blockers': [TRANSIENT_ENV_LOCK_BLOCKER]}]},
            {'phase': 'idle', 'control_active': 0, 'activities': [], 'environments': [complete_env]},
        ])
        host.env.parent.mkdir(parents=True, exist_ok=True)
        atomic_text(host.env, 'V3_RELEASE=ci-123-1\n')
        current_sel = {
            'selection': {'control': {'reference': 'img-old', 'config_digest': 'sha256:' + 'a' * 64, 'release': 'ci-123-1'}},
        }
        with patch.object(host, 'values', return_value={}), \
             patch.object(host, 'verify_images', return_value={'control': {'Id': 'sha256:' + 'a' * 64}}), \
             patch.object(host, 'controls', return_value={
                 'gateway': {'Id': 'gw-1', 'Image': 'sha256:' + 'a' * 64, 'NetworkSettings': {'Networks': {}}},
                 'orchestrator': {'Id': 'orch-1', 'Image': 'sha256:' + 'a' * 64, 'NetworkSettings': {'Networks': {}}},
             }), \
             patch('system_update_host._container_image_matches', return_value=True), \
             patch.object(host, 'metadata', return_value={}), \
             patch.object(host, '_runtime_snapshot', side_effect=lambda *a, **kw: next(capture_snapshots)), \
             patch('system_update_host.time.sleep', return_value=None):
            captured = host.capture(current_sel, central_only=True, control_only=True)
        self.assertEqual(captured['environments'], [complete_env])

        # 若 before 仍保留缺项阻断，即便后续预检快照正常，can_bluegreen_cutover 必须返回 abort（不降级离线）。
        write_ingress_upstream(host.gate, active_slot='blue', draining_slot=None, draining_gateway_url=None, activation_epoch=2)
        op_incomplete_before = {**op, 'before': {'environments': [{'environment_id': 'e1', 'blockers': [TRANSIENT_ENV_LOCK_BLOCKER]}]}}
        with patch.object(host, 'active_slot', return_value='blue'), \
             patch.object(host, 'verify_images', return_value={'control': {'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}}), \
             patch.object(host, '_image_inspect', return_value={'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}), \
             patch('system_update_host.inspect_bluegreen_migrations', return_value={'mode': 'zero', 'reason': '零迁移', 'pending': {'bench': [], 'gateway': []}}), \
             patch.object(host, 'ingress_container', return_value={'Id': 'ing-1'}), \
             patch.object(host, 'ingress_request', return_value={'active_upstream': 'http://gateway-blue:5674'}), \
             patch.object(host, '_runtime_snapshot', return_value={'control_active': 0, 'activities': [], 'environments': [complete_env]}):
            verdict3 = host.can_bluegreen_cutover(op_incomplete_before, sel, None)
        self.assertEqual(verdict3['decision'], 'abort')
        self.assertEqual(verdict3['source_slot'], 'blue')

    def test_p1_06_drain_survives_transient_docker_error_and_auto_revives_dead_worker(self) -> None:
        """P1-06 回归：排空期间遇到一次性 Docker 查询异常不断链；排空线程意外退出后下次提交自动补启排空收口，避免永久 409。"""
        base, engine, stub = self._new_updater_base(local_account_id=0)
        write_ingress_upstream(
            stub.gate,
            active_slot='green',
            draining_slot='blue',
            draining_gateway_url='http://10.88.0.2:5674',
            activation_epoch=2,
        )
        # 1. drain_retired_slot 首次调用 slot_controls 抛临时 Docker 异常，第二次恢复后正常优雅退场并清理 draining_slot。
        orig_slot_controls = stub.slot_controls
        calls = {'n': 0}

        def flaky_slot_controls(slot=None, *, require_both=True):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('docker inspect 临时超时')
            return orig_slot_controls(slot, require_both=require_both)

        with patch.object(stub, 'slot_controls', side_effect=flaky_slot_controls):
            outcome = drain_retired_slot(stub, 'blue', 'green', grace_seconds=1.0, poll_interval=0.05)
        self.assertTrue(outcome['retired'])
        self.assertTrue(outcome['drained_cleanly'])
        self.assertIsNone(read_ingress_upstream(stub.gate)['draining_slot'])

        # 2. 模拟排空线程已死但 gate 仍持久化 draining_slot='blue'：submit 拒绝本次安装的同时自动补启后台排空，收口后下次安装可正常受理。
        write_ingress_upstream(
            stub.gate,
            active_slot='green',
            draining_slot='blue',
            draining_gateway_url='http://10.88.0.2:5674',
            activation_epoch=2,
        )
        self.assertIsNone(engine.blue_drain_worker)
        with self.assertRaisesRegex(UpdateConflict, '仍在排空退场'):
            engine.submit('install', base.request())
        self.assertIsNotNone(engine.blue_drain_worker, '必须自动补启后台排空线程而非永久 409 卡死')
        engine.blue_drain_worker.join(5)
        self.assertIsNone(read_ingress_upstream(stub.gate)['draining_slot'])
        # 旧槽已自动退场收口，重新提交安装即可正常执行并成功。
        req2 = {**base.request(), 'operation_id': str(uuid.uuid4()), 'expected_revision': engine.state['revision']}
        submitted = engine.submit('install', req2)
        result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'succeeded')
        if engine.blue_drain_worker:
            engine.blue_drain_worker.join(5)

    def test_p1_01_hold_pre_commit_budget_exceeded_aborts_before_commit(self) -> None:
        """P1-01 回归：切前验收超过原编排静止租期预算或 hold 内耗时超过短租期安全预算时，均在不可逆提交点前安全回退。"""
        # 1. 目标槽验收（在 hold 之外）耗时超过原编排静止租期预算 → 零入口暂存、零网关排空直接回退。
        base, engine, stub = self._new_updater_base(local_account_id=0)
        orig_verify = stub.verify_slot_health

        def slow_verify(slot, operation, selected, plan=None):
            time.sleep(0.25)
            return orig_verify(slot, operation, selected, plan)

        with patch.object(stub, 'verify_slot_health', side_effect=slow_verify), \
             patch.object(system_updater_mod, 'BLUE_ORCH_PRE_HOLD_VERIFY_BUDGET_SECONDS', 0.12):
            submitted = engine.submit('install', base.request())
            result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'failed')
        self.assertFalse(stub.env_committed)
        self.assertIn('静止租期安全预算', result.get('error') or '')
        self.assertFalse(any(e[0] == 'ingress_request' and e[1] == '/_ingress/hold' for e in stub.events))
        self.assertIn(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}), stub.events)
        self.assertIn(('destroy_slot', 'green', 5), stub.events)

        # 2. hold 窗内短租期耗时超限 + P1-08：若切前 update_tui_kernel('apply') 成功但进入 _retention_change() 锁时
        # 因取锁抖动跨过短租期安全预算，锁内复核必须拦截提交，先恢复蓝组再 abort-hold 并调用 update_tui_kernel('restore')。
        base2, engine2, stub2 = self._new_updater_base(local_account_id=0)
        kernel_plan = {'image': 'img-acct-new', 'request': {'operation_id': 'op-k1', 'target_image': 'img-acct-new'}}
        kernel_actions: list[str] = []

        def fake_update_kernel(plan, action):
            kernel_actions.append(action)
            return {'selection': {'action': action}}

        orig_retention = engine2._retention_change

        def delayed_commit_retention():
            # 模拟进入不可逆提交点取 _retention_change() 锁时的磁盘/跨进程锁竞争耗时。
            if 'apply' in kernel_actions and 'restore' not in kernel_actions:
                time.sleep(0.2)
            return orig_retention()

        with patch.object(stub2, 'plan_tui_kernel', return_value=dict(kernel_plan), create=True), \
             patch.object(stub2, 'tui_kernel_rollout_blockers', return_value=[], create=True), \
             patch.object(stub2, 'update_tui_kernel', side_effect=fake_update_kernel, create=True), \
             patch.object(engine2, '_retention_change', side_effect=delayed_commit_retention), \
             patch.object(system_updater_mod, 'BLUE_CUTOVER_PRE_COMMIT_BUDGET_SECONDS', 0.12):
            submitted2 = engine2.submit('install', base2.request())
            result2 = self._wait_terminal(engine2, submitted2['operation_id'])
        self.assertEqual(result2['phase'], 'failed')
        self.assertFalse(stub2.env_committed)
        self.assertIn('短租期安全预算', result2.get('error') or '')
        gw_resume_idx = stub2.events.index(('slot_request', 'blue', 'gateway', '/admin/runtime/system-update/slot-resume', {}))
        orch_resume_idx = stub2.events.index(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}))
        abort_hold_idx = stub2.events.index(('ingress_request', '/_ingress/abort-hold', {}))
        self.assertLess(gw_resume_idx, abort_hold_idx)
        self.assertLess(orch_resume_idx, abort_hold_idx)
        self.assertIn(('destroy_slot', 'green', 5), stub2.events)
        self.assertEqual(kernel_actions, ['stage', 'apply', 'restore'])
        self.assertNotIn('applied', result2.get('tui_kernel') or {})

    def test_compose_updates_isolates_bluegreen_cluster_transport_dirs(self) -> None:
        """回归：`compose-updates.yml` 必须为蓝绿编排槽显式配置互异且非 `/data` 共享卷的短 `V3_CLUSTER_TRANSPORT_DIR`。"""
        raw = source_path(REPO, 'deploy/v3/compose-updates.yml').read_text()
        service_dirs: dict[str, str] = {}
        current_service: str | None = None
        for line in raw.splitlines():
            if line.startswith('  ') and not line.startswith('    ') and line.rstrip().endswith(':'):
                current_service = line.strip().rstrip(':')
            elif current_service in ('orchestrator-blue', 'orchestrator-green') and 'V3_CLUSTER_TRANSPORT_DIR:' in line:
                service_dirs[current_service] = line.split('V3_CLUSTER_TRANSPORT_DIR:', 1)[1].strip()
        self.assertEqual(set(service_dirs), {'orchestrator-blue', 'orchestrator-green'})
        blue_dir = service_dirs['orchestrator-blue']
        green_dir = service_dirs['orchestrator-green']
        self.assertNotEqual(blue_dir, green_dir)
        for slot_dir in (blue_dir, green_dir):
            self.assertFalse(slot_dir.startswith('/data'), f'蓝绿隧道目录不得落在共享 /data 卷：{slot_dir}')
            sample_sock = Path(slot_dir) / ('5' * 32) / 'c491a4ba-27a1-4990-b910-21804535b3e2.sock'
            self.assertLessEqual(len(os.fsencode(sample_sock)), 100)

    def test_transient_auto_activities_pass_and_bluegreen_runtime_blockers_abort_without_offline(self) -> None:
        """回归：5 类自动短周期活动放行蓝绿；真实长任务/探针异常/未知决策在蓝绿部署严格 abort 保持在线，绝不静默降级停服。"""
        for act in (
            'background:QuotaGuard.tick',
            'agy-environment-preparation',
            'agy-auth:cleanup',
            'cluster-node-image-cleanup',
            'account-work-recovery',
        ):
            snap = {'control_active': 1, 'activities': [act], 'environments': []}
            self.assertFalse(orchestrator_has_long_tasks(snap), f'自动短周期活动 {act} 不得误阻断蓝绿')
            self.assertEqual(describe_orchestrator_blockers(snap), [])

        # 与瞬时环境锁同时出现时，has_only_transient_env_lock_blockers 必须为 True 以触发 capture() 重读。
        mixed_auto_lock = {
            'control_active': 2,
            'activities': ['agy-environment-preparation', 'agy-auth:cleanup'],
            'environments': [{'environment_id': 'e1', 'blockers': [TRANSIENT_ENV_LOCK_BLOCKER]}],
        }
        self.assertTrue(has_only_transient_env_lock_blockers(mixed_auto_lock))

        # 真实长任务、写管理请求与定时批任务继续严格拦截并输出具体活动名。
        for blocking in ('job:node-migration:op1', 'scheduler:_execute', 'http:management', 'job:node-background'):
            snap = {'control_active': 1, 'activities': [blocking], 'environments': []}
            self.assertTrue(orchestrator_has_long_tasks(snap), f'{blocking} 必须严格拦截')
            self.assertTrue(any(blocking in item for item in describe_orchestrator_blockers(snap)))

        # HostDeployment.can_bluegreen_cutover 遇到真实长任务或探针异常必须返回 abort（不返回 offline）。
        base = updater_tests.SystemUpdaterTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        host = HostDeployment(base.policy)
        op = {'action': 'install', 'rolling_accounts': True, 'original': {'selection': {'control': {'reference': 'img-old'}}}}
        sel = {'selection': {'control': {'reference': 'img-new'}}}
        with patch.object(host, 'active_slot', return_value='green'), \
             patch.object(host, 'verify_images', return_value={'control': {'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}}), \
             patch.object(host, '_image_inspect', return_value={'Config': {'Labels': {'vibebench.control-bluegreen': '1'}}}), \
             patch('system_update_host.inspect_bluegreen_migrations', return_value={'mode': 'zero', 'reason': '零迁移', 'pending': {'bench': [], 'gateway': []}}), \
             patch.object(host, 'ingress_container', return_value={'Id': 'ing-1'}), \
             patch.object(host, 'ingress_request', side_effect=TimeoutError('ingress timeout')):
            probe_verdict = host.can_bluegreen_cutover(op, sel, None)
        self.assertEqual(probe_verdict['decision'], 'abort')
        self.assertIn('TimeoutError', probe_verdict['reason'])

        # SystemUpdater._try_execute_bluegreen 收到 abort 或非法决策时绝不调用离线 block()/cancel_inference()。
        for bad_verdict in (
            {'decision': 'abort', 'source_slot': 'blue', 'reason': '活跃长任务(job:node-migration:1)'},
            {'decision': 'unknown_mode'},
            (False, None),
        ):
            base_u, engine_u, stub_u = self._new_updater_base(local_account_id=0)
            stub_u.cutover_verdict = bad_verdict
            with patch.object(stub_u, 'block', wraps=stub_u.block) as spy_block, \
                 patch.object(stub_u, 'cancel_inference', wraps=stub_u.cancel_inference) as spy_cancel:
                submitted = engine_u.submit('install', base_u.request())
                result = self._wait_terminal(engine_u, submitted['operation_id'])
            self.assertEqual(result['phase'], 'failed')
            self.assertEqual(spy_block.call_count, 0, 'abort/非法决策绝不可静默退回离线停服')
            self.assertEqual(spy_cancel.call_count, 0, 'abort/非法决策绝不可调用 cancel_inference 砍流')

    def test_step25_quiesce_refreshes_environments_before_stage_local_rollout(self) -> None:
        """P1-03 回归：Step 2.5 编排静止后刷新本机环境快照，确保切前自动活动将账号由 stopped 唤醒为 running 后滚动不漏登。"""
        base, engine, stub = self._new_updater_base(local_account_id=0)
        initial_env = {
            'environment_id': 'e' * 32, 'name': 'acct-9', 'state': 'stopped', 'generation': 1,
            'account_id': 9, 'gateway_account_id': 90, 'roles': {}, 'origin': None, 'blockers': [],
        }
        woken_env = {
            'environment_id': 'e' * 32, 'name': 'acct-9', 'state': 'ready', 'generation': 2,
            'account_id': 9, 'gateway_account_id': 90,
            'roles': {'cli': {'id': 'c1', 'image_id': 'img', 'state': 'running'}},
            'origin': {'release': 'ci-123-1'}, 'blockers': [],
        }
        observed_at_stage: list = []

        def fake_capture(*args, **kwargs):
            return {
                'controls': {},
                'environments': [dict(initial_env)],
                'metadata': {'identity_sha256': 'keep-original'},
                'env_sha256': 'a' * 64,
            }

        def fake_stage(operation, selected, *, rebuilt=None):
            observed_at_stage.append((
                list(operation['before']['environments']),
                dict(operation['before']['metadata']),
            ))
            return {}

        with patch.object(stub, 'capture', side_effect=fake_capture), \
             patch.object(stub, 'refresh_bluegreen_environments', return_value=[dict(woken_env)], create=True), \
             patch.object(stub, 'stage_local_rollout', side_effect=fake_stage):
            submitted = engine.submit('install', base.request())
            result = self._wait_terminal(engine, submitted['operation_id'])
        self.assertEqual(result['phase'], 'succeeded')
        if engine.blue_drain_worker:
            engine.blue_drain_worker.join(5)
        self.assertEqual(len(observed_at_stage), 1)
        staged_envs, staged_meta = observed_at_stage[0]
        self.assertEqual(staged_envs[0]['state'], 'ready')
        self.assertEqual(staged_envs[0]['generation'], 2)
        self.assertEqual(staged_meta['identity_sha256'], 'keep-original')

    def test_online_ddl_static_contract_additive_check_dryrun_fallback_and_retry(self) -> None:
        """P1-01/P1-02/P1-05 回归：覆盖静态合同判定、只增结构快照、副本预演成功/重型/非只增降级、空间不足 abort 及重试识别 zero。"""
        step1_b = {'id': 'bench.baseline.1', 'version': 1, 'predecessor': 0, 'checksum': '1' * 64, 'engine': 'sqlite', 'kind': 'schema', 'rollback_mode': 'compatible'}
        step2_b = {'id': 'bench.new-col.2', 'version': 2, 'predecessor': 1, 'checksum': '2' * 64, 'engine': 'sqlite', 'kind': 'schema', 'rollback_mode': 'compatible'}
        step1_g = {'id': 'gateway.baseline.1', 'version': 1, 'predecessor': 0, 'checksum': '3' * 64, 'engine': 'sqlite', 'kind': 'schema', 'rollback_mode': 'compatible'}
        step2_g_data = {'id': 'gateway.backfill.2', 'version': 2, 'predecessor': 1, 'checksum': '4' * 64, 'engine': 'sqlite', 'kind': 'data', 'rollback_mode': 'compatible'}
        orig_compat = {'bench': {'contract': 'a' * 64, 'rollback_compatible': ['a' * 64]}, 'gateway': {'contract': 'c' * 64, 'rollback_compatible': ['c' * 64]}}
        new_compat = {'bench': {'contract': 'b' * 64, 'rollback_compatible': ['a' * 64, 'b' * 64]}, 'gateway': {'contract': 'c' * 64, 'rollback_compatible': ['c' * 64]}}
        op_meta = {'action': 'install', 'original': {'release': {'schema_version': 2, 'data_compatibility': orig_compat}}}
        sel_meta = {'release': {'schema_version': 2, 'data_compatibility': new_compat}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench_db = root / 'bench/db.sqlite'
            gw_db = root / 'gateway/gateway.sqlite'
            _init_migrated_sqlite(bench_db, [('bench.baseline.1', 1, '1' * 64)])
            _init_migrated_sqlite(gw_db, [('gateway.baseline.1', 1, '3' * 64)])
            with sqlite3.connect(bench_db) as c:
                c.execute('CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)')
                c.execute('CREATE INDEX idx_items_name ON items(name)')
                c.commit()
                c.execute('PRAGMA wal_checkpoint(TRUNCATE)')

            schema_plan = {'schema_version': 1, 'databases': {'bench': {'version': 2, 'contract': 'b' * 64, 'steps': [step1_b, step2_b]}, 'gateway': {'version': 1, 'contract': 'c' * 64, 'steps': [step1_g]}}}
            data_plan = {'schema_version': 1, 'databases': {'bench': {'version': 1, 'contract': 'a' * 64, 'steps': [step1_b]}, 'gateway': {'version': 2, 'contract': 'd' * 64, 'steps': [step1_g, step2_g_data]}}}

            # 1. 静态合同判定：缺 online-ddl 标签或 kind='data' 均转离线；轻量 schema + online-ddl=1 返回 online_candidate。
            self.assertFalse(supports_online_ddl_image({'vibebench.control-bluegreen': '1'}))
            self.assertTrue(supports_online_ddl_image({'vibebench.online-ddl': '1'}))
            self.assertEqual(inspect_bluegreen_migrations(root, op_meta, sel_meta, schema_plan, online_ddl_supported=False)['mode'], 'offline')
            cand = inspect_bluegreen_migrations(root, op_meta, sel_meta, schema_plan, online_ddl_supported=True)
            self.assertEqual(cand['mode'], 'online_candidate')
            self.assertEqual([s['id'] for s in cand['pending']['bench']], ['bench.new-col.2'])
            self.assertEqual(inspect_bluegreen_migrations(root, op_meta, sel_meta, data_plan, online_ddl_supported=True)['mode'], 'offline')

            # 2. 只增结构快照：允许加列/加表/加索引；删列、删表或改索引均检出违例。
            snap_before = read_sqlite_schema_snapshot(bench_db)
            add_copy = root / 'add.sqlite'
            add_copy.write_bytes(bench_db.read_bytes())
            with sqlite3.connect(add_copy) as c:
                c.execute('ALTER TABLE items ADD COLUMN note TEXT')
                c.execute('CREATE TABLE extra (id INTEGER PRIMARY KEY)')
                c.commit()
            self.assertIsNone(check_additive_schema_only(snap_before, read_sqlite_schema_snapshot(add_copy)))
            drop_copy = root / 'drop.sqlite'
            drop_copy.write_bytes(bench_db.read_bytes())
            with sqlite3.connect(drop_copy) as c:
                c.execute('DROP INDEX idx_items_name')
                c.commit()
            self.assertIsNotNone(check_additive_schema_only(snap_before, read_sqlite_schema_snapshot(drop_copy)))

            # 3. P1-02：在线 DDL 成功后即便 original 与 target 合同字符串不同，二次重试判定必须为 zero！
            with sqlite3.connect(bench_db) as c:
                c.execute("INSERT INTO system_schema_migrations VALUES('bench.new-col.2', 2, ?)", ('2' * 64,))
                c.commit()
            retry_check = inspect_bluegreen_migrations(root, op_meta, sel_meta, schema_plan, online_ddl_supported=True)
            self.assertEqual(retry_check['mode'], 'zero')

        # 4. P1-01 + 副本预演与真库在线执行 + 降级离线空间不足 abort（P1-05）。
        base = updater_tests.SystemUpdaterTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        host = HostDeployment(base.policy)
        op_id = str(uuid.uuid4())
        op_dir = host.root / 'operations' / op_id
        backup_dir = op_dir / 'online-backup'
        backup_dir.mkdir(parents=True, exist_ok=True)
        bench_live = host.data / 'bench/db.sqlite'
        gw_live = host.data / 'gateway/gateway.sqlite'
        _init_migrated_sqlite(bench_live, [('bench.baseline.1', 1, '1' * 64)])
        _init_migrated_sqlite(gw_live, [('gateway.baseline.1', 1, '3' * 64)])
        with sqlite3.connect(bench_live) as c:
            c.execute('CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)')
            c.commit()
            c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        (backup_dir / 'bench.sqlite').write_bytes(bench_live.read_bytes())
        (backup_dir / 'gateway.sqlite').write_bytes(gw_live.read_bytes())
        op_obj = {
            'operation_id': op_id,
            'action': 'install',
            'original': {'release': {'schema_version': 2, 'data_compatibility': orig_compat}},
            'selected': {'selection': {'control': {'reference': 'img-new'}}},
        }
        sel_obj = {'selection': {'control': {'reference': 'img-new'}}, 'release': {'schema_version': 2, 'data_compatibility': new_compat}}
        plan_obj = {'schema_version': 1, 'databases': {'bench': {'version': 2, 'contract': 'b' * 64, 'steps': [step1_b, step2_b]}, 'gateway': {'version': 1, 'contract': 'c' * 64, 'steps': [step1_g]}}}
        pending_obj = {'bench': [step2_b], 'gateway': []}

        # 4a. stop_database_jobs 允许本操作 dryrun 容器挂载并拒绝跨库错挂。
        dryrun_mount = str(op_dir / 'online-migration-dryrun/bench')
        valid_dryrun_inspect = [{
            'Id': 'cid-dry',
            'Name': f'/bench-database-dryrun-{op_id}-bench',
            'Image': 'sha256:img-ctrl',
            'Config': {'Labels': {'vibebench.role': 'database-migration'}},
            'Mounts': [{'Source': dryrun_mount, 'Destination': '/data'}],
            'State': {'Running': False},
        }]
        bad_mount_inspect = [{
            **valid_dryrun_inspect[0],
            'Mounts': [{'Source': str(host.data / 'bench'), 'Destination': '/data'}],
        }]
        docker_cmds: list[tuple] = []

        def fake_docker_valid(*args, **kwargs):
            docker_cmds.append(args)
            if args[:2] == ('ps', '-aq'):
                return 'cid-dry\n'
            if args[0] == 'inspect':
                return json.dumps(valid_dryrun_inspect)
            return ''

        with patch.object(host, 'verify_images', return_value={'control': {'Id': 'sha256:img-ctrl', 'Config': {'Labels': {'vibebench.online-ddl': '1'}}}}), \
             patch('system_update_host.docker', side_effect=fake_docker_valid):
            host.stop_database_jobs(op_obj)
        self.assertIn(('rm', 'cid-dry'), docker_cmds)

        with patch.object(host, 'verify_images', return_value={'control': {'Id': 'sha256:img-ctrl'}}), \
             patch('system_update_host.docker', side_effect=lambda *a, **k: 'cid-dry\n' if a[:2] == ('ps', '-aq') else json.dumps(bad_mount_inspect)):
            with self.assertRaisesRegex(ValueError, '归属或挂载不符'):
                host.stop_database_jobs(op_obj)

        # 4b. 预演耗时超阈值（2000ms > 1500ms）触发 FallbackToOfflinePath 且先清 dryrun 目录不碰真库。
        def slow_runner(op, img, name, entry, mount_dir, save, *, online=False, dryrun=False, timeout=300):
            return {'database': name, 'current_version': 2, 'target_version': 2, 'steps': [{**s, 'state': 'completed'} for s in entry['steps']], 'ddl_duration_ms': ONLINE_DDL_MAX_DURATION_MS + 500}

        with patch.object(host, 'verify_images', return_value={'control': {'Id': 'sha256:img-ctrl', 'Config': {'Labels': {'vibebench.online-ddl': '1'}}}}), \
             patch.object(host, '_run_database_migration_container', side_effect=slow_runner), \
             patch.object(host, 'stop_database_jobs', return_value=None):
            with self.assertRaises(FallbackToOfflinePath):
                host.execute_online_migrations(op_obj, sel_obj, plan_obj, pending_obj, lambda: None)
        self.assertFalse((op_dir / 'online-migration-dryrun').exists())

        # 4c. 预演通过（25ms + 只增加列）后对真库在线执行成功。
        run_calls: list[tuple[bool, Path]] = []

        def fast_additive_runner(op, img, name, entry, mount_dir, save, *, online=False, dryrun=False, timeout=300):
            run_calls.append((dryrun, mount_dir))
            db_file = mount_dir / ('db.sqlite' if name == 'bench' else 'gateway.sqlite')
            with sqlite3.connect(db_file) as c:
                c.execute('ALTER TABLE items ADD COLUMN extra_tag TEXT')
                c.execute("INSERT INTO system_schema_migrations VALUES('bench.new-col.2', 2, ?)", ('2' * 64,))
                c.commit()
            return {'database': name, 'current_version': 2, 'target_version': 2, 'steps': [{**s, 'state': 'completed'} for s in entry['steps']], 'ddl_duration_ms': 25}

        with patch.object(host, 'verify_images', return_value={'control': {'Id': 'sha256:img-ctrl', 'Config': {'Labels': {'vibebench.online-ddl': '1'}}}}), \
             patch.object(host, '_run_database_migration_container', side_effect=fast_additive_runner), \
             patch.object(host, 'stop_database_jobs', return_value=None):
            mig_summary = host.execute_online_migrations(op_obj, sel_obj, plan_obj, pending_obj, lambda: None)
        self.assertEqual(len(run_calls), 2)
        self.assertTrue(run_calls[0][0])
        self.assertFalse(run_calls[1][0])
        self.assertEqual(mig_summary['bench']['state'], 'completed')
        self.assertEqual(mig_summary['bench']['live_ddl_duration_ms'], 25)
        self.assertFalse((op_dir / 'online-migration-dryrun').exists())

        # 4d. P1-05：FallbackToOfflinePath 时若清理热备后空间仍不足，直接 abort 保持在线且不调用 block()/cancel_inference()。
        base_sp, engine_sp, stub_sp = self._new_updater_base(local_account_id=0, fallback_after_backup=True)
        cleaned_backups: list[bool] = []
        with patch.object(stub_sp, 'cleanup_online_migration_artifacts', side_effect=lambda op, include_backup=False: cleaned_backups.append(include_backup), create=True), \
             patch.object(stub_sp, 'offline_snapshot_space_ok', return_value=(False, '可用空间不足'), create=True), \
             patch.object(stub_sp, 'block', wraps=stub_sp.block) as spy_block, \
             patch.object(stub_sp, 'cancel_inference', wraps=stub_sp.cancel_inference) as spy_cancel:
            sub_sp = engine_sp.submit('install', base_sp.request())
            res_sp = self._wait_terminal(engine_sp, sub_sp['operation_id'])
        self.assertEqual(res_sp['phase'], 'failed')
        self.assertEqual(cleaned_backups, [True])
        self.assertIn('空间预检未通过', res_sp.get('error') or '')
        self.assertEqual(spy_block.call_count, 0)
        self.assertEqual(spy_cancel.call_count, 0)

    def test_p1_06_commit_crash_between_operation_and_state_reconciles_current_and_rollout(self) -> None:
        """P1-06 回归：operation.json 已落盘 release_started=True 但 state.json 尚未落盘前崩溃，重启前向恢复必须幂等补齐 current/history/rollout。"""
        base, engine, stub = self._new_updater_base(local_account_id=0)
        req = base.request()
        op_id = req['operation_id']
        original_release = engine.state['current']['release']['release']
        # 正常执行到提交点后强制模拟“operation.json 有 release_started=True，而 state.json 仍停留在旧版本”的双写崩溃态。
        base_f, engine_f, stub_f = self._new_updater_base(local_account_id=0, fail_at='after_release_switch')
        sub = engine_f.submit('install', base_f.request())
        res = self._wait_terminal(engine_f, sub['operation_id'])
        self.assertEqual(res['phase'], 'reconcile')
        # 人工把 state.json 回退至旧版（模拟 operation.json 先写成功、state.json 未写入即崩溃）。
        stored_op = engine_f._operation(sub['operation_id'])
        engine_f.state['current'] = stored_op['original']
        engine_f.state['history'] = []
        engine_f.state['account_rollout_operation'] = None
        engine_f.state['active_operation'] = sub['operation_id']
        engine_f._persist()

        # 启动新引擎执行恢复，验证前向收口并补齐 state['current'] / history / account_rollout_operation。
        stub_f.fail_at = None
        with patch.object(stub_f, 'reconcile_bluegreen_commit', return_value=('blue', 'green'), create=True):
            restarted = SystemUpdater(base_f.policy, backend=stub_f)
            restarted.resume()
            self.assertIsNotNone(restarted.worker)
            restarted.worker.join(10)
            recovered = restarted.operation(sub['operation_id'])
        self.assertEqual(recovered['phase'], 'succeeded')
        self.assertEqual(restarted.state['current']['release']['release'], stored_op['selected']['release']['release'])
        self.assertEqual(restarted.state['account_rollout_operation'], sub['operation_id'])
        self.assertEqual(restarted.state['history'][0]['release']['release'], original_release)
        # 2. P1-07：第二次双写中断（operation.json 已写 succeeded 且 release_started=True，但 state.json 仍停旧版），
        # resume() 命中 DONE 分支时也必须先幂等补齐 state.json 再释放 active_operation。
        restarted.state['current'] = stored_op['original']
        restarted.state['history'] = []
        restarted.state['account_rollout_operation'] = None
        restarted.state['active_operation'] = sub['operation_id']
        restarted._persist()
        restarted2 = SystemUpdater(base_f.policy, backend=stub_f)
        restarted2.resume()
        self.assertIsNone(restarted2.state.get('active_operation'))
        self.assertEqual(restarted2.state['current']['release']['release'], stored_op['selected']['release']['release'])
        self.assertEqual(restarted2.state['account_rollout_operation'], sub['operation_id'])
        self.assertEqual(restarted2.state['history'][0]['release']['release'], original_release)
        if restarted2.blue_drain_worker:
            restarted2.blue_drain_worker.join(5)

    def test_redteam_r1_ledger_probe_abort_static_space_lease_order_agy_identity_and_cleanup_reconcile(self) -> None:
        """第一轮红队全收口回归：P1-02 台账探针 abort、P1-03 静态离线空间预检、P1-04 续租先于刷新、P1-05 AGY 首启摘要兼容、P1-06 清理失败进 reconcile。"""
        # 1. P1-02：SQLite 临时锁冲突返回 abort，真正缺迁移台账表才返回 offline。
        step1_b = {'id': 'bench.baseline.1', 'version': 1, 'predecessor': 0, 'checksum': '1' * 64, 'engine': 'sqlite', 'kind': 'schema', 'rollback_mode': 'compatible'}
        step1_g = {'id': 'gateway.baseline.1', 'version': 1, 'predecessor': 0, 'checksum': '3' * 64, 'engine': 'sqlite', 'kind': 'schema', 'rollback_mode': 'compatible'}
        compat = {'bench': {'contract': 'a' * 64, 'rollback_compatible': ['a' * 64]}, 'gateway': {'contract': 'c' * 64, 'rollback_compatible': ['c' * 64]}}
        op_meta = {'action': 'install', 'original': {'release': {'schema_version': 2, 'data_compatibility': compat}}}
        sel_meta = {'release': {'schema_version': 2, 'data_compatibility': compat}}
        plan_obj = {'schema_version': 1, 'databases': {'bench': {'version': 1, 'contract': 'a' * 64, 'steps': [step1_b]}, 'gateway': {'version': 1, 'contract': 'c' * 64, 'steps': [step1_g]}}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'bench').mkdir()
            (root / 'gateway').mkdir()
            # 无台账表的旧库 → 明确 offline。
            with sqlite3.connect(root / 'bench/db.sqlite') as c:
                c.execute('CREATE TABLE accounts(id INTEGER PRIMARY KEY)')
            with sqlite3.connect(root / 'gateway/gateway.sqlite') as c:
                c.execute('CREATE TABLE accounts(id INTEGER PRIMARY KEY)')
            self.assertEqual(inspect_bluegreen_migrations(root, op_meta, sel_meta, plan_obj)['mode'], 'offline')
            # SQLite 临时锁冲突 → 必须返回 abort（绝不误踢去离线停服）。
            with patch('system_update_bluegreen.sqlite3.connect', side_effect=sqlite3.OperationalError('database is locked')):
                locked_check = inspect_bluegreen_migrations(root, op_meta, sel_meta, plan_obj)
            self.assertEqual(locked_check['mode'], 'abort')

        # 2. P1-03：静态判定 decision='offline'（已处于蓝绿槽）也必须先验离线快照空间；空间不足时直接 abort 零停服，且 sqlite3.Error 不漏抛。
        base_s, engine_s, stub_s = self._new_updater_base(local_account_id=0)
        stub_s.cutover_verdict = {'decision': 'offline', 'source_slot': 'blue', 'reason': 'kind=data 需离线迁移'}
        with patch.object(stub_s, 'offline_snapshot_space_ok', return_value=(False, '数据库快照空间不足'), create=True), \
             patch.object(stub_s, 'block', wraps=stub_s.block) as spy_block, \
             patch.object(stub_s, 'cancel_inference', wraps=stub_s.cancel_inference) as spy_cancel:
            sub_s = engine_s.submit('install', base_s.request())
            res_s = self._wait_terminal(engine_s, sub_s['operation_id'])
        self.assertEqual(res_s['phase'], 'failed')
        self.assertIn('空间预检未通过', res_s.get('error') or '')
        self.assertEqual(spy_block.call_count, 0)
        self.assertEqual(spy_cancel.call_count, 0)

        base_h = updater_tests.SystemUpdaterTests()
        base_h.setUp()
        self.addCleanup(base_h.doCleanups)
        host = HostDeployment(base_h.policy)
        with patch('system_update_host.check_snapshot_space', side_effect=sqlite3.OperationalError('locked')):
            ok_sp, err_sp = host.offline_snapshot_space_ok({'operation_id': str(uuid.uuid4())})
        self.assertFalse(ok_sp)
        self.assertIn('locked', err_sp or '')

        # 3. P1-04：Step 2.5 静止确认后必须先续租 15s slot-drain，再调用 refresh_bluegreen_environments，并紧接着复核编排静止。
        base_l, engine_l, stub_l = self._new_updater_base(local_account_id=0)
        order_log: list[str] = []
        orig_slot_req = stub_l.slot_request

        def tracking_slot_req(slot, service, path, body=None, timeout=15.0):
            if slot == 'blue' and service == 'orchestrator' and path == '/internal/slot-drain':
                order_log.append(f"drain:{(body or {}).get('drain_hold_ms')}")
            elif slot == 'blue' and service == 'orchestrator' and path == '/internal/standby/ready':
                order_log.append('quiesce_check')
            return orig_slot_req(slot, service, path, body=body, timeout=timeout)

        def tracking_refresh(op):
            order_log.append('refresh_envs')
            return []

        with patch.object(stub_l, 'slot_request', side_effect=tracking_slot_req), \
             patch.object(stub_l, 'refresh_bluegreen_environments', side_effect=tracking_refresh, create=True):
            sub_l = engine_l.submit('install', base_l.request())
            res_l = self._wait_terminal(engine_l, sub_l['operation_id'])
        self.assertEqual(res_l['phase'], 'succeeded')
        if engine_l.blue_drain_worker:
            engine_l.blue_drain_worker.join(5)
        refresh_idx = order_log.index('refresh_envs')
        # 刷新前已有第二次 15000ms 续租，且刷新后紧接一次 quiesce_check 复核。
        self.assertEqual(order_log[:refresh_idx].count('drain:15000'), 2)
        self.assertEqual(order_log[refresh_idx + 1], 'quiesce_check')

        # 4. P1-05：真实 HostDeployment.metadata() 剥离 AGY 首启标记 agy_initial_preparation_pending，真实身份字段改动仍触发拦截。
        bench_db = host.data / 'bench/db.sqlite'
        gw_db = host.data / 'gateway/gateway.sqlite'
        bench_db.parent.mkdir(parents=True, exist_ok=True)
        gw_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(bench_db) as c:
            c.execute('CREATE TABLE account_environments (environment_id TEXT PRIMARY KEY, name TEXT, account_id INTEGER, fingerprint_json TEXT)')
            c.execute('CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, profile_path TEXT, cc2api_account_id INTEGER)')
            c.execute('CREATE TABLE account_credential_ownerships (account_id INTEGER PRIMARY KEY, record_json TEXT)')
            c.execute('CREATE TABLE local_credential_authorizations (account_id INTEGER PRIMARY KEY, record_json TEXT)')
            c.execute(
                "INSERT INTO account_environments VALUES('env-agy-1', 'agy:27', NULL, ?)",
                (json.dumps({'platform': 'antigravity', 'gateway_account_id': 27, 'agy_initial_preparation_pending': True}),),
            )
            c.commit()
        with sqlite3.connect(gw_db) as c:
            c.execute('CREATE TABLE accounts (id INTEGER PRIMARY KEY, email TEXT, device_id TEXT, account_uuid TEXT, organization_uuid TEXT, canonical_env TEXT)')
            c.execute('CREATE TABLE oauth_account_ownerships (account_id INTEGER PRIMARY KEY, record_json TEXT)')
            c.commit()
        meta_before = host.metadata()
        # 模拟 agy-environment-preparation 完成首次自动唤醒，移除 agy_initial_preparation_pending。
        with sqlite3.connect(bench_db) as c:
            c.execute(
                "UPDATE account_environments SET fingerprint_json=? WHERE environment_id='env-agy-1'",
                (json.dumps({'gateway_account_id': 27, 'platform': 'antigravity'}),),
            )
            c.commit()
        meta_after_wake = host.metadata()
        self.assertEqual(meta_before['identity_sha256'], meta_after_wake['identity_sha256'])
        # 改动受保护身份字段（如 gateway_account_id）仍必须改变摘要。
        with sqlite3.connect(bench_db) as c:
            c.execute(
                "UPDATE account_environments SET fingerprint_json=? WHERE environment_id='env-agy-1'",
                (json.dumps({'gateway_account_id': 99, 'platform': 'antigravity'}),),
            )
            c.commit()
        meta_tampered = host.metadata()
        self.assertNotEqual(meta_before['identity_sha256'], meta_tampered['identity_sha256'])

        # 5. P1-06：在线迁移容器清理失败绝不吞错释放 active_operation，必须落入 reconcile 等待对账。
        base_c, engine_c, stub_c = self._new_updater_base(local_account_id=0, fallback_after_backup=True)
        with patch.object(stub_c, 'cleanup_online_migration_artifacts', side_effect=RuntimeError('docker daemon unavailable'), create=True):
            sub_c = engine_c.submit('install', base_c.request())
            res_c = self._wait_terminal(engine_c, sub_c['operation_id'])
        self.assertEqual(res_c['phase'], 'reconcile')
        self.assertEqual(engine_c.state.get('active_operation'), sub_c['operation_id'])

        # 6. P1-04 残留回归：Step 2.6 与 hold 内排空两段各自未超预算，但累计超过原编排 15s 租期时必须在提交前安全回退。
        base_cum, engine_cum, stub_cum = self._new_updater_base(local_account_id=0)
        orig_verify_cum = stub_cum.verify_slot_health
        orig_ingress_cum = stub_cum.ingress_request

        def verify_near_limit(slot, operation, selected, plan=None):
            time.sleep(0.11)
            return orig_verify_cum(slot, operation, selected, plan)

        def hold_near_limit(path, body=None, timeout=10.0):
            if path == '/_ingress/hold':
                time.sleep(0.08)
            return orig_ingress_cum(path, body=body, timeout=timeout)

        with patch.object(stub_cum, 'verify_slot_health', side_effect=verify_near_limit), \
             patch.object(stub_cum, 'ingress_request', side_effect=hold_near_limit), \
             patch.object(system_updater_mod, 'BLUE_ORCH_QUIESCE_HOLD_MS', 150), \
             patch.object(system_updater_mod, 'BLUE_ORCH_PRE_HOLD_VERIFY_BUDGET_SECONDS', 0.14), \
             patch.object(system_updater_mod, 'BLUE_CUTOVER_PRE_COMMIT_BUDGET_SECONDS', 0.12):
            sub_cum = engine_cum.submit('install', base_cum.request())
            res_cum = self._wait_terminal(engine_cum, sub_cum['operation_id'])
        self.assertEqual(res_cum['phase'], 'failed')
        self.assertFalse(stub_cum.env_committed)
        self.assertIn('静止租期在进入暂存收紧前已到期', res_cum.get('error') or '')
        self.assertIn(('ingress_request', '/_ingress/abort-hold', {}), stub_cum.events)
        self.assertIn(('slot_request', 'blue', 'gateway', '/admin/runtime/system-update/slot-resume', {}), stub_cum.events)
        self.assertIn(('slot_request', 'blue', 'orchestrator', '/internal/slot-resume', {}), stub_cum.events)


if __name__ == '__main__':
    unittest.main()
