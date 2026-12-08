"""检查真实兼容演练入口的受信来源与镜像身份边界。"""
import unittest
from concurrent.futures import CancelledError
from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier, Event, Lock
from urllib.error import HTTPError
from unittest.mock import patch

import verify_database_compatibility as verifier


class CompatibilitySourceTests(unittest.TestCase):
    """用读取边界故障验证通道降级规则。"""

    def test_existing_migration_channel_asset_failure_stops(self) -> None:
        """新通道存在时，资产缺失直接失败。@return None。"""
        error = HTTPError('https://synthetic.invalid/index.json', 404, 'synthetic', {}, None)
        with patch.object(verifier, 'fetch_bytes', return_value=b'{"object":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}') as fetch:
            with patch.object(verifier, 'fetch_repository_file', side_effect=error):
                with self.assertRaises(HTTPError):
                    verifier._sources('a' * 64, None)
        self.assertEqual(fetch.call_count, 1)

    def test_only_missing_migration_reference_falls_back(self) -> None:
        """首次迁移通道尚未创建时才读取旧通道。@return None。"""
        error = HTTPError('https://synthetic.invalid/ref', 404, 'synthetic', {}, None)
        with patch.object(verifier, 'fetch_bytes', side_effect=[error, b'{"object":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}']) as fetch:
            with patch.object(verifier, 'fetch_repository_file', side_effect=ValueError('合成停止点')):
                with self.assertRaisesRegex(ValueError, '合成停止点'):
                    verifier._sources('a' * 64, None)
        self.assertEqual(fetch.call_count, 2)
        self.assertTrue(fetch.call_args.args[0].endswith('/updates/v3'))

    def test_ci_token_reaches_reference_and_both_directory_files(self) -> None:
        """CI现有临时令牌沿固定目录读取链路传递。:return: None。"""
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'GH_TOKEN': 'synthetic-ci-token'}), \
                patch.object(verifier, 'fetch_bytes', return_value=b'{"object":{"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}') as fetch, \
                patch.object(verifier, 'fetch_repository_file', side_effect=[b'synthetic-index', ValueError('合成停止点')]) as files:
            with self.assertRaisesRegex(ValueError, '合成停止点'):
                verifier._sources('a' * 64, None)
        self.assertEqual('synthetic-ci-token', fetch.call_args.kwargs['github_token'])
        self.assertEqual(2, files.call_count)
        self.assertTrue(all(call.kwargs['github_token'] == 'synthetic-ci-token' for call in files.call_args_list))

    def test_standalone_entry_and_discovery_work_without_pythonpath(self) -> None:
        """CI 默认环境可直接加载演练入口及独立快照测试。@return None。"""
        environment = dict(os.environ)
        environment.pop('PYTHONPATH', None)
        for arguments in ([str(verifier.REPO / 'deploy/flower2api/verify_database_compatibility.py'), '--help'],
                ['-m', 'unittest', 'discover', '-s', 'deploy/flower2api', '-p', 'test_system_database.py']):
            result = subprocess.run([sys.executable, *arguments], cwd=verifier.REPO, env=environment,
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)


