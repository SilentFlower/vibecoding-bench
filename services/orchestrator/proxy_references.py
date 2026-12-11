"""代理目录的只读引用投影，凭据仅参与内部摘要匹配。"""
import hashlib
import ipaddress
import json
from urllib.parse import unquote, urlsplit


def connection_fingerprint(account: dict) -> str | None:
    """规范化分列连接并生成与网关相同的摘要。

    :param account: 任务账号或草稿私有连接字段
    :return: SHA256；直连返回 None
    """
    host = str(account.get('upstream_socks5_host') or '').strip().strip('[]')
    if not host:
        return None
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        host = host.encode('idna').decode('ascii').lower()
    protocol = account.get('upstream_proxy_scheme') or 'socks5'
    if protocol not in ('http', 'socks5', 'socks5h'):
        raise ValueError('代理类型无效')
    port = int(account.get('upstream_socks5_port') or (80 if protocol == 'http' else 1080))
    if not 1 <= port <= 65535:
        raise ValueError('代理端口无效')
    fields = [protocol, host, port, account.get('upstream_socks5_user') or '', account.get('upstream_socks5_pass') or '']
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def url_fingerprint(url: str) -> str | None:
    """规范化代理连接 URL 并生成与分列连接完全一致的 SHA256 摘要。

    :param url: 代理连接 URL；空字符串或 None 表示直连。
    :return: SHA256 摘要；直连返回 None。
    """
    if not url:
        return None
    if not isinstance(url, str) or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        raise ValueError('代理连接无效')
    if '?' in url or '#' in url:
        raise ValueError('代理连接无效')
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'socks5', 'socks5h') or not parsed.hostname or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('代理连接无效')
    port = parsed.port or (80 if parsed.scheme == 'http' else 1080)
    return connection_fingerprint({
        'upstream_proxy_scheme': parsed.scheme,
        'upstream_socks5_host': parsed.hostname,
        'upstream_socks5_port': port,
        'upstream_socks5_user': unquote(parsed.username or ''),
        'upstream_socks5_pass': unquote(parsed.password or ''),
    })


def collect_references(database, drafts, cluster_service=None) -> dict:
    """一次读取账号、草稿及节点私有连接，任何未知状态保留保护。

    :param database: 数据库连接工厂
    :param drafts: 草稿存储；独立旧部署可为空
    :param cluster_service: 节点管理服务；未启用集群时可为空
    :return: 内部引用及完整性标志，禁止向浏览器转发摘要
    """
    connection = database()
    try:
        # 已绑定任务由网关权威配置计数，避免同一个账号重复显示。
        rows = connection.execute('SELECT id,name,enabled,upstream_proxy_scheme,upstream_socks5_host,'
            'upstream_socks5_port,upstream_socks5_user,upstream_socks5_pass FROM accounts '
            'WHERE deleted_at IS NULL AND cc2api_account_id IS NULL').fetchall()
    finally:
        connection.close()
    result, complete = [], True
    for raw in rows:
        account = dict(raw)
        try:
            fingerprint = connection_fingerprint(account)
            if fingerprint:
                result.append({'kind': 'task', 'id': str(account['id']), 'name': account['name'],
                    'fingerprint': fingerprint, 'status': 'active' if account['enabled'] else 'disabled', 'in_flight': None})
        except (ValueError, TypeError, UnicodeError):
            complete = False
    if drafts:
        for row in drafts.rows():
            try:
                drafts.record(row)
                fingerprint = connection_fingerprint(drafts.account(row))
                if fingerprint:
                    result.append({'kind': 'draft', 'id': row['environment_id'], 'name': row['name'],
                        'fingerprint': fingerprint, 'status': 'draft', 'in_flight': None})
            except (ValueError, KeyError, TypeError, OSError):
                complete = False
    if cluster_service is not None:
        try:
            node_items, nodes_complete = cluster_service.list_node_proxies()
        except (ValueError, KeyError, TypeError, OSError, UnicodeError):
            complete = False
        else:
            if not nodes_complete:
                complete = False
            for item in node_items:
                try:
                    fingerprint = item.get('fingerprint')
                    if fingerprint is None and item.get('connection'):
                        fingerprint = url_fingerprint(item['connection'])
                    if fingerprint:
                        result.append({'kind': 'node', 'id': str(item['node_id']), 'name': item['name'],
                            'fingerprint': fingerprint, 'status': 'active' if item['enabled'] else 'disabled', 'in_flight': None})
                except (ValueError, KeyError, TypeError, OSError, UnicodeError):
                    complete = False
    return {'references': result, 'complete': complete}
