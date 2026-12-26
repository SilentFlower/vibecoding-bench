"""受管 CLI 的单轮许可、账号代理隧道和有来源的增量投影。"""

import asyncio
from contextlib import ExitStack, suppress
from email.message import Message
from hashlib import sha256
import hmac
from http.client import HTTPException, parse_headers
import json
import os
from pathlib import Path
import re
from subprocess import PIPE, TimeoutExpired, run
from tempfile import TemporaryDirectory
from secrets import token_urlsafe
import sys
from threading import Event
from time import monotonic, sleep, time_ns
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from passthrough import ProxyConfig, RelayError, open_upstream, relay_streams
from tui_message_json import ModelError
from tui_messages import BODY_LIMIT, OUTBOUND_BODY_LIMIT, ModelResponseError, encode, same_json_value, passive_quota_headers
from tui_workspace_launch import HistoryReplay, _owned_dir, _owned_file, _project_history_dir


MODEL_HOST = 'api.anthropic.com'
# 2027-01-05 起经代理的订阅会话会将部分模型请求发往 /v1/messages/ 尾斜杠前缀；仅放行精确白名单。
MODEL_PATHS = (
    f'https://{MODEL_HOST}/v1/messages',
    f'https://{MODEL_HOST}/v1/messages?beta=true',
    f'https://{MODEL_HOST}/v1/messages/',
    f'https://{MODEL_HOST}/v1/messages/?beta=true',
)
POLICY_PATH = '/api/claude_code/policy_limits'
STARTUP_READS = {'/policy-limits': POLICY_PATH, '/oauth-profile': '/api/oauth/profile',
                 '/managed-settings': '/api/claude_code/settings'}
_HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
                'te', 'trailer', 'transfer-encoding', 'upgrade'}
_PRELOAD_CLI_VERSIONS = frozenset({'2.1.293'})
_NON_MESSAGES_USAGE_KEYS = ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens', 'model')
_OTLP_CACHE_LIMIT = 64
_OTLP_WAIT_SECONDS = 0.35
_SAFEGUARD_RESULTS_MAX_ITEMS = 32
_SAFEGUARD_RESULTS_MAX_BYTES = 256 * 1024
_REQUEST_ID_PATTERN = re.compile(r'req_[A-Za-z0-9]{1,124}')
_API_ERROR_PREFIX = re.compile(r'^API Error:\s*(\d{3})\s+')
_POLICY_CODES = frozenset({
    'content_policy', 'content_filter', 'content_filter_refusal', 'cyber_policy',
    'moderation_blocked', 'safety_violation', 'usage_policy', 'reasoning_extraction',
})
_TEXT_POLICY_PATTERNS = (
    ('reasoning_extraction', re.compile(r'reasoning_extraction', re.IGNORECASE)),
    ('cyber_policy', re.compile(r'cyber_policy', re.IGNORECASE)),
    ('moderation_blocked', re.compile(r'moderation_blocked', re.IGNORECASE)),
    ('safety_violation', re.compile(r'safety_violation|safety violation', re.IGNORECASE)),
    ('content_filter_refusal', re.compile(r'content_filter_refusal', re.IGNORECASE)),
    ('content_filter', re.compile(r'content_filter', re.IGNORECASE)),
    ('usage_policy', re.compile(r'usage_policy|usage policy|legal/aup|violate our usage', re.IGNORECASE)),
    ('content_policy', re.compile(r'content_policy|content filtering policy|content policy|safeguards flagged', re.IGNORECASE)),
)
_ERROR_REASON_PATTERNS = (
    ('signature', re.compile(
        r'(?:invalid|missing|required|incorrect|mismatch)[^\n]{0,48}signature|signature[^\n]{0,32}(?:invalid|required|mismatch)',
        re.IGNORECASE)),
    ('tool_pair', re.compile(
        r'tool_use[^\n]{0,128}(?:without|followed by|match)[^\n]{0,64}tool_result|unexpected .*tool_use_id|tool_result[^\n]{0,96}(?:correspond|match|without)[^\n]{0,48}tool_use',
        re.IGNORECASE)),
    ('context_length', re.compile(
        r'context (?:window|length).*(?:exceed|too (?:large|long))|(?:prompt|input) is too long|exceeds? the context window',
        re.IGNORECASE)),
    ('token_limit', re.compile(r'max_tokens[^\n]{0,64}(?:greater|less|least|most|exceed|must|range)', re.IGNORECASE)),
    ('schema', re.compile(r'(?:invalid|malformed) (?:json|schema)|(?:input_schema|schema) (?:is invalid|must)', re.IGNORECASE)),
    ('required', re.compile(r'field (?:is )?required|missing required (?:field|parameter)', re.IGNORECASE)),
)
_ERROR_FIELD_PATTERN = re.compile(
    r'^(?:messages|tools|system|tool_choice|thinking|output_config|max_tokens|model|metadata|temperature|cache_control)'
    r'(?:\.(?:[0-9]{1,7}|content|tool_use_id|input_schema|type|name|signature)|\[[0-9]{1,7}\])*(?=\s*:)'
)
_VALID_ERROR_FIELD = re.compile(
    r'(?:messages|tools|system|tool_choice|thinking|output_config|max_tokens|model|metadata|temperature|cache_control)'
    r'(?:\.(?:[0-9]{1,7}|content|tool_use_id|input_schema|type|name|signature)|\[[0-9]{1,7}\])*'
)


_ERROR_TYPES = {
    'invalid_request_error': '上游拒绝了请求参数', 'authentication_error': '上游认证失败',
    'permission_error': '上游拒绝访问', 'not_found_error': '上游资源不存在',
    'request_too_large': '请求超过上游大小限制', 'rate_limit_error': '上游请求受到限流',
    'overloaded_error': '上游服务过载', 'billing_error': '上游报告计费错误',
    'timeout_error': '上游处理超时', 'gateway_timeout': '上游网关超时',
    'api_error': '上游服务返回错误',
}

_ERROR_REASONS = {
    'signature': '内容块签名校验失败', 'tool_pair': '工具调用与工具结果不匹配',
    'context_length': '输入超过模型上下文长度', 'token_limit': 'max_tokens 超出允许范围',
    'schema': 'JSON 或 schema 格式无效', 'required': '缺少必填字段',
}


class DirectRejected(ValueError):
    """迟到或重复的许可不改变已经认领的模型结果。"""


def _normalize_turn_usage(usage):
    """将 2.1.354 原生 TurnUsage 的平铺 5m/1h 字段规范化为标准 Messages cache_creation。

    @param usage 原始 TurnUsage 字典或空值。
    @return 规范化后的用量字典，非法输入原样返回。
    """
    if not isinstance(usage, dict):
        return usage
    if not any(key in usage for key in _NON_MESSAGES_USAGE_KEYS):
        return usage
    normalized = {key: value for key, value in usage.items() if key not in _NON_MESSAGES_USAGE_KEYS}
    lifetimes = ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')
    if ('cache_creation' not in normalized and all(
            type(usage.get(k)) is int and 0 <= usage[k] <= (1 << 53) - 1 for k in lifetimes)
            and sum(usage[k] for k in lifetimes) == normalized.get('cache_creation_input_tokens')):
        normalized['cache_creation'] = {k: usage[k] for k in lifetimes}
    return normalized


