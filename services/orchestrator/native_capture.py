"""读取账号私有目录中的 CC 组装后快照。"""
import json
import os
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

from runtime_files import directory_fd

MAX_CAPTURE_BYTES = 6 * 1024 * 1024
RETENTION_MS = 7 * 24 * 60 * 60 * 1000


class CaptureExpired(ValueError):
    """已确认归属的快照超过保留期。"""


def _validate_stage_details(value: dict) -> None:
    """校验新增的可选阶段合同；历史缺字段继续可读。"""
    policy_source = 'gateway_header_policy' if value.get('stage') == 'tui_ingress' else 'native_header_policy'
    statuses = {'complete', 'truncated', 'unavailable', 'failed', 'incomplete'}
    for name, collection, limit, actions in [
            ('header_policy', 'decisions', 1024, {'keep', 'drop', 'runtime', 'context'}),
            ('body_changes', 'items', 128, {'added', 'removed', 'changed'}),
            ('final_body_changes', 'items', 128, {'added', 'removed', 'changed'}),
            ('final_header_changes', 'items', 128, {'added', 'removed', 'changed'})]:
        if name not in value:
            continue
        detail = value[name]
        if (not isinstance(detail, dict) or detail.get('status') not in statuses
                or detail.get('source') != (policy_source if name == 'header_policy' else 'observed_diff')
                or not isinstance(detail.get(collection), list) or len(detail[collection]) > limit):
            raise ValueError('采集阶段明细类型或数量无效')
        if 'note' in detail and (not isinstance(detail['note'], str) or len(detail['note']) > 1024):
            raise ValueError('采集阶段说明无效')
        for item in detail[collection]:
            key = 'name' if name in {'header_policy', 'final_header_changes'} else 'path'
            if (not isinstance(item, dict) or item.get('action') not in actions
                    or any(not isinstance(item.get(field), str) for field in (key, 'reason'))
                    or len(item['reason'].encode()) > 8192
                    or len(item[key].encode()) > (128*1024 if key == 'name' else 2048)):
                raise ValueError('采集处理项字段无效')
        if name == 'header_policy':
            if sum(len(json.dumps(item, ensure_ascii=False, separators=(',', ':')).encode()) for item in detail[collection]) > 128*1024:
                raise ValueError('头部处理明细超出预算')
            for key in ('observed_count', 'stored_count'):
                if key in detail and (type(detail[key]) is not int or detail[key] < len(detail[collection])):
                    raise ValueError('头部处理明细计数无效')
            if 'stored_count' in detail and detail['stored_count'] != len(detail[collection]):
                raise ValueError('头部处理实际保存数量不符')
    if 'ingress' in value:
        preview = value['ingress']
        if (not isinstance(preview, dict) or preview.get('status') not in statuses
                or not isinstance(preview.get('body'), str) or len(preview['body'].encode()) > 1024*1024
                or not isinstance(preview.get('headers'), list) or len(preview['headers']) > 4096
                or type(preview.get('body_truncated')) is not bool or type(preview.get('headers_truncated')) is not bool
                or type(preview.get('captured_at_ms')) is not int or preview['captured_at_ms'] <= 0
                or preview['captured_at_ms'] > value['captured_at_ms'] + 300_000
                or type(preview.get('original_body_bytes')) is not int or preview['original_body_bytes'] < 0
                or not isinstance(preview.get('original_body_sha256'), str)
                or len(preview['original_body_sha256']) != 64
                or any(c not in '0123456789abcdefABCDEF' for c in preview['original_body_sha256'])):
            raise ValueError('入口预览字段无效')
        for pair in preview['headers']:
            if not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(item, str) for item in pair):
                raise ValueError('入口请求头明细无效')
        if (sum(len(part.encode()) for pair in preview['headers'] for part in pair) > 128*1024
                or not isinstance(value.get('body'), str)
                or len(value['body'].encode()) + len(preview['body'].encode()) > 2*1024*1024):
            raise ValueError('多阶段预览超出共同预算')
    if 'wire_final' in value:
        wire = value['wire_final']
        wire_source = 'tui_sender_tls' if value['stage'] == 'tui_provider_request' else 'native_tls_uprobe'
        if (not isinstance(wire, dict) or wire.get('source') != wire_source
                or wire.get('representation') != 'http_entity_from_tls_accepted_write'
                or wire.get('status') not in {'complete', 'incomplete', 'unavailable'}
                or type(wire.get('complete')) is not bool or wire['complete'] != (wire['status'] == 'complete')
                or 'flushed' not in wire or wire['flushed'] is not None
                or not isinstance(value.get('body'), str)
                or not isinstance(wire.get('body'), str) or len(wire['body'].encode()) > 2*1024*1024
                or type(wire.get('body_truncated')) is not bool or type(wire.get('headers_truncated')) is not bool
                or not isinstance(wire.get('headers'), list) or len(wire['headers']) > 4096):
            raise ValueError('原生TLS证据类型无效')
        for pair in wire['headers']:
            if not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(part, str) for part in pair):
                raise ValueError('原生TLS头部类型无效')
        if (sum(len(part.encode()) for pair in wire['headers'] for part in pair) > 128*1024
                or sum(len(preview.get('body', '').encode()) for preview in
                       (value, value.get('ingress', {}), wire)) > 2*1024*1024):
            raise ValueError('原生TLS多阶段预览超出预算')
        size, digest = wire.get('observed_body_bytes'), wire.get('body_sha256')
        if wire['complete']:
            if (type(size) is not int or size < 0 or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in '0123456789abcdef' for char in digest)):
                raise ValueError('完整原生TLS证据范围无效')
        elif size is not None or digest is not None:
            raise ValueError('缺口原生TLS证据包含伪完整摘要')
        if 'observed_http_bytes' in wire or 'http_sha256' in wire:
            digest = wire.get('http_sha256')
            if (not wire['complete'] or type(wire.get('observed_http_bytes')) is not int
                    or wire['observed_http_bytes'] < size or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in '0123456789abcdef' for char in digest)):
                raise ValueError('原生TLS整体HTTP摘要无效')
            digest = wire.get('body_sha256')
        if (wire.get('original_body_bytes') != size or wire.get('original_body_sha256') != digest
                or wire.get('request_id', value['attempt_id']) != value['attempt_id']
                or wire.get('reason') is not None and (not isinstance(wire['reason'], str) or len(wire['reason']) > 128)):
            raise ValueError('原生TLS证据归属无效')
        for key in ('worker_id', 'capture_id', 'connection_id'):
            if key in wire and (not isinstance(wire[key], str) or len(wire[key]) > 128):
                raise ValueError('原生TLS连接归属无效')
        for key in ('worker_pid', 'accepted_write_count', 'binding_generation', 'captured_at_ms'):
            if key in wire and (type(wire[key]) is not int or wire[key] < 0):
                raise ValueError('原生TLS观测元数据无效')
    if 'stages' in value:
        stages = value['stages']
        if not isinstance(stages, list) or len(stages) > 4:
            raise ValueError('阶段状态数量无效')
        names = set()
        for stage in stages:
            if (not isinstance(stage, dict) or stage.get('stage') not in {'ingress', 'header_policy', 'cc_prepared', 'tui_provider_request', 'wire_final'}
                    or stage['stage'] in names or (stage.get('status') not in statuses and not (
                        value.get('stage') == 'tui_ingress' and stage['stage'] == 'wire_final' and stage.get('status') == 'unsupported'))
                    or any(not isinstance(stage.get(key), str) or len(stage[key]) > 512 for key in ('source', 'representation'))):
                raise ValueError('阶段状态字段无效')
            names.add(stage['stage'])
            if 'note' in stage and (not isinstance(stage['note'], str) or len(stage['note']) > 1024):
                raise ValueError('阶段状态说明无效')


