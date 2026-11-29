"""受管 CLI 的单轮许可、账号代理隧道和有来源的增量投影。"""

import asyncio
from contextlib import ExitStack, suppress
from email.message import Message
from hashlib import sha256
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import sys
from threading import Event
from time import monotonic, sleep, time_ns
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from passthrough import ProxyConfig, RelayError, open_upstream, relay_streams
from tui_messages import BODY_LIMIT, ModelResponseError, encode, same_json_value, passive_quota_headers
from tui_workspace_launch import HistoryReplay, _owned_dir, _owned_file, _project_history_dir


MODEL_HOST = 'api.anthropic.com'
MODEL_PATHS = (f'https://{MODEL_HOST}/v1/messages', f'https://{MODEL_HOST}/v1/messages?beta=true')


class DirectRejected(ValueError):
    """迟到或重复的许可不改变已经认领的模型结果。"""


def _proxy(url):
    target = urlsplit(url)
    if (target.scheme not in ('http', 'socks5', 'socks5h') or not target.hostname or not target.port
            or target.path or target.query or target.fragment):
        raise ValueError('账号直发缺少原上游代理')
    return ProxyConfig(target.scheme, target.hostname, target.port, unquote(target.username or ''),
                       unquote(target.password or ''))


def _cli_peer(actor, http):
    if http.client_address[0] != '127.0.0.1' or actor.process is None:
        return False
    source = f'0100007F:{http.client_address[1]:04X}'
    destination = f'0100007F:{http.server.server_port:04X}'
    try:
        rows = (line.split() for line in Path('/proc/net/tcp').read_text().splitlines()[1:])
        matches = [row[9] for row in rows if row[1:4] == [source, destination, '01']]
        if len(matches) == 1:
            expected = Path(f'socket:[{matches[0]}]')
            for descriptor in Path(f'/proc/{actor.process.pid}/fd').iterdir():
                with suppress(FileNotFoundError):
                    if descriptor.readlink() == expected:
                        return True
    except OSError:
        return False
    return False