class CompatibilityConcurrencyTests(unittest.TestCase):
    """通过真实线程调度核验并发、结果顺序和失败收口。"""

    def run_verification(self, root: Path, worker, *, workers: int | None = None,
            sources: list | None = None, contracts: dict | None = None) -> dict:
        """隔离外部来源和Docker操作，运行真实协调逻辑。

        :param root: 合成工作目录。
        :param worker: 模拟单来源演练，实际执行于工作线程。
        :param workers: 待验证并发数。
        :param sources: 合成受信历史，默认八个不带合同的来源。
        :param contracts: 合成候选数据合同，默认空。
        :return: 完整协调结果。
        """
        manifest = root / 'build.json'
        manifest.write_text(json.dumps({'parent_revision': 'synthetic', 'images': {
            role: {'reference': role, 'config_digest': role} for role in ('control', 'account')}}))
        if sources is None:
            sources = [({'release': str(index)}, b'synthetic') for index in range(8)]
        with ExitStack() as stack:
            for name, value in (('image_identity', 'candidate'), ('migration_registries', {}),
                    ('data_contracts', contracts or {}), ('_sources', sources)):
                stack.enter_context(patch.object(verifier, name, return_value=value))
            stack.enter_context(patch.object(verifier, '_verify_source', side_effect=worker))
            options = {} if workers is None else {'workers': workers}
            return verifier.verify(manifest, 'synthetic', root / 'proof.json', history_root=root, **options)

    def test_parallel_completion_preserves_source_order_and_bound(self) -> None:
        """两路同时执行且首项后完成时，最终证据仍按来源顺序排列。@return None。"""
        second = Event()
        lock = Lock()
        active = 0
        maximum = 0

        def worker(release, *arguments):
            """用事件强制首两项重叠并交换完成顺序。"""
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                if release['release'] == '0':
                    self.assertTrue(second.wait(5))
                if release['release'] == '1':
                    second.set()
                return release, 0.01
            finally:
                with lock:
                    active -= 1

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = self.run_verification(root, worker, workers=2)
            self.assertEqual(result['sources'], [{'release': str(index)} for index in range(8)])
            self.assertEqual(json.loads((root / 'proof.json').read_text()), result)
        self.assertEqual(maximum, 2)
        self.assertEqual(active, 0)

    def test_default_remains_serial(self) -> None:
        """默认协调行为依次完成全部八个来源。@return None。"""
        sequence = []

        def worker(release, *arguments):
            """记录串行顺序并返回合成证据。"""
            sequence.append(release['release'])
            return release, 0.01

        with tempfile.TemporaryDirectory() as folder:
            self.run_verification(Path(folder), worker)
        self.assertEqual(sequence, list(map(str, range(8))))

    def test_four_workers_reach_barrier_keep_bound_and_restore_source_order(self) -> None:
        """八来源分两批进入真实四路屏障，完成乱序仍保留完整且有序证据。:return: None。"""
        barrier = Barrier(4)
        first_finished = Event()
        lock = Lock()
        active = 0
        maximum = 0
        completed = []

        def worker(release, *arguments):
            """四个实际线程同时就绪，并强制来源0晚于来源1完成。"""
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                barrier.wait(timeout=5)
                if release['release'] == '0':
                    self.assertTrue(first_finished.wait(5))
                with lock:
                    completed.append(release['release'])
                if release['release'] == '1':
                    first_finished.set()
                return release, 0.01
            finally:
                with lock:
                    active -= 1

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = self.run_verification(root, worker, workers=4)
            self.assertEqual(result['sources'], [{'release': str(index)} for index in range(8)])
            self.assertEqual(json.loads((root / 'proof.json').read_text()), result)
        self.assertLess(completed.index('1'), completed.index('0'))
        self.assertEqual(maximum, 4)
        self.assertEqual(active, 0)

    def test_four_worker_failure_waits_for_all_started_sources_and_keeps_existing_proof(self) -> None:
        """首批四路失败后全部收口，排队来源停止，原证据文件保持原字节。:return: None。"""
        barrier = Barrier(4)
        lock = Lock()
        started = []
        cleaned = []
        error = RuntimeError('合成四路来源失败')

        def worker(release, raw, candidate, registries, contracts, history, stopped):
            """通过首批屏障保证四路真实启动，失败意图先于线程领取下一项。"""
            if stopped.is_set():
                raise CancelledError()
            with lock:
                started.append(release['release'])
            try:
                barrier.wait(timeout=5)
                if release['release'] == '0':
                    stopped.set()
                    raise error
                self.assertTrue(stopped.wait(5))
                return release, 0.01
            finally:
                with lock:
                    cleaned.append(release['release'])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proof = root / 'proof.json'
            proof.write_bytes(b'original-proof')
            with self.assertRaises(RuntimeError) as caught:
                self.run_verification(root, worker, workers=4)
            self.assertIs(caught.exception, error)
            self.assertEqual(proof.read_bytes(), b'original-proof')
        self.assertEqual(set(started), set(map(str, range(4))))
        self.assertEqual(set(cleaned), set(started))

    def test_cli_accepts_four_and_rejects_three_before_verification(self) -> None:
        """实际命令行解析接受4路，非法3路在验证函数调用之前拒绝。:return: None。"""
        arguments = ['verify', '--manifest', '/synthetic/build', '--output', '/synthetic/proof',
            '--public-key', 'a' * 64, '--workers']
        with patch.object(sys, 'argv', [*arguments, '4']), patch.object(verifier, 'verify', return_value={'sources': []}) as verify:
            verifier.main()
            self.assertEqual(verify.call_args.kwargs['workers'], 4)
        with patch.object(sys, 'argv', [*arguments, '3']), patch.object(verifier, 'verify') as verify:
            with self.assertRaises(SystemExit):
                verifier.main()
            verify.assert_not_called()

    def test_source_container_safety_limits_remain_bounded(self) -> None:
        """并发扩展继续使用原容器隔离和单容器资源限制。:return: None。"""
        arguments = verifier._container_arguments(Path('/synthetic/data'))
        for option, value in (('--network', 'none'), ('--cap-drop', 'ALL'),
                ('--security-opt', 'no-new-privileges'), ('--pids-limit', '128'), ('--memory', '768m')):
            self.assertEqual(arguments[arguments.index(option) + 1], value)
        self.assertIn('--read-only', arguments)

    def test_failure_waits_cleanup_cancels_pending_and_preserves_error(self) -> None:
        """来源失败后排队项停止，运行项收口完成后传播原异常。@return None。"""
        second = Event()
        cleaned = Event()
        started = []
        error = RuntimeError('合成来源失败')

        def worker(release, raw, candidate, registries, contracts, history, stopped):
            """模拟单来源失败通知及另一路 finally 收口。"""
            if stopped.is_set():
                raise CancelledError()
            started.append(release['release'])
            if release['release'] == '0':
                self.assertTrue(second.wait(5))
                stopped.set()
                raise error
            try:
                second.set()
                self.assertTrue(stopped.wait(5))
                return release, 0.01
            finally:
                cleaned.set()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(RuntimeError) as caught:
                self.run_verification(root, worker, workers=2)
            self.assertIs(caught.exception, error)
            self.assertFalse((root / 'proof.json').exists())
        self.assertTrue(cleaned.is_set())
        self.assertEqual(set(started), {'0', '1'})

    def test_worker_stop_and_failure_keep_original_error_context(self) -> None:
        """停止任务在Docker前退出，实际来源失败附加身份并保留异常类型。@return None。"""
        stopped = Event()
        stopped.set()
        release = {'release': 'synthetic', 'control': {'reference': 'original',
            'config_digest': 'synthetic', 'registry_digest': 'synthetic'}}
        with patch.object(verifier, 'image_identity') as identity, patch.object(verifier, 'command') as command:
            with self.assertRaises(CancelledError):
                verifier._verify_source(release, b'', 'candidate', {}, {}, Path('/synthetic'), stopped)
            identity.assert_not_called()
            command.assert_not_called()
        error = ValueError('合成镜像身份失败')
        stopped.clear()
        with patch.object(verifier, 'image_identity', side_effect=error):
            with self.assertRaises(ValueError) as caught:
                verifier._verify_source(release, b'', 'candidate', {}, {}, Path('/synthetic'), stopped)
        self.assertIs(caught.exception, error)
        self.assertEqual(error.__notes__, ['兼容演练来源：synthetic'])
        self.assertTrue(stopped.is_set())

    def test_invalid_workers_stop_before_external_work(self) -> None:
        """非法并发输入在读取文件和Docker之前拒绝。@return None。"""
        for workers in (True, False, 0, 3, 5, 8, '2', '4'):
            with self.subTest(workers=workers), patch.object(verifier, 'image_identity') as identity:
                with self.assertRaises(ValueError):
                    verifier.verify(Path('/synthetic/missing'), '', Path('/synthetic/proof'), workers=workers)
                identity.assert_not_called()