def _read(directory: int, account_id: int, attempt_id: str, now_ms: int) -> tuple[dict, os.stat_result]:
    try:
        descriptor = os.open(attempt_id + '.rejected.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        descriptor = os.open(attempt_id + '.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, 'rb') as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_CAPTURE_BYTES:
            raise ValueError('采集文件类型或大小无效')
        data = source.read(MAX_CAPTURE_BYTES + 1)
    if len(data) > MAX_CAPTURE_BYTES:
        raise ValueError('采集文件超出读取上限')
    value = json.loads(data)
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int or value.get('schema_version') != 1
            or type(value.get('account_id')) is not int or value.get('account_id') != account_id or value.get('attempt_id') != attempt_id
            or value.get('stage') not in {'cc_prepared', 'ingress_rejected', 'tui_provider_request', 'tui_ingress'}):
        raise ValueError('采集文件归属或阶段无效')
    if value['stage'] == 'tui_ingress':
        stages = value.get('stages')
        if (not isinstance(stages, list) or any(not isinstance(stage, dict) for stage in stages)
                or [stage.get('stage') for stage in stages] != ['ingress', 'header_policy', 'wire_final']
                or not isinstance(value.get('ingress'), dict) or not isinstance(value.get('header_policy'), dict)
                or stages[0].get('source') != 'gateway_http_ingress' or stages[0].get('status') != value['ingress'].get('status')
                or stages[1].get('source') != 'gateway_header_policy' or stages[1].get('status') != value['header_policy'].get('status')
                or stages[2].get('status') != 'unsupported' or stages[2].get('source') != 'unavailable'
                or stages[2].get('representation') != 'unavailable' or 'wire_final' in value
                or value.get('headers') != [] or value.get('body') != '' or value.get('original_body_bytes') is not None
                or value.get('original_body_sha256') is not None or 'body_changes' in value):
            raise ValueError('V2 网关入口与处理记录阶段无效')
    if value['stage'] == 'tui_provider_request':
        stages = value.get('stages')
        if not isinstance(stages, list) or any(not isinstance(stage, dict) for stage in stages):
            raise ValueError('V2 提供方采集缺少阶段')
        by_name = {stage.get('stage'): stage for stage in stages}
        provider = by_name.get('tui_provider_request', {})
        wire = by_name.get('wire_final', {})
        pairs = value.get('headers')
        digest = value.get('original_body_sha256')
        if (not isinstance(value.get('ingress'), dict) or not isinstance(value.get('body'), str)
                or type(value.get('original_body_bytes')) is not int or value['original_body_bytes'] < 0
                or not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)
                or type(value.get('headers_truncated')) is not bool or type(value.get('body_truncated')) is not bool
                or not isinstance(pairs, list) or len(pairs) > 4096
                or any(not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(x, str) for x in pair)
                       for pair in pairs) or sum(len(x.encode()) for pair in pairs for x in pair) > 128*1024
                or set(by_name) != {'ingress', 'tui_provider_request', 'wire_final'}
                or provider.get('source') != 'tui_sender_http'
                or provider.get('representation') not in {'http_request_to_local_provider',
                    'request_to_account_sender', 'http_request_written_to_loopback_provider', 'request_to_interactive_cli', 'request_from_interactive_cli'}
                or provider.get('status') not in {'complete', 'truncated'}):
            raise ValueError('V2 回环采集来源或 TLS 阶段无效')
        if 'submission_format' in provider and (provider['representation'] != 'http_request_to_local_provider'
                or provider['submission_format'] not in ('request_to_account_sender', 'http_request_written_to_loopback_provider')):
            raise ValueError('V2 提交去向与兼容格式不匹配')
        if 'wire_final' in value:
            detail = value['wire_final']
            if (provider['representation'] != 'request_to_account_sender' or not isinstance(detail, dict)
                    or detail.get('request_id') != attempt_id or wire.get('source') != 'tui_sender_tls'
                    or type(detail.get('binding_generation')) is not int or detail['binding_generation'] <= 0
                    or detail.get('complete') and ('http_sha256' not in detail or 'observed_http_bytes' not in detail)
                    or wire.get('representation') != 'http_entity_from_tls_accepted_write'
                    or wire.get('status') != ('truncated' if detail.get('complete') and
                        (detail.get('headers_truncated') or detail.get('body_truncated')) else detail.get('status'))):
                raise ValueError('V2 写出证据归属或阶段无效')
        elif wire.get('status') != 'unavailable' or wire.get('source') != 'unavailable':
            raise ValueError('V2 缺少对应的 TLS 证据')
    if value['stage'] == 'ingress_rejected':
        # 拒绝证据只允许入口原文；空的组装预览不能被当作实际出站内容。
        stages = value.get('stages', [])
        if (value.get('body') != '' or value.get('headers') != [] or 'wire_final' in value
                or value.get('original_body_bytes') is not None or value.get('original_body_sha256') is not None
                or any(stage.get('status') != 'unavailable' for stage in stages
                       if isinstance(stage, dict) and stage.get('stage') in {'cc_prepared', 'wire_final'})):
            raise ValueError('拒绝采集包含无效的出站证据')
    captured = value.get('captured_at_ms')
    if type(captured) is not int or captured <= 0 or captured > now_ms + 300_000:
        raise ValueError('采集文件时间无效')
    _validate_stage_details(value)
    return value, metadata