async def _relay(http, proxy):
    async with asyncio.timeout(10):
        upstream_reader, upstream_writer = await open_upstream(proxy, MODEL_HOST, 443)
    try:
        http.send_response_only(200)
        http.end_headers()
        reader, writer = await asyncio.open_connection(sock=http.connection)
        await relay_streams(reader, writer, upstream_reader, upstream_writer, idle_timeout=120)
    finally:
        upstream_writer.close()
        with suppress(OSError):
            await upstream_writer.wait_closed()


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
        self.bearer = token_urlsafe(32)
        self.started = Event()
        self.step = None
        self.ticket = None
        self.http_ok = False
        self.transcript = self.request_id = None
        self.transcript_offset = 0
        self.opening_path = None
        self.read_opening = False
        self.tunnel_open = False
        self.tunnel_step = None
        self.projection = None
        self.proxy = None

    def bind_transcript(self, prepare, config, work, native_id):
        """绑定本进程实际使用的原生档案。@param prepare 原历史选择器。@param config 私有配置目录。
        @param work 已核验工作区。@param native_id 原绑定 UUID。@return 原选择器的启动结果。
        """
        selected = prepare(config, work, native_id)
        self.session_id = selected.native_id if isinstance(selected, HistoryReplay) else selected
        self.transcript = _project_history_dir(config, work) / (self.session_id + ".jsonl")
        return selected

    def opening_usage(self):
        """读取同一 CLI 本次 HTTPS 响应首帧的用量。@return 实测计数或空值。"""
        if not self.read_opening or not self.request_id or self.actor.process is None:
            return None
        try:
            with ExitStack() as stack:
                directory = _owned_dir(stack, self.opening_path.parent)
                with _owned_file(directory, self.opening_path.name) as source:
                    data = json.loads(source.read(1025))
            if (data["pid"] != self.actor.process.pid or data["request"] != self.request_id
                    or not isinstance(data["usage"], dict)):
                return None
            keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            usage = {key: data["usage"][key] for key in keys if key in data["usage"]}
            if ("input_tokens" in usage and "output_tokens" in usage
                    and all(type(n) is int and 0 <= n <= (1 << 53) - 1 for n in usage.values())):
                split = data["usage"].get("cache_creation")
                lifetimes = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
                if (isinstance(split, dict) and all(type(split.get(k)) is int and split[k] >= 0 for k in lifetimes)
                        and sum(split[k] for k in lifetimes) == usage.get("cache_creation_input_tokens")):
                    usage["cache_creation"] = {k: split[k] for k in lifetimes}
                return usage
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def thinking_progress(self, index, ordinal):
        """读取本次响应、同一块同一分片的上游进度。@return 供应商计数及可选显示方式。"""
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

    def permit(self, payload):
        """为当前主步骤认领唯一一次模型发送。@param payload 受管引擎事件。@return 回包票据。"""
        actor = self.actor
        if payload.get('url') not in MODEL_PATHS or not isinstance(payload.get('body'), str):
            raise DirectRejected('模型目标或正文不属于本步骤')
        body = json.loads(payload['body'])
        with actor.driver.lock, actor.changed:
            step, handle = self._current(sending=True)
            if step.claimed or not actor._main_request(body, handle):
                raise DirectRejected('模型输入不匹配或本步骤已取得许可')
            for key, expected in handle.direct_options.items():
                value = body.get(key)
                if key == 'output_config' and isinstance(value, dict):
                    value = {option: value[option] for option in expected if option in value}
                if not same_json_value(value, expected):
                    raise DirectRejected('原版模型请求缺少本轮核准的提供方参数')
            if (handle.kind == 'new' and actor.agent_offer is not None
                    and not actor.driver._valid_agent(actor.agent_offer, actor.identity[-1], actor.agent_messages)):
                raise DirectRejected('子代理的原工具已失效')
            self.proxy = _proxy(actor.driver.launcher.direct_proxy(handle.reservation))
            self.step, self.ticket = step, token_urlsafe(32)
            self.http_ok, self.projection = False, None
            self.request_id = None
            self.read_opening = False
            if self.opening_path is not None:
                # 即使提供方复用回执 ID，也只接受本次许可之后由本进程写出的开场。
                with suppress(OSError):
                    self.opening_path.unlink(missing_ok=True)
                    self.opening_path.with_name('flower-thinking-progress.json').unlink(missing_ok=True)
                    self.read_opening = True
            self.transcript_offset = 0
            if self.transcript is not None:
                with suppress(OSError):
                    self.transcript_offset = self.transcript.stat().st_size
            handle.body_source = 'interactive_cli'
            actor._claim_model_step(step)
            _audit('tui_direct_model_permitted', handle, step=step.native[1],
                   model_tools_count=len(body.get('tools') or []))
            return {'ticket': self.ticket}

    def connect(self, http):
        """仅已花费许可的原进程可以建立到账号代理的隧道。@param http 当前 CONNECT。@return 无。"""
        actor = self.actor
        http.close_connection = True
        with actor.changed:
            try:
                step, _ = self._current(sending=True)
                if (http.path != f'{MODEL_HOST}:443' or step is not self.step or not step.claimed
                        or self.tunnel_open or self.tunnel_step is step or not _cli_peer(actor, http)):
                    raise DirectRejected('直发隧道不属于原模型请求')
                proxy = self.proxy
                self.tunnel_open, self.tunnel_step = True, step
            except ValueError:
                http.send_error(403)
                return
        try:
            asyncio.run(_relay(http, proxy))
        except (OSError, RelayError, asyncio.IncompleteReadError):
            # 连接失败保留已花费的许可。CLI 的重试仍由引擎回调拒绝。
            return
        finally:
            with actor.changed:
                self.tunnel_open = False

    def response(self, payload):
        """消费同次 HTTPS 的状态回执。@param payload 引擎的状态及回包票据。@return 回执。"""
        actor = self.actor
        with actor.changed:
            step, handle = self._current()
            if self.ticket is None or payload.get('ticket') != self.ticket or step is not self.step:
                raise DirectRejected('直发 HTTP 状态不属于当前模型步骤')
            self.ticket = None
            status = payload.get('status')
            upstream = payload.get('requestId')
            request_id = upstream if isinstance(upstream, str) and re.fullmatch(r'req_[A-Za-z0-9]{1,124}', upstream) else None
            self.request_id = request_id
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
            if type(status) is int and 400 <= status < 600:
                actor.abort(ModelResponseError(status, b'', source='managed_oauth_http', quota_headers=handle.quota_headers))
            elif status == 200 and payload.get('streaming') is True:
                self.http_ok = True
                if getattr(handle, 'stream', False):
                    # 只有同次上游 200/SSE 才开放公开响应。注释不计入首输出或模型用量。
                    handle.upstream_sse_opened = True
                    handle.opening_usage_placeholder = not (self.read_opening and self.request_id)
                    actor._publish([b': upstream ready\n\n'])
            else:
                actor.abort(ModelResponseError(502, b'', source='local_provider_event'))
        return {}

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
        projection = self._observed(payload)
        if signed:
            projection.signed(payload['blocks'])
        else:
            projection.add(payload['chunk'])
        return {}

    def close_response(self, payload):
        """核对 CLI 的步骤结果后写入本地投影的终态。@param payload 已关联步骤结果。@return 无。"""
        self._observed(payload).finish(payload)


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

    def _emit(self, event, *, terminal=False):
        self.actor._observe(self.step, event)
        with self.actor.changed:
            if terminal:
                self.step.final = [_frame(event)]
                self.actor.changed.notify_all()
            else:
                self.actor._publish([_frame(event)])

    def _open(self):
        if not self.step.started:
            usage = self.opening = self.direct.opening_usage()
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
            self.stop = (chunk.get('stopReason'), chunk.get('usage'))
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
            if not fragment and count is None:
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
        event = self.usage_event
        split = self.direct._cache_split(event["usage"])
        if split is not None:
            event = {**event, "usage": {**event["usage"], "cache_creation": split}}
        return self.usage_prefix + _frame(event)

    def finish(self, result):
        reason, usage = result.get('reason'), result.get('usage')
        if (reason not in ({'tool_use'} if self.tools else {'end_turn', 'max_tokens', 'stop_sequence'})
                or self.stop != (reason, usage)
                or result.get('serverTools') != 0 or self.thinking or (self.saw_thinking and not self.saw_signed)
                or not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0
                    for key in ('input_tokens', 'output_tokens'))):
            raise ModelResponseError(502, b'', source='local_provider_event')
        matched = None
        if reason == 'stop_sequence':
            stops = self.handle.direct_options.get('stop_sequences', [])
            matched = result.get('stopSequence') or self.stop_sequence
            if matched is None and len(stops) == 1:
                # 原引擎只上报命中原因时，唯一提交的停止词就是上游命中的值。
                matched = stops[0]
            if matched not in stops or matched is None:
                raise ModelResponseError(502, b'', source='local_provider_event')
        answer = result.get('answer')
        if not self.tools and (not isinstance(answer, str) or self.text_digest.digest() != sha256(answer.encode()).digest()):
            raise ValueError('公开文本增量与官方步骤结果不符')
        self._open()
        closes = [{'type': 'content_block_stop', 'index': i} for i in self.indices]
        split = (self.opening or {}).get('cache_creation')
        if (split and 'cache_creation' not in usage
                and self.opening['cache_creation_input_tokens'] == usage.get('cache_creation_input_tokens')):
            usage = {**usage, 'cache_creation': split}
        event = {'type': 'message_delta', 'delta': {'stop_reason': reason, 'stop_sequence': matched}, 'usage': usage}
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
        else:
            self._emit(event)
        self._emit({'type': 'message_stop'}, terminal=True)
