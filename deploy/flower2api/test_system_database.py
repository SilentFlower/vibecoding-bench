"""真实双库/WAL 的快照、故障恢复和精确保留验收。"""
import copy
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from system_update_database import DATABASES, create_snapshot, restore_snapshot, rotate_snapshots, verify_snapshot, assert_gateway_platform_support
from runtime_files import atomic_json


class DatabaseSnapshotTests(unittest.TestCase):
    """验证实际数据库内容及中断边界，全部使用合成数据。"""

    def test_old_control_is_blocked_when_new_platform_accounts_exist(self) -> None:
        """受控回退按当前数据阻止旧程序误用AGY账号。@return 无。"""
        database = self.root / DATABASES['gateway']
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY,platform TEXT DEFAULT 'claude_code')")
            connection.execute("INSERT INTO accounts(id) VALUES(1)")
        assert_gateway_platform_support(self.root, {})
        with sqlite3.connect(database) as connection:
            connection.execute("INSERT INTO accounts VALUES(2,'antigravity')")
        with self.assertRaises(ValueError): assert_gateway_platform_support(self.root, {})
        assert_gateway_platform_support(self.root, {'vibebench.account-platforms': '1'})

    def setUp(self) -> None:
        """创建独立部署与合成双库。@return None。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.operations = self.root / 'updates/operations'
        self.operations.mkdir(parents=True)
        self.connections = []
        for relative in DATABASES.values():
            path = self.root / relative
            path.parent.mkdir()
            database = sqlite3.connect(path)
            database.execute('PRAGMA journal_mode=WAL')
            database.execute('CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
            database.execute('INSERT INTO records VALUES(1,?)', ('synthetic-before',))
            database.commit()
            self.connections.append(database)
            self.addCleanup(database.close)
        self.operation = self.operation_record()
        self.folder = self.operations / self.operation['operation_id'] / 'database-snapshot'

    def operation_record(self) -> dict:
        """返回新的冻结操作。@return 合成操作。"""
        return {'operation_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()), 'phase': 'succeeded',
            'original': {'release': {'release': 'system-ci-1-1'}}}

    def snapshot(self, *, frozen_sources: dict | None = None) -> dict:
        """保存实际双库快照。@param frozen_sources 冻结主库证明输出。@return 完整清单。"""
        self.folder.parent.mkdir(exist_ok=True)
        atomic_json(self.folder.parent / 'operation.json', self.operation)
        return create_snapshot(self.root, self.folder, 'synthetic', self.operation, frozen_sources=frozen_sources)

    def change(self, text: str) -> None:
        """修改模拟候选程序的数据。:param text: 合成值。@return None。"""
        for relative in DATABASES.values():
            with sqlite3.connect(self.root / relative) as database:
                database.execute('UPDATE records SET value=?', (text,))

    def values(self) -> list[str]:
        """读取两库实际记录。@return 合成值。"""
        values = []
        for relative in DATABASES.values():
            database = sqlite3.connect(self.root / relative)
            try:
                values.append(database.execute('SELECT value FROM records WHERE id=1').fetchone()[0])
            finally:
                database.close()
        return values

    def test_wal_commits_snapshot_and_restore_exact_data(self) -> None:
        """WAL 内已提交数据进入快照，失败恢复两库一致。@return None。"""
        snapshot = self.snapshot()
        self.assertEqual(set(snapshot['databases']), {'bench', 'gateway'})
        self.assertEqual(snapshot['schema_version'], 1)
        self.assertTrue(all(item['logical_sha256'] for item in snapshot['databases'].values()))
        for database in self.connections:
            database.close()
        self.change('synthetic-candidate')
        restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        self.assertEqual(self.values(), ['synthetic-before', 'synthetic-before'])
        self.assertEqual({value['state'] for value in self.operation['database_restore'].values()}, {'completed'})

    def test_fresh_snapshot_reuses_checks_and_existing_snapshot_is_revalidated(self) -> None:
        """同一次创建复用检查结果，既有完成清单仍要求完整复核。@return 无。"""
        with patch('system_update_database.verify_snapshot', wraps=verify_snapshot) as verify:
            snapshot = self.snapshot()
            verify.assert_not_called()
            self.assertEqual(snapshot, self.snapshot())
            verify.assert_called_once_with(self.folder, 'synthetic', self.operation)

    def test_historical_snapshot_keeps_full_logical_digest_check(self) -> None:
        """历史清单按原规则复核逻辑摘要。@return 无。"""
        snapshot = self.snapshot()
        self.assertEqual(snapshot['schema_version'], 1)
        snapshot['databases']['gateway']['logical_sha256'] = 'f' * 64
        atomic_json(self.folder / 'manifest.json', snapshot)
        with self.assertRaisesRegex(ValueError, '逻辑校验'):
            verify_snapshot(self.folder, 'synthetic', self.operation)

    def test_frozen_byte_snapshot_includes_committed_wal_and_restores(self) -> None:
        """旧进程退出后把已提交 WAL 合入双库快照，文件证明只在本次创建产生。@return 无。"""
        for connection in self.connections:
            connection.close()
        paths = [self.root / relative for relative in DATABASES.values()]
        subprocess.run([sys.executable, '-c', """
