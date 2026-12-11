"""验证代理引用摘要、跨域去重及未知草稿保护。"""
import sqlite3
import unittest
from unittest.mock import Mock
from proxy_references import collect_references, connection_fingerprint, url_fingerprint


class ProxyReferenceTests(unittest.TestCase):
    """仅使用合成内存数据库与私有配置回执。"""

    def test_fingerprint_and_reference_completeness(self):
        """已绑定账号排除，未知草稿保留完整性失败。@return None。"""
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.execute('CREATE TABLE accounts(id INTEGER,name TEXT,enabled INTEGER,upstream_proxy_scheme TEXT,'
            'upstream_socks5_host TEXT,upstream_socks5_port INTEGER,upstream_socks5_user TEXT,'
            'upstream_socks5_pass TEXT,deleted_at TEXT,cc2api_account_id INTEGER)')
        db.executemany('INSERT INTO accounts VALUES(?,?,?,?,?,?,?,?,NULL,?)', [
            (1, '独立任务', 1, 'http', 'proxy.test', 8080, 'user', 'secret', None),
            (2, '已绑定', 1, 'http', 'proxy.test', 8080, 'user', 'secret', 7)])
        # 工厂返回可关闭包装，保持本测试共享内存库。
        wrapper = Mock(wraps=db)
        wrapper.close = Mock()
        drafts = Mock()
        drafts.rows.return_value = [{'environment_id': 'draft', 'name': '未提交'}]
        drafts.account.side_effect = ValueError('准备中')
        result = collect_references(lambda: wrapper, drafts)
        self.assertFalse(result['complete'])
        self.assertEqual([value['id'] for value in result['references']], ['1'])
        self.assertNotIn('secret', str(result))
        account = dict(db.execute('SELECT * FROM accounts WHERE id=1').fetchone())
        self.assertEqual(len(connection_fingerprint(account)), 64)
        account['upstream_socks5_host'] = ''
        self.assertIsNone(connection_fingerprint(account))
        self.assertTrue(collect_references(lambda: wrapper, None)['complete'])

    def test_url_fingerprint_matches_connection_fingerprint_and_collects_node_references(self):
        """url_fingerprint 与分列摘要完全一致，节点引用正常聚合且故障 fail-closed。@return None。"""
        cases = [
            (
                'http://user%40a:p%3As@Proxy.TEST:8080',
                {'upstream_proxy_scheme': 'http', 'upstream_socks5_host': 'proxy.test', 'upstream_socks5_port': 8080,
                 'upstream_socks5_user': 'user@a', 'upstream_socks5_pass': 'p:s'},
            ),
            (
                'socks5h://u:secret@[2001:db8::01]:1080',
                {'upstream_proxy_scheme': 'socks5h', 'upstream_socks5_host': '2001:db8::1', 'upstream_socks5_port': 1080,
                 'upstream_socks5_user': 'u', 'upstream_socks5_pass': 'secret'},
            ),
            (
                'socks5://127.0.0.1:1080',
                {'upstream_proxy_scheme': 'socks5', 'upstream_socks5_host': '127.0.0.1', 'upstream_socks5_port': 1080,
                 'upstream_socks5_user': '', 'upstream_socks5_pass': ''},
            ),
        ]
        for url, fields in cases:
            with self.subTest(url=url):
                self.assertEqual(connection_fingerprint(fields), url_fingerprint(url))
        self.assertIsNone(url_fingerprint(''))

        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.execute('CREATE TABLE accounts(id INTEGER,name TEXT,enabled INTEGER,upstream_proxy_scheme TEXT,'
            'upstream_socks5_host TEXT,upstream_socks5_port INTEGER,upstream_socks5_user TEXT,'
            'upstream_socks5_pass TEXT,deleted_at TEXT,cc2api_account_id INTEGER)')
        wrapper = Mock(wraps=db)
        wrapper.close = Mock()

        fp_active = url_fingerprint('http://u:secret-node@proxy.test:8080')
        fp_disabled = url_fingerprint('socks5://127.0.0.1:1080')
        cluster = Mock()
        cluster.list_node_proxies.return_value = ([
            {'node_id': 2, 'node_key': 'a' * 32, 'name': '节点A', 'enabled': True,
             'connection': 'http://u:secret-node@proxy.test:8080', 'fingerprint': fp_active},
            {'node_id': 3, 'node_key': 'b' * 32, 'name': '节点B', 'enabled': False,
             'connection': 'socks5://127.0.0.1:1080', 'fingerprint': fp_disabled},
            {'node_id': 4, 'node_key': 'c' * 32, 'name': '直连节点', 'enabled': True,
             'connection': '', 'fingerprint': None},
        ], True)
        result = collect_references(lambda: wrapper, None, cluster_service=cluster)
        self.assertTrue(result['complete'])
        self.assertEqual([
            {'kind': 'node', 'id': '2', 'name': '节点A', 'fingerprint': fp_active, 'status': 'active', 'in_flight': None},
            {'kind': 'node', 'id': '3', 'name': '节点B', 'fingerprint': fp_disabled, 'status': 'disabled', 'in_flight': None},
        ], result['references'])
        self.assertNotIn('secret-node', str(result))

        cluster.list_node_proxies.return_value = ([], False)
        self.assertFalse(collect_references(lambda: wrapper, None, cluster_service=cluster)['complete'])
        cluster.list_node_proxies.side_effect = OSError('读取损坏')
        self.assertFalse(collect_references(lambda: wrapper, None, cluster_service=cluster)['complete'])
