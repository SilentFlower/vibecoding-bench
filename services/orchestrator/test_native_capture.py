"""组装快照只读访问与账号隔离回归。"""
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from native_capture import CaptureExpired, MAX_CAPTURE_BYTES, RETENTION_MS, cleanup_captures, read_capture
from unittest.mock import patch


class NativeCaptureTests(unittest.TestCase):
    """用合成快照验证归属、链接和读取边界。"""

    def test_tui_provider_capture_excludes_unobserved_tls(self):
        """回环请求按账号读取；将该阶段伪记为实际 TLS 的文件拒绝显示。@return 无。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / 'flows/api/cc-prepared'
            folder.mkdir(parents=True)
            attempt = str(uuid.uuid4())
            now = int(time.time() * 1000)
            stage = {'stage': 'tui_provider_request', 'status': 'complete', 'source': 'tui_sender_http',
                     'representation': 'http_request_to_local_provider'}
            item = {'schema_version': 1, 'stage': stage['stage'], 'account_id': 3, 'attempt_id': attempt,
                    'captured_at_ms': now, 'body': '{}', 'headers': [], 'body_truncated': False,
                    'headers_truncated': False, 'original_body_bytes': 2, 'original_body_sha256': '0'*64,
                    'ingress': {'status':'complete','body':'{}','headers':[],'captured_at_ms':now,
                                'body_truncated':False,'headers_truncated':False,'original_body_bytes':2,
                                'original_body_sha256':'0'*64},
                    'stages': [{'stage':'ingress','status':'complete','source':'gateway_http_ingress',
                                'representation':'http_logical_bytes'}, stage,
                               {'stage':'wire_final','status':'unavailable','source':'unavailable',
                                'representation':'unavailable'}]}
            path = folder / (attempt + '.json')
            for representation in ('http_request_to_local_provider', 'request_to_account_sender',
                                   'http_request_written_to_loopback_provider', 'request_to_interactive_cli'):
                stage['representation'] = representation
                path.write_text(json.dumps(item))
                self.assertEqual(read_capture(root, 3, attempt), item)
            stage['representation'] = 'http_request_to_local_provider'
            for target in ('request_to_account_sender', 'http_request_written_to_loopback_provider'):
                stage['submission_format'] = target
                path.write_text(json.dumps(item))
                self.assertEqual(read_capture(root, 3, attempt), item)
            stage['submission_format'] = 'native_tls_uprobe'
            path.write_text(json.dumps(item))
            with self.assertRaises(ValueError):
                read_capture(root, 3, attempt)
            del stage['submission_format']
            with self.assertRaises(ValueError):
                read_capture(root, 4, attempt)
            for key, value in [('source', 'native_tls_uprobe'), ('status','complete')]:
                with self.subTest(key=key):
                    changed = json.loads(json.dumps(item))
                    changed['stages'][-1][key] = value
                    path.write_text(json.dumps(changed))
                    with self.assertRaises(ValueError):
                        read_capture(root, 3, attempt)

            wire = {'source':'tui_sender_tls', 'representation':'http_entity_from_tls_accepted_write',
                    'status':'complete', 'request_id':attempt, 'binding_generation':1, 'complete':True,
                    'flushed':None, 'reason':None, 'headers':[], 'body':'{}', 'body_truncated':False,
                    'headers_truncated':False, 'observed_body_bytes':2, 'body_sha256':'1'*64,
                    'observed_http_bytes':100, 'http_sha256':'2'*64,
                    'original_body_bytes':2, 'original_body_sha256':'1'*64}
            item['wire_final'] = wire
            item['stages'][-1] = {key:wire[key] for key in ('source','representation','status')}
            item['stages'][-1]['stage'] = 'wire_final'
            stage['representation'] = 'request_to_account_sender'
            path.write_text(json.dumps(item))
            self.assertEqual(read_capture(root, 3, attempt), item)
            for field, key, bad in ((stage, 'representation', 'http_request_written_to_loopback_provider'),
                                    (stage, 'representation', 'http_request_to_local_provider'),
                                    (wire, 'request_id', str(uuid.uuid4())),
                                    (wire, 'source', 'native_tls_uprobe'),
                                    (wire, 'binding_generation', 0)):
                with self.subTest(key=key, bad=bad):
                    field[key], saved = bad, field[key]
                    path.write_text(json.dumps(item))
                    with self.assertRaises(ValueError):
                        read_capture(root, 3, attempt)
                    field[key] = saved

    def test_tui_ingress_requires_own_attempt_and_unsupported_wire(self):
        """V2 入口文件仅含网关阶段，拒绝跨账号读取或伪造 TLS。@return 无。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / 'flows/api/cc-prepared'
            folder.mkdir(parents=True)
            attempt = str(uuid.uuid4())
            now = int(time.time() * 1000)
            item = {'schema_version': 1, 'stage': 'tui_ingress', 'account_id': 7, 'attempt_id': attempt,
                    'captured_at_ms': now, 'headers': [], 'body': '', 'original_body_bytes': None,
                    'original_body_sha256': None, 'ingress': {'status': 'complete', 'headers': [], 'body': '{}',
                    'body_truncated': False, 'headers_truncated': False, 'captured_at_ms': now,
                    'original_body_bytes': 2, 'original_body_sha256': '0' * 64},
                    'header_policy': {'source': 'gateway_header_policy', 'status': 'complete', 'decisions': []},
                    'stages': [{'stage': 'ingress', 'source': 'gateway_http_ingress', 'representation': 'http_logical_bytes', 'status': 'complete'},
                               {'stage': 'header_policy', 'source': 'gateway_header_policy', 'representation': 'json', 'status': 'complete'},
                               {'stage': 'wire_final', 'source': 'unavailable', 'representation': 'unavailable', 'status': 'unsupported'}]}
            path = folder / (attempt + '.json')
            path.write_text(json.dumps(item))
            self.assertEqual(read_capture(root, 7, attempt), item)
            with self.assertRaises(ValueError):
                read_capture(root, 8, attempt)
            for field in ({'wire_final': {}}, {'body': 'forged'}, {'stage': 'cc_prepared'}):
                path.write_text(json.dumps({**item, **field}))
                with self.assertRaises(ValueError):
                    read_capture(root, 7, attempt)

    def test_protected_rejected_capture_is_readable_and_expires(self):
        """拒绝证据沿原归属与七天期限读取，后台清理识别独立文件名。@return None。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            capture_id, now = str(uuid.uuid4()), int(time.time() * 1000)
            path = directory / (capture_id + '.rejected.json')
            value = {'schema_version': 1, 'stage': 'ingress_rejected', 'account_id': 7,
                'attempt_id': capture_id, 'captured_at_ms': now, 'headers': [], 'body': '',
                'original_body_bytes': None, 'original_body_sha256': None}
            path.write_text(json.dumps(value))
            self.assertEqual(read_capture(root, 7, capture_id, now_ms=now), value)
            with self.assertRaises(ValueError):
                read_capture(root, 8, capture_id, now_ms=now)
            with self.assertRaises(CaptureExpired):
                read_capture(root, 7, capture_id, now_ms=now + RETENTION_MS + 1)
            self.assertTrue(path.exists())
            self.assertEqual(sum(row['deleted'] for row in cleanup_captures(root, 7,
                now_ms=now + RETENTION_MS + 1)), 1)
            self.assertFalse(path.exists())
            path.symlink_to(root / 'outside')
            with self.assertRaises(OSError):
                read_capture(root, 7, capture_id)

    def test_rejected_ingress_is_readable_and_cannot_claim_outbound_evidence(self):
        """拒绝快照保持账号归属，并拒绝伪造的组装和TLS正文。@return None。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            capture_id = str(uuid.uuid4())
            path = directory / (capture_id + '.json')
            value = {'schema_version': 1, 'stage': 'ingress_rejected', 'account_id': 7,
                'attempt_id': capture_id, 'captured_at_ms': int(time.time()*1000), 'headers': [], 'body': '',
                'original_body_bytes': None, 'original_body_sha256': None,
                'stages': [{'stage': 'cc_prepared', 'source': 'unavailable', 'representation': 'unavailable', 'status': 'unavailable'}]}
            path.write_text(json.dumps(value))
            self.assertEqual(read_capture(root, 7, capture_id), value)
            with self.assertRaises(ValueError):
                read_capture(root, 8, capture_id)
            for key, bad in [('body', '{}'), ('headers', [['x-test', 'untrusted']]),
                    ('original_body_bytes', 2), ('wire_final', {}),
                    ('stages', [{'stage': 'cc_prepared', 'source': 'native', 'representation': 'json', 'status': 'complete'}])]:
                path.write_text(json.dumps({**value, key: bad}))
                with self.assertRaises(ValueError):
                    read_capture(root, 7, capture_id)

    def test_read_only_capture_and_account_ownership(self):
        """重复读取保持文件内容和修改时间，错账号明确拒绝。@return None。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            attempt = str(uuid.uuid4())
            path = directory / (attempt + '.json')
            value = {'schema_version': 1, 'stage': 'cc_prepared', 'account_id': 7, 'attempt_id': attempt,
                'captured_at_ms': int(time.time() * 1000), 'headers': [['x-custom', 'first'], ['x-custom', 'second']], 'body': '{}'}
            path.write_text(json.dumps(value))
            modified = path.stat().st_mtime_ns
            self.assertEqual(read_capture(root, 7, attempt), value)
            self.assertEqual(path.stat().st_mtime_ns, modified)
            with self.assertRaises(ValueError):
                read_capture(root, 8, attempt)
            with self.assertRaises(ValueError):
                read_capture(root, 7, '../credentials')
            with self.assertRaises(FileNotFoundError):
                read_capture(root, 7, str(uuid.uuid4()))
            path.unlink()
            path.symlink_to(root / 'secret')
            with self.assertRaises(OSError):
                read_capture(root, 7, attempt)
            path.unlink()
            with path.open('wb') as source:
                source.truncate(MAX_CAPTURE_BYTES + 1)
            with self.assertRaises(ValueError):
                read_capture(root, 7, attempt)

    def test_optional_stages_are_bounded_and_old_snapshots_remain_readable(self):
        """新增阶段只接纳定义过的有界明细，历史缺字段保持可读。@return None。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            attempt, now = str(uuid.uuid4()), int(time.time()*1000)
            path = directory / (attempt+'.json')
            base = {'schema_version':1,'stage':'cc_prepared','account_id':7,'attempt_id':attempt,
                'captured_at_ms':now,'body':'{}','headers':[]}
            value = {**base,'header_policy':{'source':'native_header_policy','status':'complete','observed_count':1,
                'stored_count':1,'decisions':[{'name':'x-unregistered','action':'drop','reason':'未登记到协议白名单'}]},
                'body_changes':{'source':'observed_diff','status':'complete','items':[{'path':'/settings','action':'removed','reason':'本机配置'}]},
                'ingress':{'status':'complete','body':'{}','headers':[['x-unregistered','synthetic']],
                    'captured_at_ms':now,'body_truncated':False,'headers_truncated':False,
                    'original_body_bytes':2,'original_body_sha256':'a'*64},
                'stages':[{'stage':'wire_final','source':'unavailable','representation':'unavailable','status':'unavailable'}]}
            path.write_text(json.dumps(value))
            self.assertEqual(read_capture(root,7,attempt,now_ms=now),value)
            for field, invalid in [
                    ('header_policy',{**value['header_policy'],'stored_count':2}),
                    ('header_policy',{**value['header_policy'],'decisions':[{'name':'x','action':'unknown','reason':'bad'}]}),
                    ('body_changes',{**value['body_changes'],'items':[{'path':'x'*2049,'action':'removed','reason':'bad'}]}),
                    ('ingress',{**value['ingress'],'headers':[['x',7]]}),
                    ('ingress',{**value['ingress'],'original_body_sha256':'bad'}),
                    ('stages',value['stages']*2)]:
                with self.subTest(field=field):
                    path.write_text(json.dumps({**value,field:invalid}))
                    with self.assertRaises(ValueError):read_capture(root,7,attempt,now_ms=now)
            path.write_text(json.dumps(base))
            self.assertEqual(read_capture(root,7,attempt,now_ms=now),base)

    def test_tls_final_contract_and_unknown_ranges(self):
        """最终来源与空范围经过真实读取器，损坏归属及伪完整摘要被拒绝。@return None。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            attempt, now = str(uuid.uuid4()), int(time.time()*1000)
            path = directory / (attempt+'.json')
            wire = {'source':'native_tls_uprobe','representation':'http_entity_from_tls_accepted_write',
                'status':'complete','complete':True,'flushed':None,'headers':[['Authorization','[REDACTED]']],
                'body':'{}','body_truncated':False,'headers_truncated':False,'observed_body_bytes':2,
                'body_sha256':'a'*64,'original_body_bytes':2,'original_body_sha256':'a'*64,'request_id':attempt,'reason':None}
            base = {'schema_version':1,'stage':'cc_prepared','account_id':7,'attempt_id':attempt,
                'captured_at_ms':now,'body':'{}','headers':[],'wire_final':wire}
            path.write_text(json.dumps(base))
            self.assertEqual(read_capture(root,7,attempt)['wire_final'],wire)
            for delta in ({'source':'native_cc_prepared'},{'request_id':str(uuid.uuid4())},
                    {'complete':False},{'flushed':True},{'body_sha256':None},
                    {'body':'x'*(2*1024*1024)}):
                path.write_text(json.dumps({**base,'wire_final':{**wire,**delta}}))
                with self.assertRaises(ValueError):read_capture(root,7,attempt)
            partial = {**wire,'status':'incomplete','complete':False,'reason':'EVENT_LOSS',
                'observed_body_bytes':None,'body_sha256':None,'original_body_bytes':None,'original_body_sha256':None}
            path.write_text(json.dumps({**base,'wire_final':partial}))
            self.assertIsNone(read_capture(root,7,attempt)['wire_final']['body_sha256'])

    def test_seven_day_boundary_and_safe_background_cleanup(self):
        """边界保留、过期读取明确、仅删除归属正确的普通快照。@return None。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            now = int(time.time() * 1000)
            paths = []
            for captured, account in [(now - RETENTION_MS - 1, 7), (now - RETENTION_MS, 7),
                    (now - RETENTION_MS - 1, 8), (now + 600_000, 7)]:
                attempt = str(uuid.uuid4())
                path = directory / (attempt + '.json')
                path.write_text(json.dumps({'schema_version': 1, 'stage': 'cc_prepared', 'account_id': account,
                    'attempt_id': attempt, 'captured_at_ms': captured, 'body': '{}'}))
                paths.append(path)
            with self.assertRaises(CaptureExpired):
                read_capture(root, 7, paths[0].stem, now_ms=now)
            self.assertTrue(paths[0].exists(), '只读过期判断保持磁盘内容')
            self.assertEqual(read_capture(root, 7, paths[1].stem, now_ms=now)['captured_at_ms'], now - RETENTION_MS)
            link = directory / (str(uuid.uuid4()) + '.json')
            link.symlink_to(paths[0])
            broken = directory / (str(uuid.uuid4()) + '.json')
            broken.write_text('{')
            temporary_file = directory / '正在写入.tmp'
            temporary_file.write_text('保留')
            results = list(cleanup_captures(root, 7, now_ms=now))
            self.assertEqual(sum(item['deleted'] for item in results), 1)
            self.assertGreaterEqual(sum(item['failed'] for item in results), 4)
            self.assertFalse(paths[0].exists())
            self.assertTrue(all(path.exists() for path in paths[1:]))
            self.assertTrue(link.is_symlink())
            self.assertTrue(temporary_file.exists())
            directory.rename(directory.with_name('original'))
            directory.symlink_to(directory.with_name('original'), target_is_directory=True)
            with self.assertRaises(OSError):
                list(cleanup_captures(root, 7, now_ms=now))

    def test_replaced_file_and_stopping_keep_new_content(self):
        """读取后原子替换及停止期间保留文件。@return None。"""
        import native_capture
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'flows/api/cc-prepared'
            directory.mkdir(parents=True)
            attempt = str(uuid.uuid4())
            path = directory / (attempt + '.json')
            value = {'schema_version': 1, 'stage': 'cc_prepared', 'account_id': 7, 'attempt_id': attempt,
                'captured_at_ms': int(time.time() * 1000) - RETENTION_MS - 1000}
            path.write_text(json.dumps(value))
            reader = native_capture._read

            def replace(*args):
                """在旧快照读取后发布新文件。@return 原读取结果。"""
                result = reader(*args)
                pending = directory / 'new.tmp'
                pending.write_text(json.dumps({**value, 'captured_at_ms': int(time.time() * 1000)}))
                pending.replace(path)
                return result

            with patch('native_capture._read', side_effect=replace):
                self.assertEqual(sum(item['deleted'] for item in cleanup_captures(root, 7)), 0)
            self.assertTrue(path.exists())
            path.write_text(json.dumps(value))
            self.assertEqual(sum(item['deleted'] for item in cleanup_captures(root, 7, stopping=lambda: True)), 0)