class CompatibilitySourcePolicyTests(unittest.TestCase):
    """核验按数据合同是否变化选择4个或8个演练来源。"""

    run_verification = CompatibilityConcurrencyTests.run_verification

    @staticmethod
    def history(latest: dict | None) -> list:
        """构造按新到旧排列的八个合成历史来源。

        :param latest: 最新发行的两库合同；None 表示清单缺少合同字段。
        :return: 与 `_sources` 返回形态一致的来源列表。
        """
        sources = [({'release': str(index), 'data_compatibility': {name: {'contract': 'old-' + name}
            for name in ('bench', 'gateway')}}, b'synthetic') for index in range(8)]
        if latest is None:
            del sources[0][0]['data_compatibility']
        else:
            sources[0][0]['data_compatibility'] = {name: {'contract': value} for name, value in latest.items()}
        return sources

    def run_policy(self, latest: dict | None, contracts: dict) -> tuple[list, dict, dict]:
        """运行真实协调逻辑并捕获完成事件。

        :param latest: 最新发行的两库合同。
        :param contracts: 候选两库合同。
        :return: 实际演练来源、证据结果与完成事件。
        """
        visited = []
        lock = Lock()

        def worker(release, *arguments):
            """记录实际演练来源。"""
            with lock:
                visited.append(release['release'])
            return {'release': release['release']}, 0.01

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, redirect_stderr(output):
            result = self.run_verification(Path(folder), worker, workers=4,
                sources=self.history(latest), contracts=contracts)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        complete = next(event for event in events if event['event'] == 'flower2api-database-complete')
        return sorted(visited, key=int), result, complete

    def test_unchanged_contracts_verify_latest_four(self) -> None:
        """两库合同与最新发行一致时只演练最近4个，证据与事件同步记录。:return: None。"""
        contracts = {'bench': 'same-bench', 'gateway': 'same-gateway'}
        visited, result, complete = self.run_policy(contracts, contracts)
        self.assertEqual(visited, ['0', '1', '2', '3'])
        self.assertEqual([source['release'] for source in result['sources']], ['0', '1', '2', '3'])
        self.assertEqual(set(result), {'schema_version', 'revision', 'images', 'target_contracts', 'sources'})
        self.assertEqual((complete['source_policy'], complete['sources']), ('contracts_unchanged', 4))

    def test_any_changed_or_missing_contract_verifies_all_eight(self) -> None:
        """任一库合同变化或最新发行缺少合同时全量演练8个。:return: None。"""
        contracts = {'bench': 'same-bench', 'gateway': 'same-gateway'}
        for latest in ({'bench': 'same-bench', 'gateway': 'old-gateway'},
                {'bench': 'old-bench', 'gateway': 'same-gateway'}, None):
            with self.subTest(latest=latest):
                visited, result, complete = self.run_policy(latest, contracts)
                self.assertEqual(visited, list(map(str, range(8))))
                self.assertEqual(len(result['sources']), 8)
                self.assertEqual((complete['source_policy'], complete['sources']), ('full', 8))

    def test_fewer_unchanged_history_keeps_available_sources(self) -> None:
        """受信历史不足4个时合同一致也只演练实际存在的来源。:return: None。"""
        contracts = {'bench': 'same-bench', 'gateway': 'same-gateway'}
        sources = self.history(contracts)[:2]
        self.assertEqual(verifier._select_sources(sources, contracts), (sources, 'contracts_unchanged'))


if __name__ == '__main__':
    unittest.main()
