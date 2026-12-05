"""验证连续恢复的持久提交权、并发和迟到终态。"""

from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest import TestCase

from tui_input_policy import InputRejection
from tui_reconnect import ReceiptCheckpoints


class RecoveryAttemptTests(TestCase):
    """使用真实 SQLite 连接核对每次恢复尝试的单次提交。"""

    def checkpoints(self, folder):
        """创建并登记待恢复的工具回执。@param folder 私有目录。@return 账本、身份及修订。"""
        checkpoints = ReceiptCheckpoints(folder)
        self.addCleanup(checkpoints.close)
        key = (12, 'a' * 32, 2, 'principal', 'session', 'child')
        revision = checkpoints.offer(key, 'native-session', 'history',
            [{'id':'toolu_completed', 'name':'Bash', 'type':'tool_use', 'input':{'command':'合成工具'}}], 3600)
        self.assertTrue(checkpoints.submit(key, revision, 'request', False))
        checkpoints.new_tool(key, revision)
        self.assertTrue(checkpoints.mark_interrupted_tool(key, revision, 'request', 128000))
        return checkpoints, key, revision

    def test_two_failed_generations_allow_another_serial_recovery(self):
        """恢复再次确认失败后可接续，原提交事实仍保留。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            for attempt in ('first', 'second'):
                self.assertTrue(checkpoints.submit(key, revision, 'request', False,
                    recovery_preflight=True, attempt_id=attempt))
                self.assertTrue(checkpoints.submit(key, revision, 'request', True, attempt_id=attempt))
                self.assertFalse(checkpoints.submit(key, revision, 'request', True, attempt_id=attempt))
                with self.assertRaisesRegex(InputRejection, 'recovery_used'):
                    checkpoints.find(key)
                self.assertTrue(checkpoints.finish_recovery(key, revision, attempt, 'request', retryable=True))
                self.assertTrue(checkpoints.recovery_available(key, revision))
                self.assertEqual(checkpoints.consumed_recovery(key, revision), ('request', 128000))
            self.assertTrue(checkpoints.submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id='third'))
            self.assertTrue(checkpoints.submit(key, revision, 'request', True, attempt_id='third'))
            self.assertTrue(checkpoints.finish_recovery(key, revision, 'third', 'request', completed=True))
            self.assertFalse(checkpoints.recovery_available(key, revision))
            self.assertFalse(checkpoints.recovery_can_fork(key, revision))
            self.assertEqual(checkpoints.db.execute('SELECT state FROM receipt_recovery_attempts ORDER BY attempt').fetchall(),
                             [('failed',), ('failed',), ('complete',)])

    def test_independent_connections_compete_for_one_preparation(self):
        """并发恢复通过条件更新取得唯一提交权。@return 无。"""
        with TemporaryDirectory() as folder, ThreadPoolExecutor(2) as pool:
            first, key, revision = self.checkpoints(folder)
            second = ReceiptCheckpoints(folder)
            self.addCleanup(second.close)
            second._connect()
            results = list(pool.map(lambda pair: pair[0].submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id=pair[1]), ((first, 'one'), (second, 'two'))))
            self.assertEqual(sum(results), 1)
            self.assertEqual(first.db.execute('SELECT COUNT(*) FROM receipt_recovery_attempts').fetchone()[0], 1)

    def test_unsubmitted_preparation_returns_original_state(self):
        """模型尚未提交时取消，仅归还该次准备。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            self.assertTrue(checkpoints.submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id='cancelled'))
            self.assertTrue(checkpoints.finish_recovery(key, revision, 'cancelled', 'request', unsubmitted=True))
            self.assertIsNone(checkpoints.consumed_recovery(key, revision))
            self.assertIsNotNone(checkpoints.find(key))
            self.assertTrue(checkpoints.submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id='next'))

    def test_unknown_submission_stays_owned_after_reopening(self):
        """提交状态未知的尝试跨重启保留防重。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            self.assertTrue(checkpoints.submit(key, revision, 'request', True, attempt_id='unknown'))
            self.assertTrue(checkpoints.finish_recovery(key, revision, 'unknown', 'request'))
            checkpoints.close()
            reopened = ReceiptCheckpoints(folder)
            self.addCleanup(reopened.close)
            self.assertFalse(reopened.recovery_available(key, revision))
            self.assertTrue(reopened.recovery_can_fork(key, revision))
            self.assertFalse(reopened.submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id='duplicate'))
            reopened.offer(key, 'next-session', 'next-history', [{'id': 'new-tool'}], 3600)
            self.assertFalse(reopened.recovery_can_fork(key, revision))

    def test_known_failure_survives_reopening_and_late_old_result(self):
        """失败可恢复，旧终态保持原尝试归属。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            self.assertTrue(checkpoints.submit(key, revision, 'request', True, attempt_id='old'))
            self.assertTrue(checkpoints.finish_recovery(key, revision, 'old', 'request', retryable=True))
            checkpoints.close()
            reopened = ReceiptCheckpoints(folder)
            self.addCleanup(reopened.close)
            self.assertTrue(reopened.recovery_available(key, revision))
            self.assertTrue(reopened.submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id='current'))
            self.assertFalse(reopened.finish_recovery(key, revision, 'old', 'request', completed=True))
            self.assertTrue(reopened.submit(key, revision, 'request', True, attempt_id='current'))

    def test_delivered_tool_allows_independent_history_without_reusing_recovery(self):
        """新工具已交付后中断，独立历史与两代工具归属分离。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            self.assertTrue(checkpoints.submit(key, revision, 'request', True, attempt_id='once'))
            self.assertFalse(checkpoints.recovery_can_fork(key, revision))
            self.assertTrue(checkpoints.finish_recovery(key, revision, 'once', 'request',
                                                       retryable=True, tool_delivered=True))
            self.assertFalse(checkpoints.recovery_available(key, revision))
            self.assertFalse(checkpoints.submit(key, revision, 'request', False,
                                                recovery_preflight=True, attempt_id='duplicate'))
            current = checkpoints.offer(key, 'next-session', 'next-history', [{'id': 'new-tool'}], 3600)
            checkpoints.close()
            reopened = ReceiptCheckpoints(folder)
            self.addCleanup(reopened.close)
            self.assertTrue(reopened.recovery_can_fork(key, revision))
            self.assertEqual(reopened.consumed_recovery(key, revision), ('request', 128000))
            self.assertEqual(reopened.find(key)[4], current)
            self.assertEqual(reopened.db.execute('SELECT state FROM receipt_recovery_attempts').fetchall(),
                             [('tool_delivered',)])

    def test_wrong_owner_and_old_revision_keep_current_tool_group(self):
        """错误归属无法改变当前工具组或其他尝试。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            self.assertTrue(checkpoints.submit(key, revision, 'request', True, attempt_id='old'))
            self.assertFalse(checkpoints.finish_recovery((*key[:-1], 'other'), revision, 'old', 'request', retryable=True))
            current = checkpoints.offer(key, 'next-session', 'next-history', [{'id':'new-tool'}], 3600)
            self.assertTrue(checkpoints.finish_recovery(key, revision, 'old', 'request', retryable=True))
            self.assertEqual(checkpoints.find(key)[4], current)
            self.assertFalse(checkpoints.recovery_available(key, revision))

    def test_legacy_consumed_record_remains_unknown_and_open_record_still_recovers(self):
        """旧库省略尝试字段时保留原提交事实，未消费组继续走既有入口。@return 无。"""
        with TemporaryDirectory() as folder:
            checkpoints, key, revision = self.checkpoints(folder)
            self.assertTrue(checkpoints.submit(key, revision, 'request', True))
            checkpoints.db.execute('DELETE FROM receipt_recovery_attempts')
            checkpoints.db.commit()
            checkpoints.close()
            reopened = ReceiptCheckpoints(folder)
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.consumed_recovery(key, revision), ('request', 128000))
            self.assertFalse(reopened.recovery_available(key, revision))
            self.assertFalse(reopened.submit(key, revision, 'request', False,
                recovery_preflight=True, attempt_id='new'))
            current = reopened.offer(key, 'next-session', 'next-history', [{'id':'next-tool'}], 3600)
            self.assertTrue(reopened.submit(key, current, 'next-request', True, attempt_id='next'))
