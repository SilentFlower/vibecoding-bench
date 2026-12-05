"""核对资源优化前后的正文、历史归属及原子写入边界。"""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from runtime_files import atomic_text
from tui_direct import DirectModel
from tui_messages import history_and_prefix_digest, history_digest
from tui_session import SessionDriver, _Actor, _Reserved


class ResourceEfficiencyTests(TestCase):
    """覆盖合法大输入、Unicode、旧内部调用及终态消费者的兼容。"""

    def test_history_digest_matches_existing_canonical_bytes_and_keeps_input(self):
        """大消息保持旧规范化摘要，嵌套缓存标记和扩展字段参与归属。@return 无。"""
        for size in (0, 1, 9, 257):
            with self.subTest(size=size):
                messages = [{
                    "role": "user" if index % 2 else "assistant",
                    "extension": {"values": [None, True, -0.0, 1e-7, 1e30, 9007199254740993]},
                    "content": [{"type": "text", "text": "中文😀\n\\\"" * 1024,
                                 "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                                {"type": "tool_result", "tool_use_id": "tool-" + str(index),
                                 "content": [{"type": "text", "text": "工具回执",
                                              "cache_control": {"type": "ephemeral"}}]}],
                } for index in range(size)]
                original = json.dumps(messages, ensure_ascii=False)
                canonical = [{**row, "content": [
                    {key: value for key, value in block.items() if key != "cache_control"}
                    for block in row["content"]
                ]} for row in messages]
                expected = sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                                             allow_nan=False, separators=(",", ":")).encode()).hexdigest()
                self.assertEqual(history_digest(messages), expected)
                self.assertEqual(json.dumps(messages, ensure_ascii=False), original)
        self.assertEqual(history_digest([{"role": "user", "content": "中文😀"}]),
                         history_digest([{"role": "user", "content": [{"type": "text", "text": "中文😀"}]}]))

    def test_short_batches_and_receipt_prefix_write_canonical_bytes(self):
        """对照普通、批次边界与混合历史原字节，并核对同一遍计算的前缀。@return 无。"""
        short_text = "消息😀\n\\\"" * 9
        history = [
            {"role": "user", "content": short_text} if index % 2 else
            {"role": "assistant", "content": [{"type": "text", "text": short_text + str(index)}]}
            for index in range(128)
        ]
        history.insert(32, {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tool-mixed",
                 "content": [{"type": "image",
                              "source": {"type": "base64", "media_type": "image/png", "data": "aGVsbG8="},
                              "cache_control": {"type": "ephemeral"}}]},
                {"type": "text", "text": "长\x00😀\n" * 10000, "cache_control": {"type": "ephemeral"}},
            ],
            "extension": {"float": 1e30, "negative_zero": -0.0, "escaped": "\t\""},
        })
        canonical = []
        for row in history:
            blocks = row["content"]
            if isinstance(blocks, str):
                blocks = [{"type": "text", "text": blocks}]
            canonical.append({**row, "content": [
                {key: value for key, value in block.items() if key != "cache_control"} for block in blocks
            ]})

        def encode(rows):
            return json.dumps(rows, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()

        original = encode(history)
        recorded = Mock(wraps=sha256(b"["))
        with patch("tui_messages.hashlib.sha256", return_value=recorded):
            actual = history_digest(history)
        actual_bytes = b"[" + b"".join(bytes(call.args[0]) for call in recorded.update.call_args_list)
        self.assertEqual(actual_bytes, encode(canonical))
        self.assertEqual(actual, sha256(actual_bytes).hexdigest())
        for end in (0, 1, 31, 32, 33, 34, 64, -1, len(history), len(history) + 1):
            with self.subTest(end=end):
                self.assertEqual(history_and_prefix_digest(history, end),
                                 (actual, sha256(encode(canonical[:end])).hexdigest()))
        self.assertEqual(encode(history), original)

    def test_preencoded_replies_keep_legacy_objects_and_unicode_chunk_positions(self):
        """HTTP 路径复用编码，旧对象调用和大回执的字符位置保持原协议。@return 无。"""
        actor = SimpleNamespace(changed=Condition(), outgoing_replies={})
        small = {"pending": "原轮😀", "extension": [None, False, 1]}
        self.assertIs(_Actor.chunk_reply(actor, small), small)
        self.assertEqual(json.loads(_Actor.chunk_reply(actor, small, encoded=True)), small)
        large = {"text": "中文😀" * (256 * 1024)}
        first = json.loads(_Actor.chunk_reply(actor, large, encoded=True))
        full = actor.outgoing_replies[first["reply"]]
        self.assertEqual(first["next"], 256 * 1024)
        self.assertEqual(first["part"], full[:first["next"]])
        self.assertEqual(json.loads(first["part"] + full[first["next"]:]), large)

    def test_streamed_atomic_text_preserves_old_file_and_removes_partial_output(self):
        """历史生成中途失败保留旧档案，成功片段按 UTF-8 原样原子发布。@return 无。"""
        def failed():
            yield "已生成的片段😀\n"
            raise ValueError("合成生成失败")

        with TemporaryDirectory() as folder:
            path = Path(folder) / "history.jsonl"
            atomic_text(path, "原档案\n")
            with self.assertRaisesRegex(ValueError, "合成生成失败"):
                atomic_text(path, failed())
            self.assertEqual(path.read_text(), "原档案\n")
            self.assertEqual(list(Path(folder).iterdir()), [path])
            atomic_text(path, iter(("中文😀\n", "第二行\n")))
            self.assertEqual(path.read_bytes(), "中文😀\n第二行\n".encode())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                atomic_text(path, iter(("新档案",)), replace=False)
            self.assertEqual(path.read_text(), "中文😀\n第二行\n")

    def test_completed_handle_releases_projection_after_usage_and_keeps_tool_state(self):
        """终帧消费后释放本轮正文，原工具状态与后续请求的投影分别保留。@return 无。"""
        actor = SimpleNamespace(changed=Condition(), claim=None, expected=[{"id": "tool-original"}],
                                handed_back=False, classifier=False, dead=Event(), retired=Event(), worker=object())
        direct = actor.direct = DirectModel(actor)
        handle = _Reserved.__new__(_Reserved)
        handle.kind = "continuation"
        handle.actor, handle.completed, handle.sent = actor, True, True
        handle.raw, handle.account_token, handle.reservation = b"large-original-body", "token", {}
        actor.claim = handle
        direct.projection = SimpleNamespace(handle=handle)
        direct.repair_input = b"large-repair-copy"
        _Reserved.close(handle)
        self.assertIsNone(handle.raw)
        self.assertIsNone(direct.projection)
        self.assertIsNone(direct.repair_input)
        self.assertEqual(actor.expected, [{"id": "tool-original"}])
        self.assertFalse(actor.dead.is_set())
        newer = direct.projection = SimpleNamespace(handle=object())
        direct.release_completed(handle)
        self.assertIs(direct.projection, newer)

    def test_failure_cleanup_waits_for_consumer_and_interrupted_tool_receipt(self):
        """错误消费与进程退场两种顺序均先保存工具恢复证明，再释放原正文。@return 无。"""
        for order in ('consumer-first', 'retirement-first'):
            with self.subTest(order=order):
                driver = SimpleNamespace(managed_oauth=True, direct_mode=True, lock=Condition(),
                                         sessions={}, background_agents={}, checkpoints=Mock())
                actor = _Actor(driver, (1, 'env', 1, 2, 'session'), {}, {}, '合成问题', Mock())
                driver.sessions[actor.identity] = actor
                actor.worker = object()
                actor.dead.set()
                actor.step = SimpleNamespace(claimed=True, partial_client_tool=True, source_cut=True)
                actor.continuation_retry = ('revision', 'request', 128, 'reservation')
                handle = _Reserved.__new__(_Reserved)
                handle.actor, handle.completed, handle.sent = actor, False, True
                handle.raw, handle.reservation = b'original-interrupted-body', {}
                actor.claim = handle
                actor.direct.projection = SimpleNamespace(handle=handle)

                def checkpoint(*args):
                    self.assertIs(actor.direct.projection.handle, handle)
                    self.assertEqual(handle.raw, b'original-interrupted-body')
                    return True

                driver.checkpoints.mark_interrupted_tool.side_effect = checkpoint
                if order == 'consumer-first':
                    _Reserved.close(handle)
                    self.assertIsNotNone(actor.direct.projection)
                    SessionDriver._retire(driver, actor)
                else:
                    SessionDriver._retire(driver, actor)
                    self.assertIsNotNone(actor.direct.projection)
                    _Reserved.close(handle)
                driver.checkpoints.mark_interrupted_tool.assert_called_once()
                self.assertTrue(actor.retired.is_set())
                self.assertIsNone(actor.direct.projection)
                self.assertIsNone(handle.raw)