def _parse_otlp_int(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _otlp_attributes(record):
    attrs = {}
    items = record.get('attributes')
    if not isinstance(items, list):
        return attrs
    for item in items:
        if not isinstance(item, dict):
            continue
        key, val = item.get('key'), item.get('value')
        if not isinstance(key, str) or not isinstance(val, dict):
            continue
        if 'stringValue' in val and isinstance(val['stringValue'], str):
            attrs[key] = val['stringValue']
        elif 'intValue' in val:
            parsed = _parse_otlp_int(val['intValue'])
            if parsed is not None:
                attrs[key] = parsed
        elif 'boolValue' in val and type(val['boolValue']) is bool:
            attrs[key] = val['boolValue']
    return attrs


def _parse_error_payload(text):
    """尝试从 CLI 渲染文本或纯错误消息中提取结构化错误字段。"""
    if not isinstance(text, str) or not text:
        return None
    stripped = _API_ERROR_PREFIX.sub('', text, count=1).strip()
    if stripped.startswith('{'):
        try:
            doc = json.loads(stripped)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            # 含拒答内容块的流信封不可当作普通签名错误修复。
            if (doc.get('stop_reason') == 'refusal'
                    or (isinstance(doc.get('delta'), dict) and doc['delta'].get('stop_reason') == 'refusal')
                    or (isinstance(doc.get('content_block'), dict) and doc['content_block'].get('type') == 'refusal')
                    or (isinstance(doc.get('content'), list)
                        and any(isinstance(b, dict) and b.get('type') == 'refusal' for b in doc['content']))):
                return {'refusal_envelope': True}
            err = doc.get('error') if doc.get('type') == 'error' else None
            if isinstance(err, dict):
                return {
                    'type': err.get('type') if isinstance(err.get('type'), str) else None,
                    'code': err.get('code') if isinstance(err.get('code'), str) else None,
                    'upstream_code': err.get('upstream_code') if isinstance(err.get('upstream_code'), str) else None,
                    'message': err.get('message') if isinstance(err.get('message'), str) else '',
                }
    return {'type': None, 'code': None, 'upstream_code': None, 'message': stripped}


def _classify_error_text(status, error_text=None, otlp_error=None):
    """将无 preload 场景采集到的错误文本映射为固定白名单分类，绝不透传自由原文。

    @param status HTTP 状态码。
    @param error_text session.append 捕获的渲染错误文本。
    @param otlp_error 本地 OTLP api_error 记录。
    @return 仅包含白名单键值的脱敏分类字典。
    """
    raw_text = error_text
    if not raw_text and isinstance(otlp_error, dict) and isinstance(otlp_error.get('error'), str):
        raw_text = otlp_error['error']
    parsed = _parse_error_payload(raw_text)
    default_type = {400: 'invalid_request_error', 403: 'permission_error'}.get(status, 'api_error')
    if not parsed or parsed.get('refusal_envelope'):
        return {'status': status, 'type': default_type}
    error_type = parsed.get('type')
    if error_type not in _ERROR_TYPES:
        error_type = default_type
    codes = (parsed.get('code'), parsed.get('upstream_code'), parsed.get('type'))
    if 'authentication_error' in codes:
        return {'status': status, 'type': 'authentication_error'}
    policy = next((code for code in codes if code in _POLICY_CODES), None)
    message = parsed.get('message') or ''
    if policy is None:
        policy = next((name for name, pattern in _TEXT_POLICY_PATTERNS if pattern.search(message)), None)
    if policy is not None:
        return {'status': status, 'type': error_type, 'policy': policy}
    reason = next((name for name, pattern in _ERROR_REASON_PATTERNS if pattern.search(message)), None)
    field_match = _ERROR_FIELD_PATTERN.match(message)
    field = field_match.group(0) if field_match else None
    return {'status': status, 'type': error_type, 'reason': reason, 'field': field}


def _signature_rejection_message(error_text, truncated, otlp_error):
    """按原生 Rust 网关同源规则严核完整未截断的 thinking 签名拒绝证据。"""
    candidates = []
    if isinstance(error_text, str) and not truncated and error_text.startswith('API Error: 400 '):
        candidates.append(error_text)
    if (isinstance(otlp_error, dict) and otlp_error.get('status_code') == 400
            and not otlp_error.get('truncated') and isinstance(otlp_error.get('error'), str)):
        candidates.append(otlp_error['error'])
    for raw in candidates:
        parsed = _parse_error_payload(raw)
        if not parsed or parsed.get('refusal_envelope'):
            continue
        if parsed.get('type') not in (None, 'invalid_request_error'):
            continue
        if any(code in _POLICY_CODES for code in (parsed.get('code'), parsed.get('upstream_code'))):
            continue
        message = parsed.get('message') or ''
        lower = message.lower()
        # 与 services/gateway/src/service/native_signature_repair.rs:148-150 严格同口径并排除拒答文本。
        if ('signature' in lower and ('thinking' in lower or 'thought_signature' in lower)
                and ('invalid' in lower or 'corrupt' in lower) and 'refusal' not in lower):
            return message
    return None


def _proxy(url):
    target = urlsplit(url)
    if (target.scheme not in ('http', 'socks5', 'socks5h') or not target.hostname or not target.port
            or target.path or target.query or target.fragment):
        raise ValueError('账号直发缺少原上游代理')
    return ProxyConfig(target.scheme, target.hostname, target.port, unquote(target.username or ''),
                       unquote(target.password or ''))


def _cli_peer(process, http):
    if http.client_address[0] != '127.0.0.1' or process is None:
        return False
    source = f'0100007F:{http.client_address[1]:04X}'
    destination = f'0100007F:{http.server.server_port:04X}'
    try:
        rows = (line.split() for line in Path('/proc/net/tcp').read_text().splitlines()[1:])
        matches = [row[9] for row in rows if row[1:4] == [source, destination, '01']]
        if len(matches) == 1:
            expected = Path(f'socket:[{matches[0]}]')
            for descriptor in Path(f'/proc/{process.pid}/fd').iterdir():
                with suppress(FileNotFoundError):
                    if descriptor.readlink() == expected:
                        return True
    except OSError:
        return False
    return False


async def _relay(http, proxy, observation=None):
    try:
        async with asyncio.timeout(10):
            upstream_reader, upstream_writer = await open_upstream(proxy, MODEL_HOST, 443)
    except (OSError, RelayError, asyncio.IncompleteReadError) as error:
        if observation is not None:
            observation.update(end='proxy_open_timeout' if isinstance(error, TimeoutError) else 'proxy_open_error',
                               ended_at_ms=time_ns() // 1_000_000)
        raise
    try:
        http.send_response_only(200)
        http.end_headers()
        reader, writer = await asyncio.open_connection(sock=http.connection)
        await relay_streams(reader, writer, upstream_reader, upstream_writer, idle_timeout=120, observation=observation)
    except OSError:
        if observation is not None and 'end' not in observation:
            observation.update(end='cli_open_error', ended_at_ms=time_ns() // 1_000_000)
        raise
    finally:
        upstream_writer.close()
        with suppress(OSError):
            await upstream_writer.wait_closed()


def _policy_response(proxy, headers, *, path=POLICY_PATH):
    """通过原账号代理读取固定组织策略，保留提供方响应。@param proxy 原账号代理。
    @param headers 官方 CLI 的原请求头。@param path 受管启动接口。@return 状态、响应头及原始正文。
    """
    if path not in STARTUP_READS.values():
        raise DirectRejected('目标不属于官方启动读取')
    # curl 已随账号镜像交付，支持原 HTTP/SOCKS 代理。敏感配置经 stdin 交付。
    options = [('url', f'https://{MODEL_HOST}{path}'), ('proxy', proxy),
               ('header', 'Connection: close'), ('header', 'Accept-Encoding: identity')]
    for name, value in headers:
        if name.lower() not in _HOP_HEADERS | {'host', 'content-length', 'accept-encoding',
                                              'x-flower-policy-bearer', 'x-flower-startup-permit'}:
            options.append(('header', name + ': ' + value))
    config = '\n'.join(name + ' = ' + json.dumps(value, ensure_ascii=False) for name, value in options)
    with TemporaryDirectory(prefix='tui-policy-') as directory:
        head, payload = Path(directory) / 'headers', Path(directory) / 'body'
        payload.touch(mode=0o600)
        response = run(['/usr/bin/curl', '--config', '-', '--silent', '--show-error', '--http1.1',
            '--noproxy', '', '--proto', '=https', '--max-time', '10', '--max-filesize', str(BODY_LIMIT),
            '--suppress-connect-headers', '--dump-header', str(head), '--output', str(payload),
            '--write-out', '%{http_code}'], input=config.encode(), stdout=PIPE, stderr=PIPE, timeout=10)
        if response.returncode:
            raise RelayError('官方组织策略查询连接失败')
        status = int(response.stdout)
        with head.open('rb') as source:
            while True:
                line = source.readline().split()
                if len(line) < 2:
                    raise RelayError('官方组织策略回复缺少 HTTP 状态')
                received = parse_headers(source)
                code = int(line[1])
                if not 100 <= code < 200:
                    if code != status:
                        raise RelayError('官方组织策略回复状态不一致')
                    break
        with payload.open('rb') as source:
            body = source.read(BODY_LIMIT + 1)
        if len(body) > BODY_LIMIT:
            raise DirectRejected('官方组织策略回复超过控制通道上限')
        return status, [(name.encode('ascii'), value.encode('latin1'))
                        for name, value in received.items()], body


def _frame(event):
    return b'event: ' + event['type'].encode('ascii') + b'\ndata: ' + encode(event) + b'\n\n'


def _audit(event, handle, **fields):
    reservation = handle.reservation
    record = {name: reservation[name] for name in ('account_id', 'environment_id', 'generation', 'reservation_id')}
    print(json.dumps({'event': event, **record, **fields}), file=sys.stderr, flush=True)


class DirectModel:
    """绑定一个原版进程及其独立受管回调密钥。"""

    def __init__(self, actor):
        """建立会话专属许可。@param actor 原生账号会话。@return 无。"""
        self.actor = actor
        cli_version = getattr(actor, 'cli_version', None)
        # 仅显式使用 2.1.354+ 无 preload 版本时关闭旁读；旧版本或未指明版本的测试替身沿用 preload 路径。
        self.uses_preload = cli_version is None or cli_version in _PRELOAD_CLI_VERSIONS
        self.bearer = token_urlsafe(32)
        self.startup_bearer = token_urlsafe(32)
        self.startup_proxy = None
        self.transport_bearer = token_urlsafe(32) if getattr(actor, 'cli_version', None) == '2.1.293' else None
        self.otlp_bearer = token_urlsafe(32) if not self.uses_preload else None
        self.authorized_turn = None
        self.started = Event()
        self.step = None
        self.ticket = None
        self.http_ok = False
        self.web_search_ticket = None
        self.web_search_reply = None
        self.context_ticket = self.empty_context = None
        self.safeguard_ticket = self.safeguard_results = None
        self.transcript = self.request_id = None
        self.transcript_offset = 0
        self.opening_path = None
        self.read_opening = False
        self.repair_input = None
        self.retry_attempt = None
        self.retry_history = self.history_text = self.original_rejection = None
        self.pending_error = None
        self.stream_interrupted_tool = None
        self.startup_tasks = set()
        self.startup_closing = False
        self._otlp_usage = {}
        self._otlp_errors = {}
        self._pty_thinking_step = None
        self._pty_thinking_closed = False
        self._pty_thinking_total = 0
        self._pty_thinking_emitted = 0
        self._pty_thinking_gen = 0
        self.tunnel_task = None
        self.tunnel_step = None
        self.projection = None
        self.proxy = None
        self.permit_step = None
        self.permit_parts = []
        self.permit_bytes = 0
        self.outgoing_replies = {}

    def observe_otlp_logs(self, data):
        """解析本会话回环 OTLP /v1/logs 载荷，按 request_id 索引模型用量与 400 诊断。

        @param data OTLP HTTP/JSON 日志正文。
        @return 空应答字典。
        """
        if self.uses_preload or not isinstance(data, dict):
            return {}
        usage_updates = []
        error_updates = []
        resource_logs = data.get('resourceLogs')
        if not isinstance(resource_logs, list):
            return {}
        for resource in resource_logs:
            scope_logs = resource.get('scopeLogs') if isinstance(resource, dict) else None
            if not isinstance(scope_logs, list):
                continue
            for scope in scope_logs:
                records = scope.get('logRecords') if isinstance(scope, dict) else None
                if not isinstance(records, list):
                    continue
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    attrs = _otlp_attributes(record)
                    event_name = attrs.get('event.name')
                    request_id = attrs.get('request_id')
                    if not isinstance(request_id, str) or not _REQUEST_ID_PATTERN.fullmatch(request_id):
                        continue
                    if event_name == 'api_request':
                        usage = self._otlp_record_usage(attrs)
                        if usage is not None:
                            usage_updates.append((request_id, usage))
                    elif event_name == 'api_error':
                        status_code = attrs.get('status_code')
                        error_text = attrs.get('error')
                        if type(status_code) is int and status_code in (400, 403) and isinstance(error_text, str):
                            error_updates.append((request_id, {
                                'status_code': status_code,
                                'error': error_text[:16384],
                                'truncated': len(error_text) > 16384,
                                'attempt': attrs.get('attempt') if type(attrs.get('attempt')) is int else None,
                            }))
        if not usage_updates and not error_updates:
            return {}
        with self.actor.changed:
            for request_id, usage in usage_updates:
                self._otlp_usage[request_id] = usage
                while len(self._otlp_usage) > _OTLP_CACHE_LIMIT:
                    self._otlp_usage.pop(next(iter(self._otlp_usage)))
            for request_id, error in error_updates:
                self._otlp_errors[request_id] = error
                while len(self._otlp_errors) > _OTLP_CACHE_LIMIT:
                    self._otlp_errors.pop(next(iter(self._otlp_errors)))
            self.actor.changed.notify_all()
        return {}

    @staticmethod
    def _otlp_record_usage(attrs):
        input_tokens = attrs.get('input_tokens')
        output_tokens = attrs.get('output_tokens')
        if (type(input_tokens) is not int or type(output_tokens) is not int
                or not 0 <= input_tokens <= (1 << 53) - 1 or not 0 <= output_tokens <= (1 << 53) - 1):
            return None
        usage = {'input_tokens': input_tokens, 'output_tokens': output_tokens}
        for source, target in (('cache_read_tokens', 'cache_read_input_tokens'),
                               ('cache_creation_tokens', 'cache_creation_input_tokens')):
            value = attrs.get(source)
            if type(value) is int and 0 <= value <= (1 << 53) - 1:
                usage[target] = value
        m5, h1 = attrs.get('cache_creation_5m_tokens'), attrs.get('cache_creation_1h_tokens')
        if (type(m5) is int and type(h1) is int and 0 <= m5 <= (1 << 53) - 1 and 0 <= h1 <= (1 << 53) - 1
                and m5 + h1 == usage.get('cache_creation_input_tokens')):
            usage['cache_creation'] = {'ephemeral_5m_input_tokens': m5, 'ephemeral_1h_input_tokens': h1}
        return usage

    def otlp_usage(self, request_id=None, *, wait_seconds=0.0):
        """按 request_id 读取本会话 OTLP 报告的精确 6 项 token 用量。

        @param request_id 可选请求 ID，默认取当前步 request_id。
        @param wait_seconds 可选最大等待秒数（用于 /end 或 /web-search-result 短等批量导出）。
        @return 规范化用量字典或空值。
        """
        if self.uses_preload:
            return None
        with self.actor.changed:
            rid = request_id or self.request_id
            if not rid:
                return None
            if rid not in self._otlp_usage and wait_seconds > 0:
                self.actor.changed.wait_for(lambda: rid in self._otlp_usage or self.actor.dead.is_set(), wait_seconds)
            record = self._otlp_usage.get(rid)
            return dict(record) if record is not None else None

    def _wait_otlp_error(self, request_id, *, wait_seconds=_OTLP_WAIT_SECONDS):
        if self.uses_preload or not request_id:
            return None
        with self.actor.changed:
            if request_id not in self._otlp_errors and wait_seconds > 0:
                self.actor.changed.wait_for(
                    lambda: request_id in self._otlp_errors or self.actor.dead.is_set(), wait_seconds
                )
            record = self._otlp_errors.get(request_id)
            return dict(record) if record is not None else None

    def bind_transcript(self, prepare, config, work, native_id):
        """绑定本进程实际使用的原生档案。@param prepare 原历史选择器。@param config 私有配置目录。
        @param work 已核验工作区。@param native_id 原绑定 UUID。@return 原选择器的启动结果。
        """
        selected = prepare(config, work, native_id)
        self.session_id = selected.native_id if isinstance(selected, HistoryReplay) else selected
        self.transcript = _project_history_dir(config, work) / (self.session_id + ".jsonl")
        return selected

    def _response_record(self, limit):
        if not self.read_opening or not self.request_id or self.actor.process is None or self.opening_path is None:
            return None
        try:
            with ExitStack() as stack:
                directory = _owned_dir(stack, self.opening_path.parent)
                with _owned_file(directory, self.opening_path.name) as source:
                    data = json.loads(source.read(limit + 1))
            if (data["pid"] == self.actor.process.pid and data["request"] == self.request_id
                    and isinstance(data["usage"], dict)):
                return data
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    @staticmethod
    def _record_usage(data):
        if not isinstance(data, dict) or not isinstance(data.get("usage"), dict):
            return None
        keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        usage = {key: data["usage"][key] for key in keys if key in data["usage"]}
        if ("input_tokens" not in usage or "output_tokens" not in usage
                or not all(type(n) is int and 0 <= n <= (1 << 53) - 1 for n in usage.values())):
            return None
        split = data["usage"].get("cache_creation")
        lifetimes = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
        if (isinstance(split, dict) and all(type(split.get(k)) is int and split[k] >= 0 for k in lifetimes)
                and sum(split[k] for k in lifetimes) == usage.get("cache_creation_input_tokens")):
            usage["cache_creation"] = {k: split[k] for k in lifetimes}
        return usage

    def opening_usage(self):
        """读取同一 CLI 本次 HTTPS 响应首帧的用量。@return 实测计数或空值。"""
        return self._record_usage(self._response_record(1024))

    def web_search_evidence(self):
        """取得当前原生 HTTPS 票据确认的搜索终态。@return 用量、服务器工具结果索引。"""
        data = self.web_search_reply
        return self._record_usage(data), data.get("search") if data is not None else None

    def _take_error_record(self, name, request_id):
        if not self.read_opening or not request_id or self.actor.process is None:
            return None
        try:
            with ExitStack() as stack:
                directory = _owned_dir(stack, self.opening_path.parent)
                with _owned_file(directory, name) as stream:
                    record = json.loads(stream.read(32769))
                os.unlink(name, dir_fd=directory)
            if record['pid'] == self.actor.process.pid and record['request'] == request_id:
                return record
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def _signature_error(self, request_id, quota_headers):
        record = self._take_error_record('flower-signature-error.json', request_id)
        if record and isinstance(record.get('error'), dict):
            return ModelResponseError(400, encode({'type': 'error', 'error': record['error'],
                'request_id': request_id}), source='managed_oauth_http', complete=True,
                quota_headers=quota_headers)
        return None

    @staticmethod
    def _error_from_summary(status, record, request_id, quota_headers):
        raw = b''
        if isinstance(record, dict) and record.get('status') == status:
            # 仅消费固定分类与结构位置。用户正文、工具参数及凭据可能出现在上游的自由文本里。
            error_type = record.get('type')
            if not isinstance(error_type, str) or error_type not in _ERROR_TYPES:
                error_type = 'api_error'
            reason = record.get('reason')
            message = _ERROR_REASONS.get(reason) if isinstance(reason, str) else None
            message = message or _ERROR_TYPES[error_type]
            field = record.get('field')
            if isinstance(field, str) and _VALID_ERROR_FIELD.fullmatch(field):
                message = f'{field}：{message}'
            error = {'type': error_type, 'message': message}
            policy = record.get('policy')
            if policy in _POLICY_CODES:
                error.update(code=policy, message='上游按内容政策拒绝了请求')
            raw = encode({'type': 'error', 'error': error})
        return ModelResponseError(status, raw, source='managed_oauth_http', upstream_request_id=request_id,
                                  quota_headers=quota_headers)

    def _model_error(self, status, request_id, quota_headers):
        record = self._take_error_record('flower-model-error.json', request_id)
        if record is None and not self.uses_preload and status in (400, 403) and request_id:
            otlp_error = self._otlp_errors.get(request_id)
            if otlp_error is not None and otlp_error.get('status_code') == status:
                record = _classify_error_text(status, None, otlp_error)
        return self._error_from_summary(status, record, request_id, quota_headers)

    @property
    def pty_thinking_generation(self):
        """当前步骤的 PTY 思考进度代际号，供监控线程在步骤切换时清空旧脏行。@return 非负整数代际号。"""
        return self._pty_thinking_gen

    def close_pty_thinking(self, step):
        """在进入正文、工具或终态后关闭当前步骤的 PTY 思考进度采纳窗口。

        @param step 当前原生模型步骤。
        @return 无。
        """
        if self.uses_preload:
            return
        with self.actor.changed:
            if step is self._pty_thinking_step:
                self._pty_thinking_closed = True

    def observe_pty_thinking_tokens(self, total, generation=None):
        """记录无 preload 受管 CLI 在 PTY spinner 行渲染的本步思考累计 token 数。

        仅在上游 200 SSE 已打开且尚未进入正文/工具/终态的流式步骤内单调更新累计值，
        不跨线程发送 SSE，避免与签名闭合或终态帧产生并发乱序。

        @param total PTY 虚拟屏解析出的思考阶段累计 token 数。
        @param generation 可选，监控线程在喂入本批字节前读取的步骤代际号，用于拦截跨步 TOCTOU 脏值。
        @return 无。
        """
        if self.uses_preload or type(total) is not int or not 0 < total < (1 << 53):
            return
        with self.actor.changed:
            step = self.step
            handle = getattr(self.actor, 'claim', None)
            if (step is None or step is not self._pty_thinking_step
                    or step is not self.actor.step
                    or (generation is not None and generation != self._pty_thinking_gen)
                    or self._pty_thinking_closed
                    or not self.http_ok or step.stopped
                    or not getattr(handle, 'stream', False)
                    or self.web_search_ticket is not None
                    or getattr(self.actor, 'web_search', None) is not None):
                return
            if total > self._pty_thinking_total:
                self._pty_thinking_total = total

    def thinking_progress(self, index, ordinal):
        """读取本次响应、同一块同一分片的上游进度。@return 供应商计数及可选显示方式。"""
        if not self.uses_preload:
            with self.actor.changed:
                if (self.step is None or self.step is not self._pty_thinking_step
                        or self._pty_thinking_closed
                        or not self.http_ok or self.step.stopped):
                    return None, None
                delta = self._pty_thinking_total - self._pty_thinking_emitted
                if delta <= 0:
                    return None, None
                # 外层 Claude Code 对每帧 thinking_delta.estimated_tokens 执行累加，
                # 而 PTY 展示的是累计总值，因此只交付正向差值以保持总计单调收敛。
                self._pty_thinking_emitted = self._pty_thinking_total
                return delta, None
        if not self.read_opening or not self.request_id or self.actor.process is None:
            return None, None
        try:
            with ExitStack() as stack:
                directory = _owned_dir(stack, self.opening_path.parent)
                with _owned_file(directory, 'flower-thinking-progress.json') as source:
                    data = json.loads(source.read(8193))
            if (data['pid'] != self.actor.process.pid or data['request'] != self.request_id
                    or data['index'] != index):
                return None, None
            display = data.get('display')
            for position, count in data['counts']:
                if position == ordinal and type(count) is int and 0 <= count < (1 << 53):
                    return count, display
            return None, display
        except (OSError, ValueError, KeyError, TypeError):
            return None, None

    def _cache_split(self, usage):
        path = self.transcript
        offset = self.transcript_offset
        tail = b""
        deadline = monotonic() + .5
        while True:
            try:
                with ExitStack() as stack:
                    directory = _owned_dir(stack, path.parent)
                    with _owned_file(directory, path.name) as source:
                        source.seek(offset)
                        fresh = source.read(BODY_LIMIT + 1 - len(tail))
                        offset += len(fresh)
                if len(tail) + len(fresh) > BODY_LIMIT:
                    return None
                *lines, tail = (tail + fresh).split(b"\n")
                for line in reversed(lines):
                    if self.request_id.encode() not in line:
                        continue
                    row = json.loads(line)
                    if (not isinstance(row, dict) or row.get("type") != "assistant" or row.get("isSidechain")
                            or row.get("sessionId") != self.session_id or row.get("requestId") != self.request_id):
                        continue
                    message = row.get("message")
                    actual = message.get("usage") if isinstance(message, dict) else None
                    split = actual.get("cache_creation") if isinstance(actual, dict) else None
                    if not isinstance(split, dict):
                        continue
                    keys = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
                    if (all(type(split.get(k)) is int and split[k] >= 0 for k in keys)
                            and sum(split[k] for k in keys) == actual.get("cache_creation_input_tokens")
                            == usage.get("cache_creation_input_tokens")):
                        return {k: split[k] for k in keys}
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError):
                return None
            if monotonic() >= deadline:
                return None
            sleep(.025)

    def _current(self, *, sending=False):
        actor = self.actor
        step, handle = actor.step, actor.claim
        if (step is None or step.native is None or handle is None or actor.dead.is_set()
                or not actor.oauth_file or not self.started.is_set()):
            raise DirectRejected('没有本代可发送的原生步骤')
        now = time_ns() // 1_000_000
        if sending and (not handle.account_token or not handle.expires_at or handle.expires_at <= now
                        or handle.reservation['deadline_unix_ms'] <= now):
            raise DirectRejected('本轮发送许可或账号凭据已过期')
        return step, handle

    def begin_web_search(self):
        """在真实 PTY 消费本轮标记后开放一次原版搜索。@return 核对过的工具调用参数。"""
        actor = self.actor
        step, handle = actor.step, actor.claim
        if (step is None or step.native is not None or handle is None or not handle.sent
                or actor.web_search is None or self.authorized_turn is not None):
            raise DirectRejected("缺少有效的 WebSearch 预留")
        step.native = (actor.control_id, 0)
        step.native_model = actor.settings["model"]
        self._current(sending=True)
        self.authorized_turn = (step, step.native)
        invocation = actor.web_search.invocation(self._web_search_options(handle), handle.model_betas)
        if not self.uses_preload:
            # 2.1.354 下 user 层禁止修改 CLAUDE_CODE_EXTRA_BODY，参数与 beta 交由 append 层经 /direct/extra-body 注入。
            return {"arguments": invocation["arguments"], "options": {}, "betas": []}
        return invocation

    def _chunk_reply(self, reply):
        text = json.dumps(reply, ensure_ascii=False, separators=(',', ':'))
        if len(text) <= 256 * 1024:
            return reply
        while len(self.outgoing_replies) >= 4:
            self.outgoing_replies.pop(next(iter(self.outgoing_replies)))
        ticket = uuid4().hex
        self.outgoing_replies[ticket] = text
        return {'reply': ticket, 'part': text[:256 * 1024], 'next': 256 * 1024}

    def extra_body(self, data):
        """在无 preload 版本下向 append 层受管钩子下发本步的额外请求体与 beta 声明。

        @param data 含 kind（turn 或 web_search）及步骤/查询标识的受管回调载荷。
        @return 含可选 extraBody、override、betas 的字典（超 256KB 时返回分段首段）。
        """
        actor = self.actor
        with actor.changed:
            if self.uses_preload:
                raise DirectRejected('当前 CLI 版本不使用受管层环境变量下发')
            kind = data.get('kind')
            if kind == 'turn':
                step, handle = self._current(sending=True)
                if getattr(actor, 'web_search', None) is not None:
                    raise DirectRejected('独立搜索会话不接受普通模型步骤参数读取')
                if step.native != (data.get('turn'), data.get('step')):
                    raise DirectRejected('受管参数读取与当前原生步骤不符')
                reply = {}
                if step.claimed:
                    if self.step is not step or self.retry_history is None or self.retry_attempt is None:
                        raise DirectRejected('当前模型步骤已认领，无权重新读取参数')
                    if handle.direct_options:
                        reply['extraBody'] = handle.direct_options
                    reply['override'] = {'messages': self.retry_history}
                elif handle.direct_options:
                    reply['extraBody'] = handle.direct_options
                if getattr(handle, 'model_betas', None):
                    reply['betas'] = handle.model_betas
                return self._chunk_reply(reply)
            if kind == 'web_search':
                self._current(sending=True)
                step, handle = self.current_web_search()
                if step.claimed:
                    raise DirectRejected('当前搜索步骤已认领，无权重新读取参数')
                if not isinstance(data.get('query'), str) or data['query'] != actor.web_search.query:
                    raise DirectRejected('受管搜索参数读取与当前查询不符')
                invocation = actor.web_search.invocation(self._web_search_options(handle), handle.model_betas)
                reply = {}
                if invocation['options']:
                    reply['extraBody'] = invocation['options']
                if invocation['betas']:
                    reply['betas'] = invocation['betas']
                return self._chunk_reply(reply)
            raise DirectRejected('未知的受管参数读取类型')

    def reply(self, data):
        """按字符偏移分段交付受管直发的大参数回执。

        @param data 含 reply 票据与 offset 字符偏移的请求载荷。
        @return 当前分段文本与下一偏移（末段 next 为 None）。
        """
        with self.actor.changed:
            if self.uses_preload or self.actor.dead.is_set() or not self.started.is_set():
                raise DirectRejected('当前会话不允许读取受管分段回执')
            ticket = data.get('reply')
            offset = data.get('offset')
            if not isinstance(ticket, str) or ticket not in self.outgoing_replies:
                raise DirectRejected('受管分段回执标识无效')
            text = self.outgoing_replies[ticket]
            if type(offset) is not int or not 0 <= offset < len(text):
                raise DirectRejected('受管分段回执偏移无效')
            end = min(len(text), offset + 256 * 1024)
            if end == len(text):
                del self.outgoing_replies[ticket]
            return {'part': text[offset:end], 'next': end if end < len(text) else None}

    def _web_search_options(self, handle):
        options = {key: handle.direct_options[key] for key in (
            "max_tokens", "temperature", "top_p", "top_k", "service_tier",
        ) if key in handle.direct_options}
        if "max_tokens" not in options and "max_tokens" in self.actor.settings:
            options["max_tokens"] = self.actor.settings["max_tokens"]
        return options

    def current_web_search(self):
        """取得当前独立搜索步骤。@return 所属模型步骤及提交预留。"""
        step, handle = self._current()
        if self.actor.web_search is None or step.stopped or self.authorized_turn != (step, step.native):
            raise DirectRejected("当前回执与本轮 WebSearch 不符")
        return step, handle

    def authorize_turn(self, data):
        """由账号的受管 Mod 绑定 293 核心回合。@param data 原版步骤事件。@return 确认。"""
        with self.actor.changed:
            native = data.get('turn'), data.get('step')
            if (not self.transport_bearer or not self.started.is_set() or not isinstance(native[0], str)
                    or type(native[1]) is not int):
                raise DirectRejected('当前会话不支持该步骤授权')
            if data.get('close') is True:
                if self.authorized_turn is not None and self.authorized_turn[1] == native:
                    self.authorized_turn = None
            else:
                actor = self.actor
                if actor.claim is None or actor.step is None or actor.dead.is_set() or self.authorized_turn is not None:
                    raise DirectRejected('没有空闲的原生模型步骤')
                self.authorized_turn = (actor.step, native)
            return {}

    def transport(self, action, data):
        """接收原进程传输观察器的私有认领。@param action 发送或回包。@param data 模型事实。@return 同轮许可。"""
        with self.actor.changed:
            step, handle = self._current(sending=action in ('/transport/offer', '/transport/status'))
            if not self.transport_bearer or self.authorized_turn != (step, step.native):
                raise DirectRejected('该模型请求没有对应的受管核心回合')
            if action == '/transport/empty-context':
                if (self.context_ticket is None or data.get('ticket') != self.context_ticket
                        or step is not self.step or step.stopped):
                    raise DirectRejected('零块终态与当前模型响应不符')
                kind = data.get('error')
                if isinstance(kind, str) and kind in _ERROR_TYPES:
                    self.context_ticket = None
                    self.actor.abort(ModelError({'type': kind, 'message': _ERROR_TYPES[kind]}, source='local_provider_event'))
                    return {}
                opening = self._record_usage({'usage': data.get('opening')})
                usage = self._record_usage(data)
                if opening is None or usage is None:
                    raise DirectRejected('零块终态缺少原始用量')
                self.context_ticket = None
                self.empty_context = (opening, usage)
                return {}
            if action == '/transport/safeguard-results':
                results = data.get('results')
                if (self.safeguard_ticket is None or data.get('ticket') != self.safeguard_ticket
                        or step is not self.step or step.stopped
                        or not isinstance(results, list) or len(results) > _SAFEGUARD_RESULTS_MAX_ITEMS
                        or not all(isinstance(item, dict) for item in results)
                        or len(encode(results)) > _SAFEGUARD_RESULTS_MAX_BYTES):
                    raise DirectRejected('安全审查结果与当前模型响应不符')
                self.safeguard_ticket = None
                self.safeguard_results = results
                return {}
            if action == '/transport/web-search-reply':
                reply = data.get('reply')
                if (getattr(self.actor, 'web_search', None) is None or not self.http_ok or step is not self.step
                        or self.web_search_ticket is None or data.get('ticket') != self.web_search_ticket
                        or not isinstance(reply, dict) or not isinstance(reply.get('usage'), dict)
                        or not isinstance(reply.get('search'), dict)):
                    raise DirectRejected('搜索终态与当前模型响应不符')
                self.web_search_ticket = None
                self.web_search_reply = reply
                return {}
            if action == '/transport/interrupted-tool':
                if (handle.kind == 'continuation' and self.request_id == data.get('request')
                        and ((step.partial_client_tool and self.interrupted_tool(step)) or (
                            self.pending_client_tool() and self.recoverable_tool(step, interrupted=True)))):
                    self.actor.abort(RuntimeError('上游工具流在闭合前中断'))
                return {}
        if action == '/transport/offer':
            return self.permit(data, scoped=True)
        if action == '/transport/status':
            return self.response(data, scoped=True)
        raise DirectRejected('未知的传输回执')

    def permit(self, payload, *, scoped=False):
        """完整接收原生正文后认领单次发送。@param payload 原正文或连续分段。
        @param scoped 是否绑定当前已授权的原生步骤。@return 分段应答或唯一回包票据。
        """
        actor = self.actor
        if isinstance(payload.get('body_part'), str):
            with actor.changed:
                step, _ = self._current(sending=True)
                if self.permit_step is not step:
                    self.permit_step, self.permit_parts, self.permit_bytes = step, [], 0
                if (payload.get('url') not in MODEL_PATHS or type(payload.get('part')) is not int
                        or payload['part'] != len(self.permit_parts)):
                    raise DirectRejected('原生正文分段不属于本步骤')
                part = payload['body_part']
                self.permit_bytes += len(part.encode('utf-8'))
                if self.permit_bytes > OUTBOUND_BODY_LIMIT:
                    self.permit_step, self.permit_parts, self.permit_bytes = None, [], 0
                    raise DirectRejected('原生正文分段超出上限')
                self.permit_parts.append(part)
                if payload.get('last') is not True:
                    return {}
                payload = {'url': payload['url'], 'body': ''.join(self.permit_parts)}
                self.permit_step, self.permit_parts, self.permit_bytes = None, [], 0
        if payload.get('url') not in MODEL_PATHS or not isinstance(payload.get('body'), str):
            raise DirectRejected('模型目标或正文不属于本步骤')
        body = json.loads(payload['body'])
        with actor.driver.lock, actor.changed:
            step, handle = self._current(sending=True)
            if not self.uses_preload:
                # 模型请求一旦触发即关闭启动期隧道窗口；若仍有未退出的启动隧道，发取消并 fail-closed 拒绝。
                self.startup_closing = True
                if self.startup_tasks:
                    self._cancel_startup_tasks_locked()
                    raise DirectRejected('启动期受管代理隧道尚未关闭')
            if scoped and self.authorized_turn != (step, step.native):
                raise DirectRejected('核心步骤已结束')
            if step.claimed and self.retry_history is not None and self.retry_attempt is not None:
                if (step is not self.step or not same_json_value(body.get('messages'), self.retry_history, ignore_transport=False)
                        or body.get('model') != step.native_model or body.get('stream') is not True
                        or (body.get('tools'), body.get('tool_choice')) != self.repair_tools):
                    raise DirectRejected('重试请求与原账号和已修复的历史不符')
                for key, expected in handle.direct_options.items():
                    if key != 'messages':
                        actual = body.get(key)
                        if key == 'output_config' and isinstance(actual, dict):
                            actual = {option: actual[option] for option in expected if option in actual}
                        if not same_json_value(actual, expected, ignore_transport=False):
                            raise DirectRejected('重试请求的提供方参数已变更')
                self.ticket, self.tunnel_step = token_urlsafe(32), None
                self.retry_history = self.repair_tools = self.history_text = None
                self.pending_error = None
                self.context_ticket = self.empty_context = None
                self.safeguard_ticket = self.safeguard_results = None
                self._pty_thinking_step = step
                self._pty_thinking_closed = False
                self._pty_thinking_total = self._pty_thinking_emitted = 0
                self._pty_thinking_gen += 1
                _audit('tui_direct_model_permitted', handle, step=step.native[1], repair_attempt_id=self.retry_attempt)
                return self._permit_reply(step, handle, scoped, repair_id=self.retry_attempt)
            if (not self.uses_preload and step.claimed and self.retry_history is None
                    and step is self.step and self.pending_client_tool()):
                # 2.1.354 在工具流中途截断后立即重试第二次 http.fetch；拦截二次发送并立即标记工具流中断。
                self.stream_interrupted_tool = step
                actor.abort(RuntimeError('上游工具流在交付前中断'), stage='tool_stream')
                raise DirectRejected('上游工具流已中断，禁止重入模型请求')
            web_search = getattr(actor, "web_search", None)
            if web_search is not None:
                self.current_web_search()
                if step.claimed or not web_search.matches_request(body, step.native_model):
                    raise DirectRejected("原生搜索的声明、查询或模型不符")
                options = self._web_search_options(handle)
            else:
                if step.claimed or not actor._main_request(body, handle):
                    raise DirectRejected('模型输入不匹配或本步骤已取得许可')
                options = handle.direct_options
            for key, expected in options.items():
                value = body.get(key)
                if key == 'output_config' and isinstance(value, dict):
                    value = {option: value[option] for option in expected if option in value}
                if not same_json_value(value, expected, ignore_transport=False):
                    raise DirectRejected('原版模型请求缺少本轮核准的提供方参数')
            if (handle.kind == 'new' and actor.agent_offer is not None
                    and not actor.driver._valid_agent(actor.agent_offer, actor.identity[-1], actor.agent_messages)):
                raise DirectRejected('子代理的原工具已失效')
            self.proxy = _proxy(actor.driver.launcher.direct_proxy(handle.reservation))
            exchange = getattr(handle, 'signature_exchange', None)
            has_history = any(isinstance(row, dict) and row.get('role') == 'assistant'
                              and isinstance(row.get('content'), list)
                              and any(isinstance(part, dict) and part.get('type') in ('thinking', 'redacted_thinking')
                                      for part in row['content']) for row in body.get('messages', []))
            self.repair_input = payload['body'].encode() if exchange and has_history else None
            self.repair_tools = (body.get('tools'), body.get('tool_choice')) if self.repair_input else None
            self.retry_attempt = self.original_rejection = None
            self.pending_error = None
            self.stream_interrupted_tool = None
            self.step, self.ticket = step, token_urlsafe(32)
            if web_search is not None:
                self.web_search_ticket = self.ticket
            self.http_ok, self.projection = False, None
            self.context_ticket = self.empty_context = None
            self.safeguard_ticket = self.safeguard_results = None
            self._pty_thinking_step = step
            self._pty_thinking_closed = False
            self._pty_thinking_total = self._pty_thinking_emitted = 0
            self._pty_thinking_gen += 1
            self.request_id = None
            self.read_opening = False
            if self.uses_preload and self.opening_path is not None:
                # 即使提供方复用回执 ID，也只接受本次许可之后由本进程写出的开场；无 preload 版本保持 read_opening=False。
                with suppress(OSError):
                    self.opening_path.unlink(missing_ok=True)
                    self.opening_path.with_name('flower-thinking-progress.json').unlink(missing_ok=True)
                    self.opening_path.with_name('flower-signature-error.json').unlink(missing_ok=True)
                    self.opening_path.with_name('flower-model-error.json').unlink(missing_ok=True)
                    self.opening_path.with_name('flower-interrupted-tool.json').unlink(missing_ok=True)
                    self.opening_path.with_name('flower-tool-progress.json').unlink(missing_ok=True)
                    self.read_opening = True
            self.transcript_offset = 0
            if self.transcript is not None:
                with suppress(OSError):
                    self.transcript_offset = self.transcript.stat().st_size
            handle.body_source = 'interactive_cli'
            actor._claim_model_step(step)
            _audit('tui_direct_model_permitted', handle, step=step.native[1],
                   model_tools_count=len(body.get('tools') or []))
            if web_search is not None:
                return {'ticket': self.ticket, 'webSearch': True}
            return self._permit_reply(step, handle, scoped)

    def _permit_reply(self, step, handle, scoped, *, repair_id=None):
        reply = {'ticket': self.ticket}
        if scoped and (trace := getattr(handle, 'stream_diagnostics', None)) is not None:
            read_scope = uuid4().hex
            trace.permit(step, self.actor.process.pid, read_scope, repair_id)
            reply['streamDiagnostics'] = read_scope
        return reply

    def recovery(self, data):
        """向当前 CLI 的原生步骤交付已获准重试的历史。@param data 原步骤标识。@return 修复决定。"""
        with self.actor.changed:
            if self.retry_history is None:
                return {}
            step, _ = self._current(sending=True)
            if self.step is not step or step.native != (data.get('turn'), data.get('step')):
                raise DirectRejected('签名恢复与当前原生步骤不符')
            if not self.uses_preload:
                # 2.1.354 下 user 层禁止修改 CLAUDE_CODE_EXTRA_BODY，仅通知 session.js 重入核心步骤，
                # 由 append 层在重入的 turn.step 经 /direct/extra-body 写入修复后的历史。
                return {'managed': True}
            if self.history_text is None:
                return {'messages': self.retry_history}
            # CLI Mod 单次 HTTP 回复有上限。按字符切片，中文或转义字符也能完整接续。
            offset = data.get('offset', 0)
            if type(offset) is not int or not 0 <= offset < len(self.history_text):
                raise DirectRejected('修复历史的读取位置无效')
            end = min(len(self.history_text), offset + 256 * 1024)
            return {'part': self.history_text[offset:end], 'next': end if end < len(self.history_text) else None}

    def _check_startup_claim(self, process, handle, token):
        actor = self.actor
        now = time_ns() // 1_000_000
        if (process is None or actor.process is not process or actor.dead.is_set() or not actor.oauth_file
                or handle is None or actor.claim is not handle or not token or handle.account_token != token
                or not handle.expires_at or handle.expires_at <= now or handle.reservation['deadline_unix_ms'] <= now
                or process.poll() is not None):
            raise DirectRejected('官方启动连接的原预留已结束')

    def _startup_claim(self):
        process, handle = self.actor.process, self.actor.claim
        token = handle.account_token if handle is not None else None
        self._check_startup_claim(process, handle, token)
        return process, handle, token

    @property
    def tunnel_open(self):
        """查询模型隧道状态。@return 当前是否持有模型隧道。"""
        return self.tunnel_task is not None

    def _startup_window_open(self):
        """判定无 preload 版本是否仍处于启动期官方 GET 放行窗口。"""
        actor = self.actor
        # _Actor.events() 在拉起 CLI 前已预建 WireStep，因此以 step.native/claimed 判定尚未进入模型步骤。
        return (not self.uses_preload and not self.startup_closing
                and not actor.startup_complete.is_set()
                and (actor.step is None or (actor.step.native is None and not actor.step.claimed)))

    def _cancel_startup_tasks_locked(self):
        for task in tuple(self.startup_tasks):
            with suppress(RuntimeError):
                task.get_loop().call_soon_threadsafe(task.cancel)

    def cancel_startup_tunnels(self):
        """非阻塞关闭启动窗口并通知取消所有在途启动隧道（用于 abort 清理路径）。@return 无。"""
        with self.actor.changed:
            self.startup_closing = True
            self._cancel_startup_tasks_locked()

    def close_startup_tunnels(self, timeout=5.0):
        """关闭启动期 CONNECT 窗口并等待所有启动隧道彻底退出后返回（完成屏障）。

        @param timeout 等待在途启动隧道退出的剩余预算秒数。
        @return 无；超时抛出 TimeoutError 以 fail-closed 阻断进入模型阶段。
        """
        with self.actor.changed:
            self.startup_closing = True
            self._cancel_startup_tasks_locked()
            if self.startup_tasks:
                if not self.actor.changed.wait_for(lambda: not self.startup_tasks, max(0.0, timeout)):
                    raise TimeoutError('启动期受管代理隧道关闭超时')

    def connect(self, http):
        """沿原进程的启动读取或已花费模型许可建立账号代理隧道。@param http 当前 CONNECT。@return 无。"""
        actor = self.actor
        http.close_connection = True
        supplied = http.headers.get('Proxy-Authorization')
        if supplied is not None:
            try:
                with actor.changed:
                    if (http.path != f'{MODEL_HOST}:443' or not supplied.isascii()
                            or not hmac.compare_digest(supplied, 'Bearer ' + self.startup_bearer)):
                        raise DirectRejected('官方启动隧道不属于当前进程')
                    process, handle, token = self._startup_claim()
                # CONNECT 有自己的源 socket，必须独立核验。配置读取期间允许取消和换票。
                if not _cli_peer(process, http):
                    raise DirectRejected('官方启动隧道不属于当前进程')
                while True:
                    url, current_config = actor.driver.launcher.startup_proxy(handle.reservation)
                    proxy = _proxy(url)
                    with actor.changed:
                        self._check_startup_claim(process, handle, token)
                        if not hmac.compare_digest(supplied, 'Bearer ' + self.startup_bearer):
                            raise DirectRejected('官方启动代理配置已更新，请重新取得许可')
                        if not current_config():
                            continue
                        if proxy != self.startup_proxy:
                            raise DirectRejected('官方启动代理配置已更新，请重新取得许可')
                        break
            except (OSError, ValueError):
                http.send_error(403)
                return
            try:
                asyncio.run(_relay(http, proxy))
            except (OSError, RelayError, asyncio.IncompleteReadError):
                return
            return
        with actor.changed:
            startup = self._startup_window_open()
        if startup:
            asyncio.run(self._connect_startup(http))
            return
        asyncio.run(self._connect_model(http))

    async def _connect_startup(self, http):
        actor = self.actor
        task = asyncio.current_task()
        try:
            with actor.changed:
                if not self._startup_window_open() or http.path != f'{MODEL_HOST}:443':
                    raise DirectRejected('官方启动隧道窗口已关闭或目标无效')
                process, handle, token = self._startup_claim()
            if not _cli_peer(process, http):
                raise DirectRejected('官方启动隧道不属于当前进程')
            while True:
                url, current_config = actor.driver.launcher.startup_proxy(handle.reservation)
                proxy = _proxy(url)
                with actor.changed:
                    self._check_startup_claim(process, handle, token)
                    if not self._startup_window_open():
                        raise DirectRejected('官方启动隧道窗口已关闭')
                    if not current_config():
                        continue
                    self.startup_tasks.add(task)
                    break
        except (OSError, ValueError):
            http.send_error(403)
            return
        try:
            await _relay(http, proxy)
        except (OSError, RelayError, asyncio.IncompleteReadError, asyncio.CancelledError):
            return
        finally:
            with actor.changed:
                self.startup_tasks.discard(task)
                actor.changed.notify_all()

    async def _connect_model(self, http):
        actor = self.actor
        with actor.changed:
            try:
                step, handle = self._current(sending=True)
                if (http.path != f'{MODEL_HOST}:443' or step is not self.step or not step.claimed
                        or self.tunnel_step is step or not _cli_peer(actor.process, http)):
                    raise DirectRejected('直发隧道不属于原模型请求')
                proxy = self.proxy
                trace = getattr(handle, 'stream_diagnostics', None)
                tunnel = None
                if trace is not None and trace.step is step:
                    tunnel = trace.tunnel = {'connect_at_ms': time_ns() // 1_000_000}
            except ValueError:
                http.send_error(403)
                return
            task = asyncio.current_task()
            previous = self.tunnel_task
            self.tunnel_task, self.tunnel_step = task, step
            if previous is not None:
                # CLI 可复用原连接。它申请新的 CONNECT 时，取消仍在中继的旧连接。
                previous.get_loop().call_soon_threadsafe(previous.cancel)
        try:
            await (_relay(http, proxy, tunnel) if tunnel is not None else _relay(http, proxy))
        except (OSError, RelayError, asyncio.IncompleteReadError, asyncio.CancelledError):
            # 连接失败保留已花费的许可。CLI 的重试仍由引擎回调拒绝。
            return
        finally:
            with actor.changed:
                if self.tunnel_task is task:
                    self.tunnel_task = None

    def policy(self, http):
        """为当前原生进程转交官方启动读取。@param http 本机固定 GET。@return 无。"""
        actor = self.actor
        http.close_connection = True
        target = STARTUP_READS.get(http.path)
        if target is None:
            http.send_error(405)
            return
        critical = target == POLICY_PATH
        supplied = http.headers.get('X-Flower-Policy-Bearer', '')
        authorization = http.headers.get('Authorization', '')
        try:
            with actor.changed:
                process, handle, token = self._startup_claim()
                if (not supplied.isascii() or not hmac.compare_digest(supplied, self.bearer)
                        or not authorization.isascii() or not hmac.compare_digest(authorization, 'Bearer ' + token)):
                    raise DirectRejected('官方启动读取缺少当前凭据')
                observed_bearer = self.startup_bearer
            # 同一 GET 只扫描这次连接。用这份归属证明前仍须核对原进程、预留和凭据。
            if not _cli_peer(process, http):
                raise DirectRejected('官方启动读取不属于当前进程')
        except ValueError:
            http.send_error(403)
            return
        permit = http.headers.get('X-Flower-Startup-Permit') == '1'
        failure = None
        try:
            while True:
                proxy, current_config = actor.driver.launcher.startup_proxy(handle.reservation)
                configured_proxy = _proxy(proxy)
                with actor.changed:
                    self._check_startup_claim(process, handle, token)
                    if (not current_config() or
                            (self.startup_bearer != observed_bearer and self.startup_proxy != configured_proxy)):
                        # 并发许可已经安装不同代次。先重新读配置，避免较早的读取覆盖新代理。
                        observed_bearer = self.startup_bearer
                        continue
                    if permit and self.startup_proxy != configured_proxy:
                        self.startup_proxy = configured_proxy
                        self.startup_bearer = token_urlsafe(32)
                    bearer = self.startup_bearer
                    break
            if permit:
                # 新预加载只领取本机隧道许可，真实 HTTPS 和响应由原 CLI 自行持有。
                body = encode({'tunnel_bearer': bearer})
                http.send_response(200)
                http.send_header('Content-Type', 'application/json')
                http.send_header('Content-Length', str(len(body)))
                http.end_headers()
                http.wfile.write(body)
                return
            status, headers, body = _policy_response(proxy, list(http.headers.items()), path=target)
            with actor.changed:
                self._check_startup_claim(process, handle, token)
            if critical and status not in (200, 304):
                failure = f'官方组织策略查询返回 HTTP {status}'
            elif critical and status == 200:
                try:
                    document = json.loads(body)
                    restrictions = document.get('restrictions', {})
                    if restrictions.get('allow_web_fetch', {}).get('allowed') is False:
                        failure = '团队组织策略禁止插件联网，V2 会话无法启动'
                except (ValueError, AttributeError):
                    failure = '官方组织策略回复无法解析'
            http.send_response(status)
            for name, value in headers:
                lower = name.decode('ascii').lower()
                if lower not in _HOP_HEADERS | {'content-length'}:
                    http.send_header(name.decode('ascii'), value.decode('latin1'))
            http.send_header('Content-Length', str(len(body)))
            http.end_headers()
            http.wfile.write(body)
        except (OSError, ValueError, RelayError, HTTPException, TimeoutExpired):
            failure = '官方组织策略查询连接失败，请检查账号代理' if critical else None
            with suppress(OSError):
                http.send_error(503)
        finally:
            if failure is not None:
                with actor.changed:
                    if actor.claim is handle and actor.process is process and handle.account_token == token:
                        before_send = actor.step is None or not actor.step.claimed
                        actor.abort(ModelResponseError(503 if before_send else 502, encode({'type': 'error', 'error': {
                            'type': 'api_error', 'message': failure,
                        }}), source='tui_session_before_model' if before_send else 'tui_session_error',
                            before_send=before_send), stage='startup_policy')

    def response(self, payload, *, scoped=False):
        """消费同次 HTTPS 的状态回执。@param payload 引擎的状态及回包票据。@return 回执。"""
        actor = self.actor
        with actor.changed:
            step, handle = self._current()
            if scoped and self.authorized_turn != (step, step.native):
                raise DirectRejected('核心步骤已结束')
            if self.ticket is None or payload.get('ticket') != self.ticket or step is not self.step:
                raise DirectRejected('直发 HTTP 状态不属于当前模型步骤')
            self.ticket = None
            original_rejection, self.original_rejection = self.original_rejection, None
            status = payload.get('status')
            if status is None and original_rejection is not None:
                actor.abort(original_rejection)
                return {}
            upstream = payload.get('requestId')
            request_id = upstream if isinstance(upstream, str) and re.fullmatch(r'req_[A-Za-z0-9]{1,124}', upstream) else None
            self.request_id = request_id
            if scoped and (trace := getattr(handle, 'stream_diagnostics', None)) is not None:
                trace.request_id = request_id
                trace.response_at_ms = time_ns() // 1_000_000
                trace.http_status = status if type(status) is int and 100 <= status <= 599 else None
            _audit('tui_direct_model_http_response', handle, status=status if type(status) is int else None,
                   upstream_request_id=request_id)
            quota = Message()
            pairs = payload.get('quotaHeaders')
            if isinstance(pairs, list):
                for pair in pairs:
                    if (isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
                            and isinstance(pair[1], str)):
                        quota[pair[0]] = pair[1]
            handle.quota_headers = passive_quota_headers(quota)
            original, self.repair_input = self.repair_input, None
            if self.retry_attempt is not None:
                handle.repair_attempt_id = self.retry_attempt
            if not self.uses_preload and status in (400, 403):
                # 2.1.354 无 preload 时，400/403 正文随后经 session.append / OTLP api_error 到达；
                # 常规步骤在 /end 交接，独立 WebSearch 在 /web-search-result 按同 request_id 短等 OTLP 后交接（搜索禁签名修复）。
                is_search = getattr(actor, 'web_search', None) is not None
                self.pending_error = {
                    'status': status,
                    'step': step,
                    'handle': handle,
                    'request_id': request_id,
                    'quota_headers': handle.quota_headers,
                    'original': original if status == 400 and not is_search else None,
                }
                return {}
            rejected = self._signature_error(request_id, handle.quota_headers) if status == 400 and original else None
        # 网关可能先等账号并发位。等待时允许状态查询、取消、断线及工具释放取得原锁。
        restored = (handle.signature_exchange(original, rejected)
                    if rejected is not None and rejected.signature_evidence is not None else None)
        with actor.changed:
            if actor.step is not step or actor.claim is not handle or actor.dead.is_set():
                raise DirectRejected('等待签名修复时原预留已结束')
            if restored is not None:
                self._current(sending=True)
                repaired, self.retry_attempt = restored
                self.original_rejection = rejected
                self.retry_history = json.loads(repaired)['messages']
                self.history_text = encode(self.retry_history).decode() if len(repaired) >= 3 * 1024 * 1024 else None
                self.request_id = None
                return {}
            if type(status) is int and 400 <= status < 600:
                actor.abort(self._model_error(status, request_id, handle.quota_headers))
            elif status == 200 and payload.get('streaming') is True:
                self.http_ok = True
                # engine.js 在拿到响应头后先等待本回调再向 CLI 放行 SSE，此时递增代际号可清除一切上游建连前的旧脏行。
                self._pty_thinking_gen += 1
                self.context_ticket = payload['ticket'] if scoped and self.web_search_ticket is None else None
                self.safeguard_ticket = payload['ticket'] if scoped and self.web_search_ticket is None else None
                if getattr(handle, 'stream', False) and getattr(actor, 'web_search', None) is None:
                    # 只有同次上游 200/SSE 才开放公开响应。注释不计入首输出或模型用量。
                    handle.upstream_sse_opened = True
                    handle.opening_usage_placeholder = not (self.read_opening and self.request_id)
                    actor._publish([b': upstream ready\n\n'])
            else:
                actor.abort(ModelResponseError(502, b'', source='local_provider_event'))
        return {}

    def resolve_pending_error(self, data):
        """在 /end 消费无 preload 场景的待决 400/403，执行脱敏分类、策略封禁取证或 400 签名修复交换。

        @param data session.js /end 回调载荷（含可选 errorText / errorTextTruncated）。
        @return 命中 400 签名修复重试时返回 {'repair': True}；否则中止会话并抛出 DirectRejected。
        """
        actor = self.actor
        with actor.changed:
            pending = self.pending_error
            if pending is None:
                raise DirectRejected('当前步骤没有待处理的错误响应')
            step, handle = self._current()
            if (step is not pending['step'] or handle is not pending['handle']
                    or step.native != (data.get('turn'), data.get('step'))):
                raise DirectRejected('错误交接事件不属于当前直发步骤')
            status = pending['status']
            error_text = data.get('errorText') if isinstance(data.get('errorText'), str) else None
            truncated = data.get('errorTextTruncated') is True
            request_id = pending['request_id']
            # session.append 缺失（如 Prompt is too long 晚于 turn.step.done）时短等绑定同 request_id 的 OTLP api_error。
            otlp_error = (self._wait_otlp_error(request_id) if error_text is None
                          else (dict(self._otlp_errors[request_id]) if request_id and request_id in self._otlp_errors else None))
            if otlp_error is not None and otlp_error.get('status_code') != status:
                otlp_error = None
            if self.pending_error is not pending:
                raise DirectRejected('错误响应已被并发终结')
            self.pending_error = None
            original = pending['original']
            quota_headers = pending['quota_headers']
            sanitized = self._error_from_summary(
                status, _classify_error_text(status, error_text, otlp_error), request_id, quota_headers,
            )
            rejected = None
            if status == 400 and original and getattr(handle, 'signature_exchange', None) is not None:
                sig_message = _signature_rejection_message(error_text, truncated, otlp_error)
                if sig_message is not None:
                    rejected = ModelResponseError(
                        400,
                        encode({
                            'type': 'error',
                            'error': {'type': 'invalid_request_error', 'message': sig_message},
                            **({'request_id': request_id} if request_id else {}),
                        }),
                        source='managed_oauth_http',
                        complete=True,
                        upstream_request_id=request_id,
                        quota_headers=quota_headers,
                    )
                    # 锁外交换前先登记脱敏首错，防止超时、退出或凭据过期导致首错退化为 502。
                    self.original_rejection = sanitized
        # 锁外执行网关签名交换，避免阻塞取消、断线或 OTLP 回环线程。
        restored = (handle.signature_exchange(original, rejected)
                    if rejected is not None and rejected.signature_evidence is not None else None)
        with actor.changed:
            if actor.step is not step or actor.claim is not handle or actor.dead.is_set():
                raise DirectRejected('等待签名修复时原预留已结束')
            if restored is not None:
                try:
                    self._current(sending=True)
                except DirectRejected:
                    # 锁外等待期间凭据或预留过期：交回首个 400 拒绝，避免 Rust 端判定缺少可核验回包。
                    first_rejection, self.original_rejection = self.original_rejection, None
                    actor.abort(first_rejection or sanitized)
                    raise
                repaired, self.retry_attempt = restored
                self.original_rejection = sanitized
                self.retry_history = json.loads(repaired)['messages']
                self.history_text = None
                self.request_id = None
                return {'repair': True}
            self.original_rejection = None
            actor.abort(sanitized)
            raise DirectRejected(f'直发模型返回 HTTP {status}')

    def resolve_web_search_error(self):
        """在 /web-search-result 消费无 preload 搜索的待决 400/403，按同 request_id 短等 OTLP 保留策略证据。

        @return 脱敏后的 ModelResponseError（400/403），无待决错误时返回 None。
        """
        with self.actor.changed:
            pending = self.pending_error
            if pending is None:
                return None
            status = pending['status']
            request_id = pending['request_id']
            otlp_error = self._wait_otlp_error(request_id) if request_id else None
            if otlp_error is not None and otlp_error.get('status_code') != status:
                otlp_error = None
            if self.pending_error is not pending:
                return None
            self.pending_error = None
            summary = _classify_error_text(status, None, otlp_error)
            return self._error_from_summary(status, summary, request_id, pending['quota_headers'])

    def consume_pending_error(self):
        """在 /failed、控制失败或 abort 路径优先消费未决 400/403 或交换中首错，避免退化为 502。@return 受控错误或空。"""
        with self.actor.changed:
            pending = self.pending_error
            if pending is not None:
                self.pending_error = None
                status = pending['status']
                request_id = pending['request_id']
                otlp_error = (dict(self._otlp_errors[request_id])
                              if request_id and request_id in self._otlp_errors
                              and self._otlp_errors[request_id].get('status_code') == status else None)
                summary = _classify_error_text(status, None, otlp_error)
                return self._error_from_summary(status, summary, request_id, pending['quota_headers'])
            original, self.original_rejection = self.original_rejection, None
            return original

    def _observed(self, payload):
        with self.actor.changed:
            step, handle = self._current()
            if not self.http_ok or step is not self.step or step.stopped or step.native != (payload['turn'], payload['step']):
                raise DirectRejected('事件不属于当前直发模型步骤')
            if self.projection is None:
                self.projection = _Projection(self, step, handle)
            return self.projection

    def observe(self, payload, *, signed=False):
        """投影原生步骤的实际增量。@param payload 同轮内容事件。@param signed 是否为原生签名块。@return 回执。"""
        if self.retry_history is not None:
            return {'repair': True}
        projection = self._observed(payload)
        if signed:
            projection.signed(payload['blocks'])
        else:
            projection.add(payload['chunk'])
        return {}

    def close_response(self, payload):
        """核对 CLI 的步骤结果后写入本地投影的终态。@param payload 已关联步骤结果。@return 核对后的步骤结果。"""
        projection = self._observed(payload)
        # 零块 model_context_window_exceeded 时只有停止分片保留原因；293 沿旁读补回，354 沿同 request_id 的 OTLP 补回。
        if (not self.step.started and projection.stop == ('model_context_window_exceeded', None)
                and payload.get('reason') in (None, 'model_context_window_exceeded')
                and payload.get('usage') is None and payload.get('answer') == ''):
            if self.empty_context:
                projection.opening, usage = self.empty_context
                projection.stop = (projection.stop[0], usage)
                payload = {**payload, 'reason': projection.stop[0], 'usage': usage}
            elif not self.uses_preload and (usage := self.otlp_usage(wait_seconds=_OTLP_WAIT_SECONDS)) is not None:
                projection.opening = usage
                projection.stop = (projection.stop[0], usage)
                payload = {**payload, 'reason': projection.stop[0], 'usage': usage}
        projection.finish(payload)
        return payload

    def release_completed(self, handle):
        """在本轮消费完成后释放临时投影。@param handle 已结束公开消费并具备清理条件的原预留。@return 无。"""
        if self.projection is None or self.projection.handle is not handle:
            return
        # 成功时已交付最终用量；异常时先完成退场与恢复证明，工具归属继续由持久回执保存。
        self.projection = None
        self.repair_input = self.repair_tools = None
        self.retry_history = self.history_text = self.original_rejection = None
        self.pending_error = self.stream_interrupted_tool = None
        self.context_ticket = self.empty_context = None
        self.safeguard_ticket = self.safeguard_results = None
        self._pty_thinking_step = None
        self._pty_thinking_closed = False
        self._pty_thinking_total = self._pty_thinking_emitted = 0
        self._pty_thinking_gen += 1
        self.permit_step, self.permit_parts, self.permit_bytes = None, [], 0
        self.outgoing_replies.clear()

    def interrupted_tool(self, step):
        """核对原进程旁读或二次 permit 拦截的截断标记。@param step 已退场的投影步骤。@return 是否为同一 HTTPS 响应。"""
        if not self.uses_preload:
            return step is self.step and self.stream_interrupted_tool is step and self.http_ok
        if (step is not self.step or not self.http_ok or not self.request_id or not self.read_opening
                or self.opening_path is None or self.actor.process is None):
            return False
        try:
            with ExitStack() as stack:
                directory = _owned_dir(stack, self.opening_path.parent)
                with _owned_file(directory, 'flower-interrupted-tool.json') as stream:
                    # 直发投影可能延迟工具关闭，旁读原始帧会先看到任何完整工具或服务端工具。
                    proof = json.loads(stream.read(4096))
                    return proof == {'pid': self.actor.process.pid, 'request': self.request_id}
        except (OSError, ValueError):
            return False

    def pending_client_tool(self):
        """区分原生内部闭合和公开执行边界。@return 是否仍有尚未完整交付的客户端工具。"""
        return (self.projection is not None and bool(self.projection.tools)
                and (not self.projection.tools_delivered or not self.projection.handle.stream))

    def tool_progress(self, step):
        """读取原响应的工具进度。@param step 原模型步骤。
        @return 已核对进程和请求的进度字典，缺少有效快照时为空字典。
        """
        if not self.uses_preload:
            if step is not self.step or not self.http_ok or step.stopped:
                return {}
            if step.protect_tool_replay:
                return {'blocked': True, 'recoverable': False, 'interrupted': False}
            if self.pending_client_tool():
                return {
                    'recoverable': True,
                    'interrupted': self.stream_interrupted_tool is step,
                    'blocked': False,
                }
            return {}
        if (step is not self.step or not self.http_ok or not self.request_id or not self.read_opening
                or self.opening_path is None or self.actor.process is None):
            return {}
        with suppress(OSError, ValueError, AttributeError), ExitStack() as stack:
            directory = _owned_dir(stack, self.opening_path.parent)
            with _owned_file(directory, 'flower-tool-progress.json') as source:
                proof = json.load(source)
            if proof.get('pid') == self.actor.process.pid and proof.get('request') == self.request_id:
                return proof
        return {}

    def recoverable_tool(self, step, *, interrupted=False):
        """核对原响应的工具边界快照。@param step 原模型步骤。
        @param interrupted 是否要求原流主动报告中断。@return 当前快照是否允许未交付工具恢复。
        """
        proof = self.tool_progress(step)
        return proof.get('recoverable') is True and (not interrupted or proof.get('interrupted') is True)


class _Projection:
    def __init__(self, direct, step, handle):
        self.direct, self.actor, self.step, self.handle = direct, direct.actor, step, handle
        self.text = {}
        self.text_digest = sha256()
        self.tools = {}
        self.indices = []
        self.next_index = 0
        self.thinking = {}
        self.thinking_ordinals = {}
        self.saw_thinking = False
        self.saw_signed = False
        self.stop = None
        self.stop_sequence = None
        self.usage_event = None
        self.usage_prefix = b''
        self.opening = None
        self.tools_delivered = False

    def _emit(self, event, *, terminal=False):
        self.actor._observe(self.step, event)
        with self.actor.changed:
            if terminal:
                self.step.final = [_frame(event)]
                self.actor.changed.notify_all()
            else:
                self.actor._publish([_frame(event)])
                if event['type'] == 'content_block_stop' and event['index'] in self.tools.values():
                    self.tools_delivered = True

    def _open(self):
        if not self.step.started:
            usage = self.opening = self.opening or self.direct.opening_usage()
            # 仅流式响应会在首帧先发占位零用量；普通非流式 JSON（stream=False）由终态合并真实用量，不可误标占位。
            if getattr(self.handle, 'stream', True):
                self.handle.opening_usage_placeholder = usage is None
            self._emit({'type': 'message_start', 'message': {'id': 'msg_' + uuid4().hex, 'type': 'message',
                'role': 'assistant', 'model': self.step.native_model, 'content': [], 'stop_reason': None,
                'stop_sequence': None, 'usage': usage if usage is not None else {'input_tokens': 0, 'output_tokens': 0}}})

    def _start(self, block):
        self._open()
        index = self.next_index
        self.next_index += 1
        self._emit({'type': 'content_block_start', 'index': index, 'content_block': block})
        return index

    def signed(self, blocks):
        for block in blocks:
            if (block['type'] not in ('thinking', 'redacted_thinking')
                    or not isinstance(block.get('signature' if block['type'] == 'thinking' else 'data'), str)):
                raise ValueError('直发签名块缺少原生证明')
            if block['type'] == 'thinking':
                # 官方会话再次给出完整块；只补尚未公开的后缀，再用原签名关闭同一块。
                remaining = block['thinking']
                if self.thinking:
                    index, length, digest = self.thinking.pop(next(iter(self.thinking)))
                    if sha256(remaining[:length].encode()).digest() != digest.digest():
                        raise ValueError('思考增量与原版签名块不一致')
                    remaining = remaining[length:]
                else:
                    index = self._start({**block, 'thinking': '', 'signature': ''})
                if remaining:
                    self._emit({'type': 'content_block_delta', 'index': index,
                                'delta': {'type': 'thinking_delta', 'thinking': remaining}})
                self._emit({'type': 'content_block_delta', 'index': index,
                            'delta': {'type': 'signature_delta', 'signature': block['signature']}})
            else:
                index = self._start(block)
            self._emit({'type': 'content_block_stop', 'index': index})
            self.saw_signed = True

    def add(self, chunk):
        kind = chunk['kind']
        if self.stop is not None:
            raise ValueError('原生直发终态后收到新的分片')
        if kind == 'stop':
            self.direct.close_pty_thinking(self.step)
            self.stop = (chunk.get('stopReason'), _normalize_turn_usage(chunk.get('usage')))
            self.stop_sequence = chunk.get('stopSequence')
            return
        native = chunk['index']
        if type(native) is not int or native < 0:
            raise ValueError('原生直发分片索引无效')
        if kind == 'thinking':
            self.saw_thinking = True
            if not getattr(self.handle, 'stream', False):
                return
            ordinal = self.thinking_ordinals.get(native, 0) + 1
            self.thinking_ordinals[native] = ordinal
            count, display = self.direct.thinking_progress(native, ordinal)
            fragment = chunk['text']
            # 2.1.354 无 preload 时 omitted 思考仍会实时到达空分片；透传空 delta 以即时开块计时并刷新保活。
            if not fragment and count is None and self.direct.uses_preload:
                return
            if native not in self.thinking:
                block = {'type': 'thinking', 'thinking': '', 'signature': ''}
                if display in ('omitted', 'summarized'):
                    block['display'] = display
                self.thinking[native] = (self._start(block), 0, sha256())
            index, published_length, digest = self.thinking[native]
            digest.update(fragment.encode())
            self.thinking[native] = (index, published_length + len(fragment), digest)
            delta = {'type': 'thinking_delta', 'thinking': fragment}
            if count is not None:
                delta['estimated_tokens'] = count
            self._emit({'type': 'content_block_delta', 'index': index, 'delta': delta})
            return
        if kind == 'tool':
            self.direct.close_pty_thinking(self.step)
            if native in self.tools:
                raise ValueError('原生工具索引重复')
            name = chunk['name']
            plan = self.actor.cold_history
            if plan is not None:
                if plan.native_cc:
                    if not any(tool['name'] == name for tool in self.handle.tools):
                        raise ValueError('原版模型返回了未声明的客户端工具')
                else:
                    name = plan.tools[name]['name']
            index = self._start({'type': 'tool_use', 'id': chunk['id'], 'name': name, 'input': {}})
            self.tools[native] = index
            self.indices.append(index)
            return
        if kind == 'text':
            self.direct.close_pty_thinking(self.step)
            if native not in self.text:
                self.text[native] = self._start({'type': 'text', 'text': ''})
                self.indices.append(self.text[native])
            index, text = self.text[native], chunk['text']
            self.text_digest.update(text.encode())
            delta = {'type': 'text_delta', 'text': text}
        elif kind == 'input':
            index, delta = self.tools[native], {'type': 'input_json_delta', 'partial_json': chunk['json']}
        else:
            raise ValueError('未知直发增量')
        self._emit({'type': 'content_block_delta', 'index': index, 'delta': delta})

    def final_usage(self):
        """取得本次响应的公开末段用量。@return 含真实缓存分档或只有原总量的 SSE 帧。"""
        if self.usage_prefix and self.tools:
            self.tools_delivered = True
        event = self.usage_event
        split = self.direct._cache_split(event["usage"])
        if split is not None:
            event = {**event, "usage": {**event["usage"], "cache_creation": split}}
        return self.usage_prefix + _frame(event)

    def finish(self, result):
        reason, usage = result.get('reason'), _normalize_turn_usage(result.get('usage'))
        # 上下文到顶也有完整的文本终态。已开始工具时仍须等同一组的 tool_use 证明。
        valid_reason = reason == 'tool_use' if self.tools else reason in (
            'end_turn', 'max_tokens', 'stop_sequence', 'refusal', 'model_context_window_exceeded'
        )
        complete_stop = (valid_reason
                         and self.stop == (reason, usage)
                         and result.get('serverTools') == 0 and not self.thinking
                         and (not self.saw_thinking or self.saw_signed)
                         and isinstance(usage, dict) and all(type(usage.get(key)) is int and usage[key] >= 0
                             for key in ('input_tokens', 'output_tokens')))
        matched = None
        if complete_stop and reason == 'stop_sequence':
            stops = self.handle.direct_options.get('stop_sequences', [])
            matched = result.get('stopSequence') or self.stop_sequence
            if matched is None and len(stops) == 1:
                # 原引擎只上报命中原因时，唯一提交的停止词就是上游命中的值。
                matched = stops[0]
            if matched not in stops or matched is None:
                raise ModelResponseError(502, b'', source='local_provider_event')
        answer = result.get('answer')
        complete = complete_stop and (bool(self.tools) or (isinstance(answer, str)
            and self.text_digest.digest() == sha256(answer.encode()).digest()))
        if not complete:
            # 2.1.354 零块拒答时 turn.step.done 的 stopReason 可能省略为 None，须同步核对 stop 分片。
            if reason == 'refusal' or (reason is None and self.stop is not None and self.stop[0] == 'refusal'):
                # 仅凭原生拒答原因登记策略封禁，公开响应仍须等待完整的内容和用量来源。
                envelope = {'type': 'error', 'error': {'type': 'api_error', 'message': 'V2 模型响应无效或提前终止'}}
                error = ModelResponseError(502, encode(envelope), source='local_provider_event')
                private = {**envelope, '_tui_policy_evidence': {'stop_reason': 'refusal'}}
                if self.direct.http_ok:
                    private['_tui_upstream_http_status'] = 200
                error.private_body = encode(private)
                raise error
            if not complete_stop:
                raise ModelResponseError(502, b'', source='local_provider_event')
            raise ValueError('公开文本增量与官方步骤结果不符')
        self._open()
        closes = [{'type': 'content_block_stop', 'index': i} for i in self.indices]
        split = (self.opening or {}).get('cache_creation')
        if (split and 'cache_creation' not in usage
                and self.opening['cache_creation_input_tokens'] == usage.get('cache_creation_input_tokens')):
            usage = {**usage, 'cache_creation': split}
        delta = {'stop_reason': reason, 'stop_sequence': matched}
        if self.direct.safeguard_results is not None:
            delta['safeguard_results'] = self.direct.safeguard_results
        event = {'type': 'message_delta', 'delta': delta, 'usage': usage}
        defer = (usage.get('cache_creation_input_tokens', 0) > 0 and 'cache_creation' not in usage
                 and self.direct.request_id and self.direct.transcript is not None)
        # 子代理客户端在块关闭时保存用量。关闭与真实计数一起交付，正文及工具参数仍逐片发送。
        defer_closes = (self.opening is not None and self.handle.reservation.get('agent_hint')
                        and not self.handle.reservation.get('agent_summary'))
        for close in closes:
            if not defer_closes:
                self._emit(close)
            else:
                self.actor._observe(self.step, close)
        if defer_closes:
            self.usage_prefix = b''.join(map(_frame, closes))
        if defer:
            # Mod 的结束事件只有总量。暂存末帧，让 CLI 先完成同一响应的档案写入。
            self.usage_event = event
            self.actor._observe(self.step, event)
        elif self.usage_prefix:
            self.actor._observe(self.step, event)
            with self.actor.changed:
                self.actor._publish([self.usage_prefix + _frame(event)])
                self.tools_delivered = bool(self.tools)
        else:
            self._emit(event)
        self._emit({'type': 'message_stop'}, terminal=True)
