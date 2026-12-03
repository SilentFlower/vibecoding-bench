"""用 1.5.20 的公开 stream-json 接口执行文本请求及原生历史续轮。"""
import hashlib
import json
import os
import signal
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass

from .contract import InputError
from .credentials import TOKEN_PATH, publish_access_document
from .headless_search import PERMISSIONS, _events
from .storage import private_dir

AGENT = '''---
name: flower-text-verification
description: 执行一次纯文本请求
mainAgent: true
subagent: false
tools: []
commandExecutionPolicy: "off"
inheritMcp: false
inheritCustomizations: false
---
'''
USAGE_KEYS = {'input_tokens': 'promptTokenCount', 'output_tokens': 'candidatesTokenCount',
    'thinking_tokens': 'thoughtsTokenCount', 'cache_read_tokens': 'cachedContentTokenCount',
    'total_tokens': 'totalTokenCount'}


class ProviderError(InputError):
    """原厂终态与 AGY_ERROR 相互确认的 HTTP 错误。"""

    def __init__(self, status):
        """保留结构化状态。@param status 已核验的 HTTP 状态。@return 无。"""
        super().__init__('official_cli_provider_error')
        self.status = status


@dataclass(frozen=True)
class NativeProgress:
    """同一原厂会话的已核验回合数和累计用量。"""

    conversation: str
    turns: int
    totals: dict[str, int]


def _add_text(digest, role, text):
    digest.update((json.dumps([role, text], ensure_ascii=False, separators=(',', ':')) + '\n').encode())


def text_request(value):
    """冻结完整的文本历史和当前用户输入。@param value 已核验提交。@return 提示、历史摘要与本轮摘要。"""
    body = value['body']
    policy = value['system_prompt_policy']
    generation = body.get('generationConfig', {})
    if ('contents' not in body or set(body) - {'contents', 'generationConfig'}
            or not isinstance(generation, dict) or set(generation) - {'temperature', 'topP', 'responseModalities'}
            or generation.get('responseModalities', []) not in ([], ['TEXT'])
            or policy['enabled'] or policy.get('user_reminder_index') is not None
            or value.get('gif_frames') or value.get('disable_safety_filtering') or value.get('full_egress')):
        raise InputError('official_cli_request_unsupported')
    # 温度和 topP 沿用旧协议的 native_default。maxOutputTokens 仍须由原厂真实执行。
    contents = body['contents']
    if not isinstance(contents, list) or not contents or len(contents) % 2 != 1:
        raise InputError('official_cli_request_unsupported')
    digest = hashlib.sha256()
    for index, turn in enumerate(contents):
        role = 'user' if index % 2 == 0 else 'model'
        if not isinstance(turn, dict) or set(turn) != {'role', 'parts'} or turn['role'] != role:
            raise InputError('official_cli_request_unsupported')
        parts = turn['parts']
        if not isinstance(parts, list) or len(parts) != 1:
            raise InputError('official_cli_request_unsupported')
        part = parts[0]
        if not isinstance(part, dict) or set(part) != {'text'} or not isinstance(part['text'], str) or not part['text'].strip():
            raise InputError('official_cli_request_unsupported')
        if index == len(contents) - 1:
            prior = digest.digest() if index else None
            prompt = part['text']
        _add_text(digest, role, part['text'])
    return prompt, prior, digest


def reply_history(digest, response):
    """把已核验模型正文计入历史摘要。@param digest 本轮摘要。@param response 原厂正文。@return 已完成历史身份。"""
    _add_text(digest, 'model', response)
    return digest.digest()