def read_capture(root: Path, account_id: int, attempt_id: str, *, now_ms: int | None = None) -> dict:
    """只读打开归属匹配的快照，拒绝链接、路径穿越及超限文件。

    :param root: 从已绑定环境解析的账号根目录。
    :param account_id: 网关账号 ID。
    :param attempt_id: 诊断尝试的标准 UUID。
    :param now_ms: 可注入的 UTC 毫秒，省略时取当前时间。
    :return: 组装快照；缺失抛出 FileNotFoundError，损坏抛出 ValueError。
    """
    if str(uuid.UUID(attempt_id)) != attempt_id:
        raise ValueError('尝试标识格式无效')
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    directory = directory_fd(root / 'flows/api/cc-prepared')
    try:
        value, _ = _read(directory, account_id, attempt_id, now_ms)
    finally:
        os.close(directory)
    if value['captured_at_ms'] < now_ms - RETENTION_MS:
        raise CaptureExpired('采集文件已超过七天保留期')
    return value


def cleanup_captures(root: Path, account_id: int, *, now_ms: int | None = None,
        stopping: Callable[[], bool] = lambda: False) -> Iterator[dict[str, int]]:
    """逐文件返回清理计数，调用者按预算暂停并继续迭代。

    :param root: 持久环境根目录。
    :param account_id: 当前唯一网关账号归属。
    :param now_ms: 可注入的 UTC 毫秒，默认逐文件读取当前时间。
    :param stopping: 服务停止标记，删除前再次核对。
    :return: 每个目录项的扫描、删除和失败计数；生成器关闭时释放目录。
    """
    directory = directory_fd(root / 'flows/api/cc-prepared')
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                result = {'scanned': 1, 'deleted': 0, 'failed': 0}
                try:
                    attempt_id = entry.name.removesuffix('.json').removesuffix('.rejected')
                    if not entry.name.endswith('.json') or str(uuid.UUID(attempt_id)) != attempt_id:
                        yield result
                        continue
                    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
                    value, original = _read(directory, account_id, attempt_id, current_ms)
                    if value['captured_at_ms'] < current_ms - RETENTION_MS and not stopping():
                        current = os.stat(entry.name, dir_fd=directory, follow_symlinks=False)
                        # 原子重命名可能在读取后发布另一文件，旧身份不能授权删除新文件。
                        identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
                        if stat.S_ISREG(current.st_mode) and identity(current) == identity(original):
                            os.unlink(entry.name, dir_fd=directory)
                            result['deleted'] = 1
                except FileNotFoundError:
                    pass
                except (ValueError, OSError):
                    result['failed'] = 1
                yield result
    finally:
        os.close(directory)