import os, sqlite3, sys
connections = [sqlite3.connect(path) for path in sys.argv[1:]]
for connection in connections:
    connection.execute('PRAGMA wal_autocheckpoint=0')
    connection.execute("UPDATE records SET value='committed-wal'")
    connection.commit()
os._exit(0)
""", *paths], check=True)
        self.assertTrue(all(path.with_name(path.name + '-wal').stat().st_size > 0 for path in paths))
        sources = {}
        snapshot = self.snapshot(frozen_sources=sources)
        self.assertEqual(set(sources), set(DATABASES))
        self.assertEqual(snapshot['schema_version'], 2)
        self.assertTrue(all(item['logical_sha256'] is None for item in snapshot['databases'].values()))
        for name, path in zip(DATABASES, paths):
            self.assertEqual(path.read_bytes(), (self.folder / f'{name}.sqlite').read_bytes())
        resumed_sources = {}
        self.assertEqual(self.snapshot(frozen_sources=resumed_sources), snapshot)
        self.assertFalse(resumed_sources)
        self.change('synthetic-candidate')
        restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        self.assertEqual(self.values(), ['committed-wal', 'committed-wal'])

    def test_wal_busy_keeps_sqlite_backup_and_disables_startup_reuse(self) -> None:
        """只读者占有 WAL 检查点时，原备份保存已提交记录。@return 无。"""
        with closing(sqlite3.connect(self.root / DATABASES['bench'])) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM records').fetchall()
            self.change('after-reader')
            sources = {}
            snapshot = self.snapshot(frozen_sources=sources)
            self.assertNotIn('bench', sources)
            self.assertEqual(snapshot['schema_version'], 2)
            self.assertIsNotNone(snapshot['databases']['bench']['logical_sha256'])
            self.assertIsNone(snapshot['databases']['gateway']['logical_sha256'])
            with closing(sqlite3.connect(self.folder / 'bench.sqlite')) as backup:
                self.assertEqual(backup.execute('SELECT value FROM records').fetchone()[0], 'after-reader')

    def test_one_database_failure_leaves_unpublished_pair_for_retry(self) -> None:
        """并行失败时保留意图，重试同一次操作才发布完整清单。"""
        self.folder.mkdir(parents=True, mode=0o700)
        blocked = self.folder / 'gateway.sqlite'
        blocked.symlink_to(self.root / DATABASES['gateway'])
        with self.assertRaisesRegex(ValueError, '必须为独立普通文件'):
            self.snapshot()
        self.assertFalse((self.folder / 'manifest.json').exists())
        self.assertTrue((self.folder / 'bench.sqlite').is_file())
        self.assertEqual(self.values(), ['synthetic-before', 'synthetic-before'])
        blocked.unlink()
        snapshot = self.snapshot()
        self.assertEqual(snapshot, verify_snapshot(self.folder, 'synthetic', self.operation))

    def test_partial_restore_resumes_same_pair(self) -> None:
        """第一库替换后中断可继续恢复同一组。@return None。"""
        for database in self.connections:
            database.close()
        self.assertEqual(self.snapshot(frozen_sources={})['schema_version'], 2)
        self.change('synthetic-candidate')
        saved = []
        def save():
            saved.append(copy.deepcopy(self.operation))
            if self.operation['database_restore'].get('bench', {}).get('state') == 'completed':
                raise RuntimeError('synthetic-interruption')
        with self.assertRaisesRegex(RuntimeError, 'synthetic-interruption'):
            restore_snapshot(self.root, self.folder, 'synthetic', self.operation, save)
        self.operation = saved[-1]
        restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        self.assertEqual(self.values(), ['synthetic-before', 'synthetic-before'])

    def test_interrupted_temporary_copy_is_rebuilt(self) -> None:
        """恢复暂存复制中断后由同一持久意图续接。@return None。"""
        self.snapshot()
        for database in self.connections:
            database.close()
        self.change('synthetic-candidate')
        def partial(source, output):
            output.write(source.read(32))
            raise RuntimeError('synthetic-copy-interruption')
        with patch('system_update_database.shutil.copyfileobj', partial), self.assertRaisesRegex(RuntimeError, 'copy-interruption'):
            restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        self.assertEqual(self.values(), ['synthetic-before', 'synthetic-before'])

    def test_admitted_business_data_never_replaced(self) -> None:
        """开放准入后的合法新写入保持。@return None。"""
        self.snapshot()
        self.change('synthetic-later-business')
        self.operation['release_started'] = True
        with self.assertRaisesRegex(ValueError, '后来数据'):
            restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        self.assertEqual(self.values(), ['synthetic-later-business', 'synthetic-later-business'])

    def test_completed_snapshot_still_requires_private_directory(self) -> None:
        """完成标记保持目录权限约束。@return None。"""
        self.snapshot()
        self.folder.chmod(0o755)
        with self.assertRaisesRegex(ValueError, '当前用户私有'):
            verify_snapshot(self.folder, 'synthetic', self.operation)

    def test_corrupt_one_snapshot_rejects_whole_restore(self) -> None:
        """一库快照损坏阻止整组恢复，当前数据保持。@return None。"""
        for database in self.connections:
            database.close()
        self.assertEqual(self.snapshot(frozen_sources={})['schema_version'], 2)
        self.change('synthetic-candidate')
        snapshot = self.folder / 'gateway.sqlite'
        original_size = snapshot.stat().st_size
        with closing(sqlite3.connect(snapshot)) as copy, copy:
            copy.execute("UPDATE records SET value='changed-snapshot'")
        self.assertEqual(snapshot.stat().st_size, original_size)
        with self.assertRaisesRegex(ValueError, '字节校验'):
            restore_snapshot(self.root, self.folder, 'synthetic', self.operation, lambda: None)
        self.assertEqual(self.values(), ['synthetic-candidate', 'synthetic-candidate'])

    def test_wrong_epoch_or_link_rejected(self) -> None:
        """外来代次和链接路径不作为恢复来源。@return None。"""
        self.snapshot()
        changed = {**self.operation, 'epoch': str(uuid.uuid4())}
        with self.assertRaisesRegex(ValueError, '归属'):
            verify_snapshot(self.folder, 'synthetic', changed)
        path = self.folder / 'bench.sqlite'
        path.unlink()
        path.symlink_to(self.root / 'bench/db.sqlite')
        with self.assertRaisesRegex(ValueError, '普通文件'):
            verify_snapshot(self.folder, 'synthetic', self.operation)

    def test_space_failure_preserves_original_without_incomplete_manifest(self) -> None:
        """空间不足在快照及迁移之前受控退出。@return None。"""
        self.folder.parent.mkdir()
        with patch('system_update_database.shutil.disk_usage') as usage:
            usage.return_value.free = 0
            with self.assertRaisesRegex(ValueError, '空间不足'):
                create_snapshot(self.root, self.folder, 'synthetic', self.operation)
        self.assertFalse((self.folder / 'manifest.json').exists())
        self.assertEqual(self.values(), ['synthetic-before', 'synthetic-before'])

    def test_rotation_keeps_two_and_active_dependency(self) -> None:
        """保留两组完成快照及活动引用，外来目录保持。@return None。"""
        identifiers = []
        for index in range(4):
            self.operation = self.operation_record()
            identifiers.append(self.operation['operation_id'])
            self.folder = self.operations / self.operation['operation_id'] / 'database-snapshot'
            self.snapshot()
            path = self.folder / 'manifest.json'
            value = json.loads(path.read_text())
            value['completed_at'] = f'2026-11-12T00:00:0{index}Z'
            atomic_json(path, value)
        external = self.operations / 'external'
        external.mkdir()
        result = rotate_snapshots(self.operations, 'synthetic', {identifiers[0]})
        self.assertEqual(result['removed_operations'], [identifiers[1]])
        self.assertTrue(external.is_dir())
        self.assertEqual(result['retained_groups'], 3)


if __name__ == '__main__':
    unittest.main()