def _provider_status(stream, description):
    if stream is None or not isinstance(description, str):
        return None
    end = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, end - 65536))
    envelopes = [line[11:] for line in stream.read().splitlines() if line.startswith(b'AGY_ERROR: ')]
    if len(envelopes) != 1:
        return None
    try:
        value = json.loads(envelopes[0])
    except (UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(value, dict) and value.get('code_kind') == 'http' and value.get('short_error') == description:
        status = value.get('error_code')
        if type(status) is int and 400 <= status < 600:
            return status
    return None


def _relay(process, model, until, cancelled, emit, previous=None, stderr=None):
    conversation = None
    result = None
    received_text = False
    saw_error_step = False
    emitted = hashlib.sha256()
    for event in _events(process, until, cancelled):
        kind = event.get('event')
        if result is not None:
            raise InputError('official_cli_events_after_result')
        if kind == 'init':
            identity = event.get('conversation_id')
            if (conversation is not None or str(uuid.UUID(identity)) != identity or event['init']['model'] != model
                    or previous is not None and identity != previous.conversation):
                raise InputError('official_cli_identity_mismatch')
            conversation = identity
        elif kind in ('step_update', 'result'):
            item = event[kind]
            if not conversation or item.get('conversation_id') != conversation:
                raise InputError('official_cli_identity_mismatch')
            if kind == 'result':
                result = item
            elif item['step_type'] == 'tool':
                raise InputError('official_cli_unexpected_step')
            elif item['step_type'] == 'error_message':
                saw_error_step = True
            elif item['step_type'] == 'agent_response' and 'text_delta' in item:
                delta = item['text_delta']
                if not isinstance(delta, str):
                    raise InputError('official_cli_invalid_text')
                if delta:
                    received_text = True
                    emitted.update(delta.encode())
                    emit(conversation, {'candidates': [{'index': 0, 'content': {'role': 'model', 'parts': [{'text': delta}]}}]})
    remaining = until - time.monotonic()
    turns = previous.turns + 1 if previous else 1
    if remaining <= 0 or not result or result.get('num_turns') != turns:
        raise InputError('official_cli_result_unavailable')
    code = process.wait(timeout=remaining)
    if code == 3 and result['status'] == 'ERROR' and saw_error_step:
        if (status := _provider_status(stderr, result.get('error'))) is not None:
            raise ProviderError(status)
    # 原厂重试成功前会留下错误步骤。以本轮最终回执和实际退出码确认结果。
    if code or result['status'] != 'SUCCESS' or not received_text:
        raise InputError('official_cli_result_unavailable')
    response = result.get('response')
    if not isinstance(response, str) or hashlib.sha256(response.encode()).digest() != emitted.digest():
        raise InputError('official_cli_result_text_mismatch')
    usage = result.get('usage', {})
    counts = {target: usage.get(source) for source, target in USAGE_KEYS.items()}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise InputError('official_cli_invalid_usage')
    # 恢复后的原厂终态用量累计整个会话。网关只发布当前轮的实测差值。
    current = {key: count - (previous.totals[key] if previous else 0) for key, count in counts.items()}
    if any(count < 0 for count in current.values()):
        raise InputError('official_cli_usage_generation_mismatch')
    emit(conversation, {'usageMetadata': current})
    return NativeProgress(conversation, turns, counts), response


def run_generate(image, folder, model, snapshot, proxy, prompt, until, cancelled, emit, previous=None):
    """运行原厂文本轮并回传同会话文本和实测用量。
    @param image 封存原厂执行体。@param folder 请求私有目录。@param model 已准入模型。
    @param snapshot AT-only 快照。@param proxy 账号代理。@param prompt 单段文本。
    @param until 原单调截止。@param cancelled 原取消通知。@param emit 会话与 Gemini 投影接收方。
    @param previous 已核验的原生会话和累计进度。@return 原生进度及完整正文。
    """
    home = private_dir(folder / 'home')
    work = private_dir(folder / 'work')
    if previous:
        saved = home / '.gemini/antigravity-cli/conversations' / (previous.conversation + '.db')
        if not saved.is_file() or saved.is_symlink():
            raise InputError('official_cli_history_missing')
    agents = private_dir(work / '.agents' / 'agents')
    (agents / 'flower-text-verification.md').write_text(AGENT, encoding='utf-8')
    env = {'HOME': str(home), 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'TERM': 'dumb',
        'USER': 'agy-text', 'TMPDIR': str(folder), 'NO_PROXY': '127.0.0.1,localhost',
        'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
    remaining = until - time.monotonic()
    if cancelled.is_set() or remaining <= 0:
        raise InputError('request_cancelled' if cancelled.is_set() else 'request_deadline_exceeded')
    publish_access_document(home, snapshot)
    try:
        # stdin 只送本轮用户输入，原有角色与消息从已确认的原厂会话恢复。
        with tempfile.TemporaryFile(dir=folder) as stdin, tempfile.TemporaryFile(dir=folder) as stderr:
            stdin.write((json.dumps({'event': 'user', 'message': {'content': prompt}}, ensure_ascii=False) + '\n').encode())
            stdin.seek(0)
            command = [f'/proc/self/fd/{image}', '--agent', 'flower-text-verification', '--model', model,
                '--settings', json.dumps(PERMISSIONS),
                '--disable-slash-commands', '--output-format', 'stream-json', '-p', '',
                '--input-format', 'stream-json', '--print-timeout', str(max(1, int(remaining))) + 's']
            if previous:
                command.extend(['--conversation', previous.conversation])
            process = subprocess.Popen(command, cwd=work, env=env, stdin=stdin, stdout=subprocess.PIPE,
                stderr=stderr, pass_fds=(image,), start_new_session=True)
            try:
                return _relay(process, model, until, cancelled, emit, previous, stderr)
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                process.stdout.close()
    finally:
        (home / TOKEN_PATH).unlink(missing_ok=True)
