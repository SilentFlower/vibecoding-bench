"""核对 AGY 原厂 CLI 日志在工作区清理前的归档、去噪和滚动保留。"""
import gzip
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agy_cli_logs
from agy_environment import clear_work_copies

REVISION = 'a' * 64
SCOPE = 'b' * 64


class AgyCliLogTests(unittest.TestCase):
    """覆盖工作区清理的日志保全边界。"""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sessions = self.root / 'runtime/native/agy-tui-sessions' / REVISION / SCOPE

    def log_folder(self, workspace: str) -> Path:
        """建立原厂日志目录。@param workspace 工作区名。@return 日志目录。"""
        folder = self.sessions / 'workspaces' / workspace / 'home/.gemini/antigravity-cli/log'
        folder.mkdir(parents=True)
        return folder

    def archived(self) -> dict:
        """读回全部归档正文。@return 归档文件名到正文的映射。"""
        target = self.root / agy_cli_logs.ARCHIVE_FOLDER
        return {path.name: gzip.decompress(path.read_bytes()) for path in target.glob('*/*.gz')}

    def test_cleanup_archives_filtered_logs_and_skips_links(self) -> None:
        """清理工作区前归档去噪日志，跳过链接和非日志文件，索引记录来源。@return 无。"""
        folder = self.log_folder('w1')
        (folder / 'cli-20261209_054331.log').write_bytes(
            b'I1209 05:43:31 1 server.go:1] start\n'
            b'I1209 05:43:31 9 file_watcher.go:2] noise\n'
            b'E1209 05:44:00 3 errorreport.go:282] oauth2: token expired and refresh token is not set\n')
        secret = self.root / 'outside.txt'
        secret.write_text('不得进入归档')
        (folder / 'cli-20261209_060000.log').symlink_to(secret)
        (folder / 'notes.txt').write_text('无关文件')
        (self.sessions / 'session.json').write_text('{}')
        self.assertEqual(1, agy_cli_logs.archive(self.root))
        # 清理时再次归档同一文件不会重复写入。
        clear_work_copies(SimpleNamespace(_root=lambda row: self.root), {})
        self.assertFalse((self.sessions / 'workspaces').exists())
        self.assertTrue((self.sessions / 'session.json').is_file())
        archived = self.archived()
        self.assertEqual(1, len(archived))
        name, body = next(iter(archived.items()))
        self.assertTrue(name.endswith('-cli-20261209_054331.log.gz'))
        self.assertNotIn(b'file_watcher', body)
        self.assertIn(b'refresh token is not set', body)
        target = self.root / agy_cli_logs.ARCHIVE_FOLDER
        day = next(target.iterdir())
        self.assertEqual(0o700, day.stat().st_mode & 0o777)
        self.assertEqual(0o600, (day / name).stat().st_mode & 0o777)
        index = [json.loads(line) for line in (day / 'index.jsonl').read_text().splitlines()]
        self.assertEqual([name], [entry['file'] for entry in index])
        self.assertTrue(index[0]['source'].endswith('workspaces/w1/home/.gemini/antigravity-cli/log/cli-20261209_054331.log'))

    def test_retention_drops_old_days_and_oldest_files_over_budget(self) -> None:
        """超出保留天数的整天目录删除，总量超限时先删最旧归档。@return 无。"""
        target = self.root / agy_cli_logs.ARCHIVE_FOLDER
        stale = target / time.strftime('%Y%m%d', time.gmtime(time.time() - 9 * 86400))
        stale.mkdir(parents=True)
        (stale / 'old.gz').write_bytes(b'x')
        for index, name in enumerate(('cli-1.log', 'cli-2.log', 'cli-3.log')):
            path = self.log_folder(f'w{index}') / name
            path.write_bytes(os.urandom(4096))
            os.utime(path, (time.time() - 300 + index, time.time() - 300 + index))
        with patch.object(agy_cli_logs, 'RETENTION_BYTES', 9000):
            self.assertEqual(3, agy_cli_logs.archive(self.root))
        self.assertFalse(stale.exists())
        kept = sorted(name.split('-', 1)[1] for name in self.archived())
        self.assertEqual(['cli-2.log.gz', 'cli-3.log.gz'], kept)


if __name__ == '__main__':
    unittest.main()
