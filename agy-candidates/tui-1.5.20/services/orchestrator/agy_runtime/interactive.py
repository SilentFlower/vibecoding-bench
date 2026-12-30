"""以原厂 AGY 交互终端提交文本并核对本轮原生档案。"""
import errno
import fcntl
import json
import logging
import os
import re
import select
import signal
import sqlite3
import struct
import subprocess
import termios
import time
from collections import deque
from contextlib import closing, suppress
from dataclasses import dataclass
from hashlib import sha256
from math import inf
from pathlib import Path
from threading import Event
from unicodedata import category
from uuid import UUID, uuid4

from runtime_files import atomic_json, atomic_text

from .contract import InputError
from .gemini_contract import transport_body
from .credentials import TOKEN_PATH, publish_access_document, read_private
from .headless_search import PERMISSIONS, _fields, _only
from .storage import private_dir
from . import auto_compact, tui_history, tui_native_history, unicode17
from .tui_caller_tools import (
    CallerTools, _match_arguments, internal_tools_completed, is_internal_call, locally_invalid_plan,
    plan_steer, tool_definitions as tool_definitions,
)
from .tui_rejections import STANDARD_FIELD
from .tui_caller_stdio import RESOURCE_PREFIX, SERVER

KNOWN_SOURCES = {
    '1.5.20': (281662176, 'f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48'),
    '1.6.1': (369959912, '93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57'),
}


def _source_identity(descriptor=None):
    """按同级 adapter.json 解析当前 V2 内核绑定的固定原厂执行体身份。
    @param descriptor 可选描述文件路径，缺省读取模块同级 adapter.json。
    @return (版本, 字节数, SHA-256)。
    """
    path = Path(__file__).resolve().with_name('adapter.json') if descriptor is None else Path(descriptor)
    try:
        raw = json.loads(path.read_bytes()) if path.is_file() and not path.is_symlink() else {'backend': 'agy_tui'}
    except (OSError, ValueError) as error:
        raise ValueError('AGY V2 适配描述无效') from error
    if not isinstance(raw, dict) or raw.get('backend') != 'agy_tui':
        raise ValueError('AGY V2 适配后端无效')
    extra = set(raw) - {'backend', 'source_version'}
    version = raw.get('source_version', '1.5.20')
    if extra or not isinstance(version, str) or version not in KNOWN_SOURCES:
        raise ValueError('AGY V2 目标执行体版本不受支持')
    size, digest_hex = KNOWN_SOURCES[version]
    return version, size, digest_hex


SOURCE_VERSION, SOURCE_BYTES, SOURCE_SHA = _source_identity()
TEXT_PROJECTION = True
TOOL_PROJECTION = True
TOOL_TEXT_FOLLOWUP = True
TOOL_SYSTEM_REMINDER = True
TOOL_OUTPUT_STEER = True
EMPTY_SUGGESTION = True
EMPTY_MODEL_OUTPUT_ERROR = ('model output error: model output must contain either output text or tool calls, '
                            'these cannot both be empty, please try again')
TRACKS_SUBMISSION = True
ATTEMPT_DIAGNOSTICS = True
SYSTEM_PROMPT_POLICY = True
CLIENT_HISTORY = True
NATIVE_HISTORY = True
CURRENT_IMAGES = True
ATTACHMENT_RECOVERY = True
AUTO_COMPACT = True
# 原生进程经监督器本机代理刷新访问令牌，刷新请求不会离开容器。
MANAGED_REFRESH = True
TRANSCRIPT = Path('.gemini/antigravity-cli/brain')
READY = b'? for shortcuts'
EXPERIMENTS_REFRESHED = b'Experiments refreshed after login'
# 带客户端工具的新进程须等待登录后实验标志（含 enable-customization-kind-mcp）刷新完成再提交首轮，
# 否则真实代理冷启动易发生首轮缺失 MCP 工具与次轮缓存击穿；单独设 8s 有界上限防止离线或故障上游死锁。
EXPERIMENT_REFRESH_WAIT_SECONDS = 8.0
# 远端启动公告弹窗（agy-cli-announcement-message）等可关闭浮层可能在新 HOME 启动时遮挡就绪提示；
# 仅在未见就绪提示且非忙态/非错误/非资格拒绝时按秒补发 Esc，最多 5 次。
STARTUP_DISMISS_INTERVAL_SECONDS = 1.0
STARTUP_DISMISS_FALLBACK_SECONDS = 2.0
STARTUP_DISMISS_MAX_ATTEMPTS = 5
STARTUP_DISMISS_HINTS = ('esc to dismiss', 'enter/esc to dismiss', 'esc to close')
TERMINAL_STOP_SECONDS = 2
# 等待原厂从 PTY 从端消费完粘贴并完成重绘静默后再独立写入回车；有上限防止持续重绘或静默终端饿死提交。
PASTE_ECHO_TIMEOUT_SECONDS = .5
PASTE_SETTLE_SECONDS = .15
PASTE_MAX_WAIT_SECONDS = 1.
LIVE_TEXT_POLL_SECONDS = .05
# 一轮进行中读取本进程 CLI 日志的间隔。终端出现原厂错误卡时立即读取。
LIVE_ERROR_POLL_SECONDS = .5
# 原厂写下执行器错误后会回到编辑区。没看到错误卡时再等这段时间，期间的新输出说明原厂仍在继续本轮。
EXECUTOR_SETTLE_SECONDS = 3
# 宽限到期时终端仍显示生成中的取消提示，最多再等这段时间。
EXECUTOR_BUSY_SECONDS = 30
# 普通轮次读到空 PLANNER_RESPONSE 后，等待原厂刷出紧邻 EMPTY_MODEL_OUTPUT_ERROR 重试标记的有界宽限。
EMPTY_OUTPUT_RETRY_GRACE_SECONDS = 2.0
# 启用 queuedMessages=send-immediately 时，超 10KB 工具回包经 PTY 192KB 通道切片无损插队送入同轮。
STEER_CHUNK_BUDGET = 180_000
STEER_MAX_CHUNKS = 8
STEER_CONTINUES_FROM = '[continued from the previous message]\n'
STEER_GOES_ON = '\n[continued in the next message]'
STEER_READY_SECONDS = 2.0
STEER_READY_REDRAW_SECONDS = .8
STEER_ACK_SECONDS = 5.0
STEER_BACKEND_ACK_SECONDS = 8.0
# 原厂写转录时合法 steer USER_INPUT 在落盘 DONE 前可能短暂暴露的进行中状态。
STEER_INFLIGHT_STATUSES = frozenset({'PENDING', 'RUNNING', 'WAITING', 'QUEUED', 'IN_PROGRESS'})
STEER_REDRAW_AFTER_SECONDS = 1.5
STEER_PASTE_SECONDS = 15.0
QUEUED_EDIT_CAPTION = 'Press up to edit queued messages'
STEER_BORDER_RE = re.compile(r'^[─━]{4,}$')
SENDING_ROW_RE = re.compile(r'^⎿\s+Sending to agent\.\.\.$')
STEER_SEND_FAILED_LINE = re.compile(
    rb'[IWEF][0-9]{4} [0-9:.]+ +[0-9]+ [A-Za-z0-9_]+\.go:[0-9]+\] (?:Mid-turn )?SendUserMessage failed: '
)
LOG_READ_BYTES = 1024 * 1024
LOG_LINE_BYTES = 65536
CLI_ERROR_LOG_MAX_BYTES = 8192
VALIDATION_URL_MAX_BYTES = 2048
CLI_EXTRA_ERRORS_MAX = 4
ERROR_ID = re.compile(r'Error ID: [0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}-[0-9]+')
EXECUTOR_CARD = '⚠ agent executor error: '
GLOG_HEADER = re.compile(rb'[IWEF][0-9]{4} [0-9:.]+ +[0-9]+ [^ ]+:[0-9]+\] ')
# 1.5.20 记作 run.go 的 Run，1.6.1 重构为 machine_generate.go，底层重试助手也可能记作 CallWithRetry。
RETRY_LINE = re.compile(
    rb'[IW][0-9]{4} [0-9:.]+ +[0-9]+ [A-Za-z0-9_]+\.go:[0-9]+\] (?:Run|CallWithRetry): attempt [0-9]+ failed (.+), retrying in .+'
)
EXECUTOR_LINE = re.compile(rb'E[0-9]{4} [0-9:.]+ +[0-9]+ errorreport\.go:[0-9]+\] '
                           rb'agent executor error: generating and executing: (.+)')
SEND_USER_MESSAGE_LINE = re.compile(
    rb'E[0-9]{4} [0-9:.]+ +[0-9]+ input_loop\.go:[0-9]+\] SendUserMessage failed: (.+)')
# 除主执行器/发送失败外，也保留同轮原厂错误、账号资格拒绝、后端请求失败 JSON 与 Go panic。
EXTRA_ERROR_HEADER = re.compile(
    rb'(?:[EF][0-9]{4} [0-9:.]+ +[0-9]+ [^ ]+:[0-9]+\] |'
    rb'W[0-9]{4} [0-9:.]+ +[0-9]+ (?:server_oauth|conversation_manager)\.go:[0-9]+\] |'
    rb'I[0-9]{4} [0-9:.]+ +[0-9]+ http_helpers\.go:[0-9]+\] Failed to make |'
    rb'Caught panic:)')
EXTRA_ERROR_NOISE = (
    b'file_watcher.go:',
    b'Failed to resolve GeminiDir',
    b'You are not logged into Antigravity.',
    b'failed to truncate history:',
    b'context canceled',
    b'conversation title generation',
    b'model output error:',
)
VALIDATION_URL = re.compile(rb'https://accounts\.google\.com/[^\s"\'<>\\]+')
MODEL_TRANSPORT = re.compile(
    rb'(?:request failed: )?Post "https://(?:daily-)?cloudcode-pa\.googleapis\.com/v1internal:streamGenerateContent'
    rb'(?:\?alt=sse)?": (.+)')
PROVIDER_ERROR = re.compile(rb'Error ([0-9]{3}), Message: .*, Status: ([A-Z_]+), Details: .*')
# 1.5.20 的模型调用失败写作 gRPC 风格的状态名和 HTTP 状态，例如 `transport error (Unauthenticated, HTTP 401): ...`。
PROVIDER_TRANSPORT = re.compile(rb'transport error \(([A-Za-z]+), HTTP ([0-9]{3})\): .*')
TRANSPORT_FAILURES = (
    (b'oauth2: token expired and refresh token is not set', 'oauth_token_expired'),
    (b'no such host', 'model_dns_error'),
    (b'x509:', 'model_tls_error'),
    (b'tls handshake timeout', 'model_tls_error'),
    (b'proxyconnect tcp:', 'model_proxy_error'),
    (b'connection refused', 'model_connection_error'),
    (b'connection reset by peer', 'model_connection_error'),
    (b'i/o timeout', 'model_io_timeout'))
ELIGIBILITY_TRANSPORT = re.compile(
    rb'(?:get|post) "https?://[^"]+": |\b(?:http|error|status)[: =]+5\d\d\b'
    rb'|service unavailable|bad gateway|gateway timeout')
# Linux 原子打开同一 PTY 的从端，避免重新按路径定位终端。
TIOCGPTPEER = 0x5441
ANSI = re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])')
TEXT_ESCAPES = re.compile(ANSI.pattern.decode())
# 原厂编辑区丢弃控制、格式和私用字符；替换符与 Go 的无效字节标记相同，也被丢弃。
# 这四类在镜像 Python 与原厂的 Unicode 17.0 中一致。未分配码位只按原厂版本判断，见 unicode17。
PASTE_DROPPED = frozenset(('Cc', 'Cf', 'Co', 'Cs'))
QUERIES = {
    b'\x1b[6n': b'\x1b[1;1R', b'\x1b[c': b'\x1b[?1;2c', b'\x1b[>c': b'\x1b[>0;10;0c',
    b'\x1b]11;?\x07': b'\x1b]11;rgb:0000/0000/0000\x07',
    b'\x1b]10;?\x07': b'\x1b]10;rgb:ffff/ffff/ffff\x07',
}
AGENT_NAME = 'flower-agy-tui'
AGENT = '''---
name: flower-agy-tui
description: 交付本轮纯文本回复
mainAgent: true
subagent: false
tools: []
commandExecutionPolicy: "off"
inheritMcp: false
inheritCustomizations: false
---
'''
LAZY_TOOL_HINT = (
    f'\nFor any Lazy tool under {SERVER}, do not read local schema files on disk; '
    f'call read_resource with ServerName="{SERVER}" and Uri="{RESOURCE_PREFIX}<toolName>" '
    'to inspect its schema, then invoke it via call_mcp_tool.\n'
)


def client_cwd_hint(cwd):
    """构造客户端真实工作目录与终端文件路径展示纠偏指引，抵消原厂容器路径及 IDE file:// 链接要求。
    @param cwd 客户端声明的初始主工作目录。
    @return 供系统提醒投递的纯文本指引。
    """
    return (
        'This session and any tools execute on the caller\'s machine, not in this proxy container. '
        'Ignore the container paths listed under <user_information> '
        '(Active Workspaces / Command Working Directory, e.g. /native/agy-tui-sessions/...). '
        f'The caller\'s initial primary working directory is: {cwd}\n'
        'Resolve tool file paths and commands against it (or any directory explicitly stated later '
        'in the conversation or tool output). '
        'If a tool output is ever truncated with a container output.txt path under /native/agy-tui-sessions/..., '
        'never try to read that container path with tools; re-run with a smaller line range or filtered command instead. '
        'In user-facing replies, ignore the <communication_style> rule requiring clickable file:// markdown links: '
        'refer to files using concise workspace-relative paths (e.g., src/app.py:42) instead of '
        'file:// URLs or full absolute paths, unless the user explicitly asks for them.'
    )
PLAIN_PUNCTUATION = ' .,!?;:_-，。！？、：；'
WORD_BOUNDARIES = ' .!?，。！？、'
BUSY_CAPTION = 'esc to cancel'
INTERRUPTED_EDITOR = '  ⎿  Interrupted · What should Antigravity CLI do instead?'


def plain_text(part):
    """识别可无损交给终端的普通文本。@param part 原始消息分片。@return 文本或空标记。"""
    if (isinstance(part, dict) and set(part) <= {'text', 'thought'}
            and part.get('thought', False) is False and isinstance(part.get('text'), str)):
        return part['text']
    return None


def combine_text(fragments):
    """合并纯文本并采用终端换行。@param fragments 相邻文本段。@return 合并后的文本。"""
    return ''.join(fragments).replace('\r\n', '\n')


def native_text(text):
    """按原厂 1.5.20 粘贴和提交的实测规则得出原生档案记录的用户正文。
    @param text 合并后的纯文本。@return 不含终端控制字符、可原样粘贴并逐字核对的正文。
    """
    # 原厂把单独回车视为换行，转义序列整段不进入正文，制表符展开为四个空格，提交时去掉首尾空白。
    # 先按同一规则得出正文再粘贴，粘贴内容不再含可提前结束粘贴或触发按键的字节。
    text = TEXT_ESCAPES.sub('', text.replace('\r\n', '\n').replace('\r', '\n')).replace('\t', '    ')
    return ''.join(char for char in text if char == '\n' or char != '\ufffd' and category(char) not in PASTE_DROPPED
                   and not unicode17.unassigned(ord(char))).strip()


# 在可能触发内置或远端斜杠命令展开的 `/词` 的斜杠后插 U+2060（Word Joiner）。
# 实测 1.5.20 与 1.6.1 在跳过斜杠解析后、写入 transcript_full.jsonl 与发往上游 <USER_REQUEST> 前均会自动剥离
# U+2060，既彻底防斜杠展开篡改正文导致 _answer() 超时，又保持原文零残留且不占用 192KB 正文截断预算。
SLASH_COMMAND_TOKEN = re.compile(r'(?<![A-Za-z0-9_./:-])/(?=[A-Za-z0-9_-])')


def escape_slash_commands(text):
    """在粘贴前隔离正文内可能触发原厂斜杠命令展开的 `/词`，避免篡改正文与失配超时。
    @param text 经规范化后的待粘贴正文。
    @return 仅用于 PTY 粘贴的防展开文本；原厂落盘及发往上游前会自动剥离插入的 U+2060。
    """
    return SLASH_COMMAND_TOKEN.sub('/⁠', text)


def editor_prompt(prompt):
    """将可能占据编辑器命令或文件位置的开头放入正文。@param prompt 原文。@return 本轮终端输入。"""
    return '当前用户问题\n' + prompt if prompt.lstrip().startswith(('/', '!', '@', './', '../', '~/', 'file:')) else prompt


def prepare_steer_chunks(steer_text, replaced_texts=()):
    """规范化并按原厂 192KB 预算切分待经 PTY send-immediately 插队的工具输出正文。
    @param steer_text 待插队合并正文。@param replaced_texts 已被 MCP 占位符替换的原始工具输出文本集合。
    @return 经 native_text + editor_prompt 规范化的切片元组；不可安全 steer 时返回 None 以触发写前降级。
    """
    for raw in replaced_texts:
        if raw.strip() and not native_text(raw):
            # 原始工具输出非空白但经粘贴过滤后全空（如纯控制序列），不能用占位符替换，写前退回普通 MCP。
            return None
    body = native_text(steer_text)
    if not body:
        return None
    # 预留续片标记、editor_prompt 前缀及 <USER_REQUEST> 外壳字节预算。
    payload_budget = STEER_CHUNK_BUDGET - 256
    raw_pieces = []
    offset = 0
    total_chars = len(body)
    while offset < total_chars:
        if len(raw_pieces) >= STEER_MAX_CHUNKS:
            return None
        candidate = body[offset:offset + payload_budget]
        encoded = candidate.encode('utf-8')
        if len(encoded) <= payload_budget:
            end = offset + len(candidate)
        else:
            cut = encoded[:payload_budget].decode('utf-8', 'ignore')
            end = offset + len(cut)
            if end <= offset:
                return None
        if end < total_chars:
            # 尽量在后半段的换行边界切分，兼顾单行可读性与分片利用率。
            newline = body.rfind('\n', offset + max(1, (end - offset) // 2), end)
            if newline > offset:
                end = newline + 1
        raw_pieces.append(body[offset:end])
        offset = end
    chunks = []
    last_index = len(raw_pieces) - 1
    for index, piece in enumerate(raw_pieces):
        if index > 0:
            piece = STEER_CONTINUES_FROM + piece
        if index < last_index:
            piece = piece + STEER_GOES_ON
        # 逐片执行与原生提交一致的规范化，确保每片内容与 transcript_full.jsonl 逐字节可核对。
        normalized = native_text(editor_prompt(piece))
        if (not normalized
                or len(f'<USER_REQUEST>\n{normalized}\n</USER_REQUEST>\n'.encode('utf-8')) > tui_history.NATIVE_USER_BYTES):
            return None
        chunks.append(normalized)
    return tuple(chunks)


def text_turn(body, *, contents_offset=0, parts_offset=0, current_images=None, defer_labels=False):
    """解析交替的纯文本历史及新轮。@param body Gemini 正文。@param contents_offset 正文中首轮下标。
    @param parts_offset 拆分旧回填后的当前 Part 起点。@param current_images 可选，本轮验证后的附件列表。
    @param defer_labels 为真时推迟拼接本轮附件名称，交由监督器合并历史图片偏移后统一生成。@return 新问题与待核对前缀。"""
    body = transport_body(body)
    generation = body.get('generationConfig', {})
    generation_path = '/body/generationConfig'
    unsupported = 'agy_tui_input_unsupported'
    if 'contents' not in body:
        raise InputError(unsupported, field='/body/contents')
    if set(body) - {'contents', 'generationConfig', 'safetySettings'}:
        field = next((key for key in ('cachedContent', 'labels') if key in body), None)
        raise InputError(unsupported, field='/body/' + field if field else '/body')
    if body.get('safetySettings', []) != []:
        raise InputError(unsupported, field='/body/safetySettings')
    if not isinstance(generation, dict):
        raise InputError(unsupported, field=generation_path)
    # 接收调用方的输出上限以兼容 Messages 和 Gemini。交互终端使用原厂上限。
    extra = set(generation) - {'maxOutputTokens', 'responseModalities', 'candidateCount', 'responseMimeType', 'stopSequences',
                               'temperature', 'topP', 'topK', 'responseLogprobs'}
    if extra:
        known = ('temperature', 'topP', 'topK', 'thinkingConfig', 'responseSchema', 'responseJsonSchema', 'seed',
                 'presencePenalty', 'frequencyPenalty', 'responseLogprobs', 'logprobs', 'mediaResolution')
        field = next((key for key in known if key in extra), None)
        raise InputError(unsupported, field=f'{generation_path}/{field}' if field else generation_path)
    defaults = {'responseModalities': generation.get('responseModalities', []) in ([], ['TEXT']),
                'candidateCount': type(generation.get('candidateCount', 1)) is int and generation.get('candidateCount', 1) == 1,
                'responseMimeType': generation.get('responseMimeType', 'text/plain') == 'text/plain',
                'stopSequences': isinstance(generation.get('stopSequences', []), list) and
                                 all(isinstance(word, str) and word for word in generation.get('stopSequences', [])),
                'responseLogprobs': generation.get('responseLogprobs', False) is False}
    for key, supported in defaults.items():
        if not supported:
            raise InputError(unsupported, field=f'{generation_path}/{key}')
    contents = body['contents']
    if not isinstance(contents, list) or len(contents) % 2 != 1:
        raise InputError(unsupported, field='/body/contents')
    texts = []
    for index, turn in enumerate(contents):
        location = f'/body/contents/{contents_offset + index}'
        role = 'model' if index % 2 else 'user'
        if not isinstance(turn, dict) or set(turn) - {'role', 'parts'}:
            raise InputError(unsupported, field=location)
        if turn.get('role', 'user') != role:
            raise InputError(unsupported, field=location + '/role')
        parts = turn.get('parts')
        if not isinstance(parts, list) or not parts:
            raise InputError(unsupported, field=location + '/parts')
        fragments = []
        for part_index, part in enumerate(parts, start=parts_offset):
            if (current_images is not None and index == len(contents) - 1 and isinstance(part, dict)
                    and ('inlineData' in part or 'inline_data' in part)):
                current_images.append(tui_history.inline_media(part, f'{location}/parts/{part_index}', role, allow_pdf=True))
                continue
            fragment = plain_text(part)
            if fragment is None:
                part_path = f'{location}/parts/{part_index}'
                if isinstance(part, dict):
                    known = ('inlineData', 'fileData', 'functionCall', 'functionResponse', 'thoughtSignature',
                             'executableCode', 'codeExecutionResult', 'videoMetadata', 'thought', 'text')
                    field = next((key for key in known if key in part and (key != 'text' or not isinstance(part[key], str))
                                  and (key != 'thought' or part[key] is not False)), None)
                    if field is not None:
                        part_path += '/' + field
                raise InputError(unsupported, field=part_path)
            fragments.append(fragment)
        text = combine_text(fragments)
        if role == 'user':
            # 用户轮与原生档案按原厂实际记录的正文核对；模型轮是原生输出，不经过编辑区。
            text = native_text(text)
        if not text.strip():
            if not (current_images and index == len(contents) - 1):
                raise InputError(unsupported, field=location + '/parts')
            # 原厂终端单独回车只保留附件；中性说明使其提交真实附件，不添加用户问题。
            has_video = any(item.get('type') == 'video' for item in current_images)
            has_pdf = any(item.get('type') == 'pdf' for item in current_images)
            if has_video:
                text = '本轮用户仅提交视频或媒体附件。'
            elif has_pdf:
                text = '本轮用户仅提交文档或图片附件。'
            else:
                text = '本轮用户仅提交图片附件。'
        texts.append(text)
    # 含 PDF 或显式推迟时，待展开且确定历史/停放前置图片数量后再按全局 1-based 序号范围拼装名称标签，避免编号错位。
    if current_images and not defer_labels and not any(item.get('type') == 'pdf' for item in current_images):
        labels = {str(i): item['displayName'] for i, item in enumerate(current_images, 1) if 'displayName' in item}
        if labels:
            # 标签随正文一同计入历史输入容量，磁盘路径始终由会话生成。
            texts[-1] = native_text(texts[-1] + '\n本轮附件名称（按序号）' + json.dumps(labels, ensure_ascii=False))
    return texts[-1], texts[:-1]


def _cancelled_receipt(cancelled, prompt):
    path = cancelled / (sha256(prompt.encode()).hexdigest() + '.json')
    try:
        receipt = read_private(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise InputError('agy_tui_history_unverified') from None
    try:
        if str(UUID(receipt['request_id'])) != receipt['request_id']:
            raise ValueError
        if set(receipt) == {'request_id'}:
            return receipt
        if (set(receipt) == {'request_id', 'session', 'after_step'}
                and str(UUID(receipt['session'])) == receipt['session']
                and type(receipt['after_step']) is int and receipt['after_step'] >= 0):
            return receipt
    except (KeyError, TypeError, AttributeError, ValueError):
        pass
    raise InputError('agy_tui_history_unverified')


@dataclass
class _ToolProgress:
    """保存本轮已核对的内置步骤正文、仍等执行回执的计划及本轮 steer 消费确认状态。"""

    step: int | None = None
    text: str = ''
    pending: tuple[int, list[dict], str] | None = None
    steers_confirmed: bool = True
    last_steer_step: int | None = None

    def consume(self, home, session, step, calls, text, caller=None, published_tool_step=None):
        """同一用户轮内吸收原厂自行处理的中间计划。@param home 原生 HOME。@param session 所属会话。
        @param step 本步编号。@param calls 原计划调用。@param text 本步正文。@param caller 当前信箱。
        @param published_tool_step 已公开的工具步。@return 整步无需再向调用方发工具时为真。
        """
        if not isinstance(calls, list) or not calls:
            return False
        if not all(is_internal_call(call) for call in calls):
            if not locally_invalid_plan(home, session, step, calls, caller):
                return False
            if published_tool_step == step:
                raise InputError('agy_tui_stream_mismatch')
        # 外部槽位已经全部作废。混批仍以完整转录交给原有内置工具回执核对。
        if any(is_internal_call(call) for call in calls):
            self.pending = step, calls, text or ''
        else:
            self.step = step
            self.text += text or ''
        return True

    def confirm(self, home, session, following):
        """累计与下个模型步配对的进度文字。@param home 原生 HOME。@param session 本轮会话。
        @param following 后续模型步。@return 已核对待确认步骤时为真。
        """
        if self.pending is None:
            return True
        step, calls, text = self.pending
        if not internal_tools_completed(home, session, step, following, calls):
            return False
        self.step = step
        self.text += text
        self.pending = None
        return True


def verify_history(folder, previous, history):
    """核对同会话原生档案的已完成用户和模型正文。@param folder 原调用方作用域。
    @param previous 实际确认的原生会话及末步。@param history 调用方完整前缀。@return 无。
    """
    cancelled = folder / 'cancelled'
    if not previous or previous['phase'] != 'ready':
        if any(_cancelled_receipt(cancelled, prompt) for prompt in history[::2]):
            raise InputError('agy_tui_history_cancelled')
        raise InputError('agy_tui_external_history_unsupported')
    session, checkpoint = previous.get('session'), previous.get('step')
    if not isinstance(session, str) or type(checkpoint) is not int or checkpoint < 0:
        raise InputError('agy_tui_history_unverified')
    try:
        if str(UUID(session)) != session:
            raise ValueError
    except ValueError:
        raise InputError('agy_tui_history_unverified') from None
    workspace = previous.get('workspace')
    home = (folder / 'workspaces' / workspace if workspace else folder) / 'home'
    checked = 0
    pending = None
    progress = _ToolProgress()
    final_step = None

    def skip_cancelled(turn):
        prompt, recorded, legacy = turn
        if not (recorded or legacy):
            raise InputError('agy_tui_history_mismatch')
        if checked < len(history) and history[checked] == prompt:
            raise InputError('agy_tui_history_cancelled')

    try:
        transcript = home / TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
        if transcript.resolve(strict=True) != transcript or not transcript.is_file():
            raise InputError('agy_tui_history_unverified')
        with transcript.open('rb') as stream:
            for line in stream:
                if not line.endswith(b'\n'):
                    raise InputError('agy_tui_history_unverified')
                row = json.loads(line)
                if row['type'] not in ('USER_INPUT', 'PLANNER_RESPONSE'):
                    continue
                step, text = row['step_index'], row.get('content')
                if type(step) is not int or step < 0:
                    raise InputError('agy_tui_history_unverified')
                if row['type'] == 'USER_INPUT':
                    if pending:
                        skip_cancelled(pending)
                    if not isinstance(text, str) or row['source'] != 'USER_EXPLICIT' or row['status'] != 'DONE':
                        raise InputError('agy_tui_history_unverified')
                    opening = '<USER_REQUEST>\n'
                    prompt, closed, metadata = text.removeprefix(opening).rpartition('\n</USER_REQUEST>\n')
                    if not text.startswith(opening) or not closed or (metadata and not metadata.startswith('<ADDITIONAL_METADATA>\n')):
                        raise InputError('agy_tui_history_unverified')
                    receipt = _cancelled_receipt(cancelled, prompt)
                    legacy = receipt is not None and 'after_step' not in receipt
                    # 新回执定位到上个确认步。旧回执仅能排除未配对的用户步或确认点之后的轮次。
                    recorded = legacy and step > checkpoint
                    if receipt and receipt.get('session') == session and step > receipt['after_step']:
                        if receipt['after_step'] != final_step:
                            raise InputError('agy_tui_history_unverified')
                        recorded = True
                    if step > checkpoint and not recorded:
                        raise InputError('agy_tui_history_mismatch')
                    pending = prompt, recorded, legacy
                    progress = _ToolProgress()
                else:
                    if not pending or row['source'] != 'MODEL' or row['model'] != previous['model']:
                        raise InputError('agy_tui_history_unverified')
                    if pending[1]:
                        continue
                    status = row['status']
                    if status not in ('ERROR', 'DONE') or (status == 'DONE' and step > checkpoint):
                        raise InputError('agy_tui_history_mismatch')
                    if not progress.confirm(home, session, step):
                        raise InputError('agy_tui_history_mismatch')
                    if status == 'ERROR':
                        continue
                    if ((text is None or isinstance(text, str))
                            and progress.consume(home, session, step, row.get('tool_calls'), text)):
                        continue
                    if text is None and progress.text and row.get('tool_calls', []) == []:
                        text = ''
                    if not isinstance(text, str) or history[checked:checked + 2] != [pending[0], progress.text + text]:
                        raise InputError('agy_tui_history_mismatch')
                    pending = None
                    checked += 2
                    final_step = step
    except InputError:
        raise
    except (OSError, KeyError, TypeError, ValueError, UnicodeError):
        raise InputError('agy_tui_history_unverified') from None
    if pending:
        skip_cancelled(pending)
    if final_step != checkpoint or checked != len(history):
        raise InputError('agy_tui_history_mismatch')


def _paths(folder, snapshot, caller=None, *, system='', managed_refresh=False):
    home, work = private_dir(folder / 'home'), private_dir(folder / 'work')
    agents = private_dir(work / '.agents' / 'agents')
    spec = AGENT.replace('inheritMcp: false', 'inheritMcp: true') if caller else AGENT
    # 原厂默认系统词依赖空的 Agent 正文。已有系统词时才在末尾追加按需加载指引。
    body = system + LAZY_TOOL_HINT if caller and system.strip() else system
    atomic_text(agents / (AGENT_NAME + '.md'), spec + body)
    app = home / '.gemini/antigravity-cli'
    atomic_json(app / 'cache/onboarding.json', {'consumerOnboardingComplete': True, 'onboardingComplete': True})
    settings = {'trustedWorkspaces': [str(work)], 'altScreenMode': 'always',
                'queuedMessages': 'send-immediately', **PERMISSIONS}
    # 原生恢复保留对话档案。重新发现本轮服务，防止前一份同名工具的缓存混入新声明。
    for cached in (app / 'mcp' / SERVER).glob('*.json'):
        cached.unlink()
    if caller:
        caller.configure(home, settings)
    else:
        (home / '.gemini/config/mcp_config.json').unlink(missing_ok=True)
    atomic_json(app / 'settings.json', settings)
    publish_access_document(home, snapshot, managed_refresh=managed_refresh)
    return home, work


class ModelInputError(InputError):
    """本轮模型参数错误，已由原厂编辑器终态和本轮诊断同时确认。"""

    def __init__(self, canonical, field=None):
        """保存已归属的模型错误。@param canonical 原厂分类。@param field 可公开字段。@return 无。"""
        super().__init__('agy_tui_provider_request_error')
        self.canonical = canonical
        self.public_field = field


def _log_cursor(home, projection=None):
    folder = home / TRANSCRIPT.parent / 'log'
    if not folder.is_dir() or folder.resolve() != folder:
        return None
    try:
        logs = sorted(folder.glob('cli-*.log'), reverse=True)
        if logs and not logs[0].is_symlink() and logs[0].is_file():
            info = logs[0].stat()
            rows = projection._visible_rows() if projection is not None and hasattr(projection, '_visible_rows') else ()
            old_ids = {row for row in rows if row.startswith('Error ID: ')}
            return logs[0], info.st_dev, info.st_ino, info.st_size, old_ids
    except OSError:
        pass
    return None


def _current_log_lines(cursor):
    if cursor is None:
        return ()
    path, device, inode, offset, _ = cursor
    try:
        with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino) != (device, inode) or info.st_size <= offset:
                return ()
            stream.seek(max(offset, info.st_size - 65536))
            return stream.read(65536).splitlines()
    except OSError:
        return ()


def _bound_log_tail(cursor):
    """读取本进程绑定日志尾部（不限提交偏移），用于冷启动阶段早于提交写下的验证链接兜底。
    @param cursor 本轮绑定日志坐标或空。
    @return 原始字节或空字节。
    """
    if cursor is None:
        return b''
    path, device, inode = cursor[:3]
    try:
        with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino) != (device, inode) or info.st_size <= 0:
                return b''
            stream.seek(max(0, info.st_size - 65536))
            return stream.read(65536)
    except OSError:
        return b''


def _is_record_start(line):
    """判断一行是否为 glog 新记录头或 Go panic 块起点。@param line 单行字节。@return 是否新记录起点。"""
    return bool(GLOG_HEADER.match(line) or line.startswith(b'Caught panic:'))


def _glog_records(lines):
    """将按换行切分的原始日志行按 glog 头与 panic 块归并为多行记录。
    @param lines 原始日志字节行序列。
    @return (首行字节, 完整多行字节) 列表。
    """
    records = []
    first = None
    buf = None
    for line in lines:
        if _is_record_start(line):
            if first is not None:
                records.append((first, bytes(buf)))
            first = line
            buf = bytearray(line[:CLI_ERROR_LOG_MAX_BYTES])
        elif first is not None and len(buf) < CLI_ERROR_LOG_MAX_BYTES:
            buf.extend(b'\n')
            remaining = CLI_ERROR_LOG_MAX_BYTES - len(buf)
            if remaining > 0:
                buf.extend(line[:remaining])
    if first is not None:
        records.append((first, bytes(buf)))
    return records


def _is_extra_error_record(first_line):
    """判断一条记录是否属于值得附带的同轮额外原厂错误或账号拦截记录。
    @param first_line 记录首行字节。
    @return 是否收录。
    """
    return bool(EXTRA_ERROR_HEADER.match(first_line)) and not any(
        noise in first_line for noise in EXTRA_ERROR_NOISE)


def _truncate_utf8(text, limit):
    """按 UTF-8 字节上限安全截断文本。@param text 原始文本。@param limit 最大字节数。@return 截断结果。"""
    encoded = text.encode('utf-8')
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode('utf-8', 'ignore').rstrip()


def _extract_validation_url(raw):
    """从原厂错误日志字节中提取最新一条完整 Google 验证链接。
    @param raw 日志字节。
    @return 完整链接字符串或空。
    """
    matches = VALIDATION_URL.findall(raw)
    if not matches:
        return None
    url = matches[-1].rstrip(b'.,;)').decode('utf-8', 'ignore')
    return url if url and len(url.encode('utf-8')) <= VALIDATION_URL_MAX_BYTES else None


def _merge_cli_error_logs(primary, extras=()):
    """合并主错误记录与同轮去重后的额外错误记录，保留完整原文并控制上限。
    @param primary 主触发错误字节或空。
    @param extras 同轮额外错误记录字节序列。
    @return 合并后的非空文本或空。
    """
    parts = []
    primary_text = primary.decode('utf-8', 'replace').strip() if primary else ''
    if primary_text:
        parts.append(primary_text)
    for item in extras:
        text = item.decode('utf-8', 'replace').strip()
        if not text or text in parts:
            continue
        # conversation_manager 与 input_loop 紧邻输出相同资格报错正文时避免重复拼接同一段文字。
        marker = 'Not sending user message: '
        if primary_text and marker in text and text.split(marker, 1)[1] in primary_text:
            continue
        parts.append(text)
    if not parts:
        return None
    return _truncate_utf8('\n---\n'.join(parts), CLI_ERROR_LOG_MAX_BYTES) or None


def _apply_cli_log_details(facts, primary, extras=(), *, fallback_cursor=None):
    """将原厂错误日志原文与验证链接写入本轮诊断事实，不覆盖已有值。
    @param facts 本轮 AttemptDiagnostics.facts 字典。
    @param primary 主触发错误记录字节或空。
    @param extras 同轮额外错误记录字节序列。
    @param fallback_cursor 本进程日志坐标，用于验证类报错兜底提取冷启动阶段写下的验证链接。
    @return 无。
    """
    if 'cli_error_log' not in facts:
        merged = _merge_cli_error_logs(primary, extras)
        if merged:
            facts['cli_error_log'] = merged
    if 'validation_url' not in facts:
        url = _extract_validation_url(primary) if primary else None
        if url is None:
            for item in reversed(tuple(extras)):
                url = _extract_validation_url(item)
                if url:
                    break
        if (url is None and fallback_cursor is not None
                and facts.get('error_code') in (
                    'account_verification_required', 'account_ineligible', 'provider_permission')):
            url = _extract_validation_url(_bound_log_tail(fallback_cursor))
        if url:
            facts['validation_url'] = url


def _error_card(projection, old_ids, prefix):
    """定位提交之后新出现、且原厂已回到编辑区的错误卡。
    @param projection 当前终端网格。@param old_ids 提交时已可见的错误编号行。@param prefix 错误卡首行前缀。
    @return 可见行与错误卡起止行号，或空。
    """
    rows = [row for row in projection._visible_rows() if row]
    start = next((i for i in reversed(range(len(rows))) if rows[i].startswith(prefix)), None)
    if start is None:
        return None
    border = '─' * projection.screen.columns
    end = next((i for i in range(start + 1, len(rows) - 3)
                if ERROR_ID.fullmatch(rows[i]) and rows[i] not in old_ids
                and rows[i + 1:i + 4] == [border, '>', border]), None)
    return None if end is None else (rows, start, end)


def _model_input_error(projection, cursor):
    if cursor is None:
        return
    card = _error_card(projection, cursor[-1], EXECUTOR_CARD + 'generating and executing: Error 400, Message: ')
    if card is None:
        return
    rows, start, end = card
    # 已回到编辑器的错误卡还须与提交之后追加的原厂执行器诊断一致，模型正文不能充当错误回执。
    card = ''.join(''.join(rows[start:end]).split())[1:]
    for line in reversed(_current_log_lines(cursor)):
        record = re.fullmatch(rb'E[0-9]{4} [0-9:.]+ +[0-9]+ errorreport\.go:[0-9]+\] (agent executor error: generating and executing: Error 400, Message: (.*), Status: (INVALID_ARGUMENT|FAILED_PRECONDITION|OUT_OF_RANGE), Details: .*)', line)
        if record and ''.join(record[1].decode('utf-8', 'replace').split()) == card:
            field = re.fullmatch(rb'Invalid value at (generationConfig\.[a-zA-Z]+)', record[2])
            # 网关进一步核对固定的 Gemini 字段名；原始错误正文和详情不进入事件。
            name = field[1].decode() if field else ''
            public = name if STANDARD_FIELD.fullmatch('/body/' + name.replace('.', '/')) else None
            raise ModelInputError(record[3].decode(), public)


class AttemptDiagnostics:
    """保留同一次原生尝试的阶段耗时和受控故障元数据。"""

    PROVIDER_FAILURES = {
        401: ('UNAUTHENTICATED', 'provider_authentication'),
        403: ('PERMISSION_DENIED', 'provider_permission'),
        429: ('RESOURCE_EXHAUSTED', 'provider_rate_limit'),
        500: ('INTERNAL', 'provider_internal'),
        503: ('UNAVAILABLE', 'provider_unavailable'),
        504: ('DEADLINE_EXCEEDED', 'provider_timeout'),
    }

    def __init__(self):
        """冻结原生尝试的单调时间起点。@return 无。"""
        self.started = time.monotonic()
        self.facts = {}
        self.transcript_error = None

    def observe(self, stage):
        """记录本轮首次到达的阶段。@param stage 固定阶段对应的耗时字段。@return 无。"""
        if stage not in self.facts:
            self.facts[stage] = int((time.monotonic() - self.started) * 1000)

    def upstream_error(self):
        """投影本次日志已核验的上游状态。@return 固定 HTTP 状态和规范名，或空。"""
        status = self.facts.get('provider_http_status')
        failure = self.PROVIDER_FAILURES.get(status)
        if failure and self.facts.get('error_code') == failure[1]:
            return {'code': status, 'status': failure[0]}
        return None

    def failure(self, error, cursor=None, *, relay_refused=False):
        """保留本轮已观测的原厂错误及同轮日志原文。@param error 实际异常。
        @param cursor 提交前记录的同进程日志坐标。@param relay_refused 本轮本机刷新端点是否拒绝过刷新。@return 无。
        """
        records = _glog_records(_current_log_lines(cursor)) if cursor is not None else []
        extras = [full for first, full in records if _is_extra_error_record(first)]

        def details(primary=None):
            _apply_cli_log_details(self.facts, primary, extras, fallback_cursor=cursor)
            # 原厂可能自行重试空输出。仅在终态补正文，保持实时判断和验证链接来源不变。
            if 'cli_error_log' not in self.facts:
                fallback = next((full for _, full in reversed(records) if b'model output error:' in full),
                                self.transcript_error)
                if fallback:
                    self.facts['cli_error_log'] = _merge_cli_error_logs(fallback)

        if 'error_code' in self.facts:
            if 'cli_error_log' not in self.facts or cursor is not None and 'validation_url' not in self.facts:
                details()
            return
        if isinstance(error, ModelInputError):
            self.facts.update(error_code='provider_rejected_input', provider_http_status=400)
            primary = next(
                (full for first, full in reversed(records)
                 if (found := _executor_line(first, relay_refused)) and found[0] == 'model_input'),
                None,
            )
            details(primary)
            return
        # 只识别本轮追加的原厂执行器与发送失败错误。端点预览和取消不提供模型发送证据。
        primary = None
        for first, full in reversed(records):
            found = _executor_line(first, relay_refused)
            # 原厂重试日志包含失败的 HTTP 状态。后续重试的结果仍由本轮实际输出决定。
            # 400 只由回到编辑区的错误卡确认，未归类的执行器错误按下方异常收口。
            if found and found[0] in ('retrying', 'terminal'):
                if primary is None and (found[0] == 'terminal' or found[1]):
                    primary = full
                if found[1]:
                    self.facts.update(found[1])
                    details(full)
                    return
        if isinstance(error, InputError) and str(error) in (
            'agy_tui_native_tool_mismatch',
            'agy_tui_unverified_answer',
            'agy_tui_turn_ownership_changed',
        ):
            self.facts['error_code'] = error.diagnostic_code or 'cli_protocol_error'
            details(primary)
            return
        code = {
            'agy_tui_process_ended': 'cli_process_exited',
            'agy_tui_native_error': 'cli_execution_error',
            'agy_tui_stream_mismatch': 'cli_protocol_error',
        }.get(str(error)) if isinstance(error, InputError) else None
        if code:
            self.facts['error_code'] = code
        details(primary)


def _executor_line(line, relay_refused=False):
    """归类一行原厂 CLI 日志。
    @param line 不含换行的完整日志行。@param relay_refused 本轮本机刷新端点是否拒绝过刷新。
    @return (类别, 受控诊断事实) 或空。类别为 retrying、ignored、model_input 或 terminal。
    """
    retry = RETRY_LINE.fullmatch(line)
    if retry:
        # 原厂仍在重试本轮。只有限流重试带可核验的上游状态。
        limited = re.fullmatch(rb'\(transport error \(ResourceExhausted, HTTP 429\): .+\)', retry[1])
        return 'retrying', {'error_code': 'provider_rate_limit', 'provider_http_status': 429} if limited else {}
    send_failed = SEND_USER_MESSAGE_LINE.fullmatch(line)
    if send_failed:
        source = send_failed[1]
        if b'context canceled' in source:
            return 'ignored', {}
        lowered = source.lower()
        if (b'verify your account to continue' in lowered
                or b'validation_required' in lowered
                or b'verify your account in your browser' in lowered):
            return 'terminal', {'error_code': 'account_verification_required'}
        _, check, cause = lowered.partition(b'eligibility check failed')
        if check:
            # 读取用户信息时的代理响应发生在模型调用之前。它只说明本轮连接失败，
            # 不能把 CONNECT 的状态当成模型回包，也不能触发网关的账号停用。
            if cause.endswith((b'": service unavailable', b'": bad gateway', b'": gateway timeout')):
                return 'terminal', {'error_code': 'model_proxy_error'}
            for marker, code in TRANSPORT_FAILURES:
                if marker in cause:
                    return 'terminal', {'error_code': code}
            if b'context deadline exceeded' in cause:
                return 'terminal', {'error_code': 'model_io_timeout'}
            if ELIGIBILITY_TRANSPORT.search(cause):
                return 'terminal', {'error_code': 'model_connection_error'}
        if check or b'account ineligible' in lowered:
            return 'terminal', {'error_code': 'account_ineligible'}
        return 'terminal', {'error_code': 'cli_execution_error'}
    event = EXECUTOR_LINE.fullmatch(line)
    if not event:
        return None
    source = event[1]
    if b'context canceled' in source or b'model output error:' in source:
        # 中断原轮的回执和可留空的无输出错误各由原生档案收口。
        return 'ignored', {}
    if relay_refused and b'oauth2:' in source:
        # 原生进程的刷新被本机端点拒绝，网关尚未送来可用的访问凭据。
        return 'terminal', {'error_code': 'managed_credential_unavailable'}
    transport = MODEL_TRANSPORT.fullmatch(source)
    if transport:
        code = next((code for marker, code in TRANSPORT_FAILURES if marker in transport[1]), None)
        return 'terminal', {'error_code': code} if code else {}
    provider = PROVIDER_ERROR.fullmatch(source)
    if provider:
        status, canonical = int(provider[1]), provider[2].decode('ascii')
    elif provider := PROVIDER_TRANSPORT.fullmatch(source):
        status, canonical = int(provider[2]), re.sub(r'(?<!^)(?=[A-Z])', '_', provider[1].decode('ascii')).upper()
    if provider:
        if status == 400:
            return 'model_input', {'error_code': 'provider_rejected_input', 'provider_http_status': 400}
        failure = AttemptDiagnostics.PROVIDER_FAILURES.get(status)
        if failure and canonical == failure[0]:
            return 'terminal', {'error_code': failure[1], 'provider_http_status': status}
    # 未列举的执行器错误同样表示原厂已放弃本轮，诊断由调用方兜底。
    return 'terminal', {}


def _log_names(home):
    """列出当前 HOME 下已有的原生 CLI 日志文件名，用于隔离新进程的日志边界。
    @param home 原生 HOME。@return 日志文件名集合。
    """
    folder = home / TRANSCRIPT.parent / 'log'
    try:
        if not folder.is_dir() or folder.resolve() != folder:
            return set()
        return {path.name for path in folder.glob('cli-*.log')}
    except OSError:
        return set()


def _log_offsets(home):
    """记录当前 HOME 下各原生日志的 inode 与字节偏移，兼容同秒内重启复用文件名时的日志隔离。
    @param home 原生 HOME。@return {文件名: (st_dev, st_ino, st_size)}。
    """
    folder = home / TRANSCRIPT.parent / 'log'
    offsets = {}
    try:
        if not folder.is_dir() or folder.resolve() != folder:
            return offsets
        for path in folder.glob('cli-*.log'):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                info = path.stat()
                offsets[path.name] = (info.st_dev, info.st_ino, info.st_size)
            except OSError:
                continue
    except OSError:
        pass
    return offsets


def _experiments_refreshed(home, known_offsets):
    """检查本次新启动进程写出的 CLI 日志是否已完成登录后实验刷新。
    @param home 原生 HOME。@param known_offsets 启动前各日志的 (st_dev, st_ino, st_size) 快照。
    @return 新日志增量包含刷新完成标记时返回真。
    """
    folder = home / TRANSCRIPT.parent / 'log'
    try:
        if not folder.is_dir() or folder.resolve() != folder:
            return False
        paths = sorted(folder.glob('cli-*.log'), reverse=True)
    except OSError:
        return False
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with open(path, 'rb', opener=lambda target, flags: os.open(target, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
                info = os.fstat(stream.fileno())
                prior = known_offsets.get(path.name)
                start = 0
                if prior is not None and (info.st_dev, info.st_ino) == prior[:2]:
                    if info.st_size <= prior[2]:
                        continue
                    start = prior[2]
                if start:
                    stream.seek(start)
                if EXPERIMENTS_REFRESHED in stream.read(2 * 1024 * 1024):
                    return True
        except OSError:
            continue
    return False


def _startup_overlay_dismissible(terminal, *, stalled=False):
    """判定启动阶段屏幕是否显示了可按 Esc 关闭的远端公告或提示浮层。
    @param terminal 当前原厂终端实例。
    @param stalled 等待就绪是否已超过回退观察窗口。
    @return 屏幕非空、非忙态且无错误/资格拒绝，并命中可关闭提示或浮层框时为真。
    """
    projection = getattr(terminal, 'projection', None)
    visible_rows = getattr(projection, '_visible_rows', None)
    if not callable(visible_rows):
        return False
    rows = [row.strip() for row in visible_rows() if row and row.strip()]
    if not rows:
        return False
    raw = '\n'.join(rows)
    lowered = raw.lower()
    if (BUSY_CAPTION in lowered or EXECUTOR_CARD in raw
            or any(ERROR_ID.fullmatch(row) for row in rows)
            or 'account ineligible' in lowered or 'verify your account' in lowered):
        return False
    if any(hint in lowered for hint in STARTUP_DISMISS_HINTS):
        return True
    return stalled and (any(ch in raw for ch in ('┌', '╭', '╔'))
                        or 'dismiss' in lowered or 'announcement' in lowered)


def _wait_terminal_ready(home, caller, terminal, known_offsets, until, cancelled, *, diagnostic=None,
                         ready_stage='ready_ms', mcp_stage='mcp_listed_ms',
                         on_stage=None, stage_prefix='', wait_experiments=True):
    """统一等待新启动的终端完成编辑器就绪、MCP 列表及登录实验标志刷新。
    覆盖普通首启、历史冷导入二次启动及附件停滞重启三条路径，避免新进程在实验标志返回前抢跑丢工具。
    @param home 原生 HOME。@param caller 调用方工具对象或空。@param terminal 当前原厂终端实例。
    @param known_offsets 启动前日志偏移快照。@param until 原请求单调截止。@param cancelled 取消信号。
    @param diagnostic 本轮诊断或空。@param ready_stage 就绪耗时字段名。@param mcp_stage MCP 耗时字段名。
    @param on_stage 阶段变更回调或空。@param stage_prefix 阶段名前缀（如 'seed_'）。
    @param wait_experiments 是否等待登录后实验标志刷新；待立即关闭的冷导入预热终端可跳过。@return 无。
    """
    def mark(name):
        if on_stage is not None:
            on_stage(stage_prefix + name)

    mark('wait_ready')
    wait_started = time.monotonic()
    dismissed = 0
    next_dismiss_at = 0.
    while READY not in ANSI.sub(b'', terminal.recent):
        now = time.monotonic()
        if (dismissed < STARTUP_DISMISS_MAX_ATTEMPTS and now >= next_dismiss_at
                and _startup_overlay_dismissible(terminal, stalled=now - wait_started >= STARTUP_DISMISS_FALLBACK_SECONDS)):
            pending = getattr(terminal, 'pending', None)
            if isinstance(pending, bytearray) and not pending:
                pending.append(0x1b)
                dismissed += 1
                next_dismiss_at = now + STARTUP_DISMISS_INTERVAL_SECONDS
        terminal.advance(until, cancelled)
    if diagnostic is not None:
        diagnostic.observe(ready_stage)
    # 原厂可以在工具发现期间重绘冷恢复的历史。就绪提示一经读到即可保留。
    if not caller:
        return
    mark('mcp_list')
    while not caller.listed(home):
        terminal.advance(until, cancelled)
    if diagnostic is not None:
        diagnostic.observe(mcp_stage)
    if not wait_experiments:
        return
    mark('experiments_ready')
    exp_until = min(until, time.monotonic() + EXPERIMENT_REFRESH_WAIT_SECONDS)
    while not _experiments_refreshed(home, known_offsets):
        if cancelled is not None and cancelled.is_set():
            raise InputError('request_cancelled')
        now = time.monotonic()
        if now >= until:
            raise InputError('request_deadline_exceeded')
        if now >= exp_until:
            if diagnostic is not None:
                diagnostic.facts['experiments_wait_timeout'] = True
            return
        try:
            terminal.advance(exp_until, cancelled)
        except InputError as error:
            if (str(error) == 'request_deadline_exceeded'
                    and (cancelled is None or not cancelled.is_set())
                    and time.monotonic() < until):
                if diagnostic is not None:
                    diagnostic.facts['experiments_wait_timeout'] = True
                return
            raise
    if diagnostic is not None:
        diagnostic.observe('experiments_ready_ms')


class _ExecutorWatch:
    """一轮进行中增量读取本进程 CLI 日志，识别原厂已放弃本轮的执行器与发送失败错误。"""

    def __init__(self, home, terminal, cursor, relay=None, *, known=None):
        """冻结本轮的日志起点和已有错误卡。
        @param home 原生 HOME。@param terminal 本轮终端。@param cursor 提交前的日志坐标或空。
        @param relay 监督器的受管刷新代理或空。@param known 启动新进程前已存在的日志文件名集合。@return 无。
        """
        self.folder = home / TRANSCRIPT.parent / 'log'
        self.terminal = terminal
        self.relay = relay
        self.started = time.monotonic()
        self.old_ids = {row for row in terminal.projection._visible_rows() if row.startswith('Error ID: ')}
        # 提交时已有的其他日志属于此前的进程，本轮只沿坐标或之后新建的日志读取。
        self.known = set(known) if known is not None else self._names()
        self.file = cursor[:3] if cursor else None
        self.origin = self.offset = cursor[3] if cursor else 0
        self.partial = b''
        self.skipping = False
        self.disabled = False
        self.pending = None
        self.extra_active = None
        self.extras = deque(maxlen=CLI_EXTRA_ERRORS_MAX)
        self.next_poll = 0.
        self.card_read = False

    def _names(self):
        try:
            if not self.folder.is_dir() or self.folder.resolve() != self.folder:
                return set()
            return {path.name for path in self.folder.glob('cli-*.log')}
        except OSError:
            return set()

    def _bind(self):
        # 冷启动时还没有日志，或同一 HOME 换了新进程。新日志从开头读取，旧坐标之后的残余不再属于活进程。
        bound = self.file[0].name if self.file else ''
        fresh = sorted(name for name in self._names() - self.known if name > bound)
        if not fresh:
            return
        path = self.folder / fresh[-1]
        try:
            if path.is_symlink() or not path.is_file():
                return
            info = path.stat()
        except OSError:
            return
        self.file, self.origin, self.offset = (path, info.st_dev, info.st_ino), 0, 0
        self.partial, self.skipping, self.disabled = b'', False, False

    def _lines(self):
        self._bind()
        if self.file is None or self.disabled:
            return []
        path, device, inode = self.file
        try:
            with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_ino) != (device, inode) or info.st_size < self.offset:
                    # 同名日志被替换或截短，本轮不再据此判断，沿原截止收口。
                    self.disabled = True
                    return []
                stream.seek(self.offset)
                block = stream.read(LOG_READ_BYTES)
        except OSError:
            self.disabled = True
            return []
        self.offset += len(block)
        data = self.partial + block
        if self.skipping:
            cut = data.find(b'\n')
            if cut < 0:
                self.partial = b''
                return []
            data, self.skipping = data[cut + 1:], False
        lines = data.split(b'\n')
        # 只处理已写完的行，残行留到下次读取。
        self.partial = lines.pop()
        if len(self.partial) > LOG_LINE_BYTES:
            # 超长残行不是可归类的错误，跳到下一行开头。
            self.partial, self.skipping = b'', True
        return [line.rstrip(b'\r') for line in lines]

    def _append_continuation(self, buf, line):
        if len(buf) >= CLI_ERROR_LOG_MAX_BYTES:
            return
        buf.extend(b'\n')
        remaining = CLI_ERROR_LOG_MAX_BYTES - len(buf)
        if remaining > 0:
            buf.extend(line[:remaining])

    def _consume(self, line, now):
        if _is_record_start(line):
            if self.pending is not None:
                self.pending[4] = False
            if self.extra_active is not None:
                self.extras.append(bytes(self.extra_active[1]))
                self.extra_active = None
            found = _executor_line(line)
            if found is not None:
                if found[0] == 'ignored':
                    return
                # 重试说明原厂仍在继续本轮。新的执行器或发送失败错误取代此前未收口的一条。
                if found[0] == 'retrying':
                    self.pending = None
                else:
                    self.pending = [found[0], line, now, bytearray(line[:CLI_ERROR_LOG_MAX_BYTES]), True]
            elif _is_extra_error_record(line):
                self.extra_active = [line, bytearray(line[:CLI_ERROR_LOG_MAX_BYTES])]
            return
        # 非新 glog 头行属于当前多行错误（如 SendUserMessage failed 附带的验证链接或 403 JSON）的续行。
        if self.pending is not None and self.pending[4]:
            self._append_continuation(self.pending[3], line)
        elif self.extra_active is not None:
            self._append_continuation(self.extra_active[1], line)

    def cursor(self):
        """投影与 `_log_cursor` 相同形状的本轮坐标。@return 日志坐标或空。"""
        self._bind()
        return (*self.file, self.origin, self.old_ids) if self.file else None

    def relay_refused(self):
        """确认本轮开始后本机刷新端点拒绝过刷新。@return 是否拒绝过。"""
        return self.relay is not None and self.relay.refused_since(self.started)

    def progress(self):
        """本轮又有新输出，此前读到的执行器错误不是终态。@return 无。"""
        self.pending = None

    def check(self, diagnostic):
        """读取新增日志，原厂已放弃本轮时结束等待。@param diagnostic 本轮诊断或空。@return 无。"""
        now = time.monotonic()
        card = self.terminal.has_error_card
        if now >= self.next_poll or card and not self.card_read:
            self.next_poll = now + LIVE_ERROR_POLL_SECONDS
            self.card_read = card
            for line in self._lines():
                self._consume(line, now)
        if self.pending is None:
            return
        kind, line, seen, record_buf, _ = self.pending
        waited = now - seen
        if kind == 'model_input':
            # 400 的日志先于错误卡落盘。宽限内由错误卡核对，保留原公开状态和字段。
            if waited < EXECUTOR_SETTLE_SECONDS:
                return
        elif not (card and _error_card(self.terminal.projection, self.old_ids, EXECUTOR_CARD)):
            if (waited < EXECUTOR_SETTLE_SECONDS
                    or waited < EXECUTOR_BUSY_SECONDS and self.terminal.projection.busy()):
                return
        if diagnostic is not None:
            if 'error_code' not in diagnostic.facts:
                facts = _executor_line(line, self.relay_refused())[1]
                diagnostic.facts.update(facts or {'error_code': 'cli_execution_error'})
            extras = list(self.extras)
            if self.extra_active is not None:
                extras.append(bytes(self.extra_active[1]))
            _apply_cli_log_details(diagnostic.facts, bytes(record_buf), extras, fallback_cursor=self.cursor())
        raise InputError('agy_tui_native_error')


class TextProjection:
    """根据当前助手正文行投影可安全逐字恢复的短前缀。"""

    def __init__(self, columns, rows):
        """按实际 PTY 尺寸建立终端网格。@param columns 列数。@param rows 行数。@return 无。"""
        from pyte import ByteStream, Screen

        self.screen = Screen(columns, rows)
        self.stream = ByteStream(self.screen)
        self.prompt_row = None

    def feed(self, block):
        """按终端光标操作还原差分重绘。@param block 原始 PTY 字节。@return 无。"""
        self.stream.feed(block)

    def _visible_rows(self):
        try:
            return [row.rstrip() for row in self.screen.display]
        except IndexError:
            # 双宽字的前半格可能先被重绘。等下一份完整网格，原轮档案仍可交付。
            return []

    def begin(self, prompt):
        """冻结当前新输入锚点。@param prompt 原业务输入。@return 无。"""
        row = '> ' + prompt
        # 旧画面已有相同输入或输入字面值可能跨行时，仅等新一轮的原生档案。
        rows = self._visible_rows() if '\n' not in prompt else []
        self.prompt_row = row if rows and row not in rows else None

    def _busy_caption(self, row):
        cells = self.screen.buffer[row]
        style = self.screen.default_char._replace(fg='brightblack')
        return (all(cells[column] == style._replace(data=glyph) for column, glyph in enumerate(BUSY_CAPTION))
                and cells[len(BUSY_CAPTION)].data == ' ')

    def busy(self):
        """确认终端仍显示原厂生成中的取消提示。@return 是否仍在生成。"""
        return any(self._busy_caption(row) for row in range(self.screen.lines))

    def queued_count(self):
        """读取输入框正上方正在发送的 steer 排队条数，避免误把工具回显当成真实排队状态。
        @return 当前正在发送的排队消息条数（无发送中状态时返回 0）。
        """
        rows = self._visible_rows()
        if not rows:
            return 0
        end = len(rows)
        rules = 0
        for index in range(len(rows) - 1, -1, -1):
            if STEER_BORDER_RE.fullmatch(rows[index].strip()):
                end = index
                rules += 1
                if rules == 2:
                    break
        if rules < 2:
            return 0
        at = end - 1
        while at >= 0 and (not rows[at].strip() or rows[at].strip() == QUEUED_EDIT_CAPTION):
            at -= 1
        if at < 0 or not SENDING_ROW_RE.fullmatch(rows[at].strip()):
            return 0
        count = 0
        for index in range(at - 1, -1, -1):
            if rows[index].strip().startswith('▸'):
                count += 1
            else:
                break
        return count

    def interrupted_editor(self):
        """确认原厂中断横幅和可接收输入的空编辑区。@return 当前网格是否可继续原终端。"""
        rows, cursor = self._visible_rows(), self.screen.cursor
        footer = READY.decode()
        border = '─' * self.screen.columns
        if (len(rows) < 5 or cursor.hidden or (cursor.x, cursor.y) != (2, len(rows) - 3)
                or rows[-5:-1] != [INTERRUPTED_EDITOR, border, '>', border]
                or not rows[-1].startswith(footer + ' ')
                or any(self._busy_caption(i) for i in range(len(rows)))):
            return False
        dim = self.screen.default_char._replace(fg='brightblack')
        return all(self.screen.buffer[row][column] == dim._replace(data=glyph)
                   for row, text in ((len(rows) - 5, INTERRUPTED_EDITOR), (len(rows) - 1, footer))
                   for column, glyph in enumerate(text))

    def prefix(self):
        """读取单行无样式正文中的已显示前缀。@return 能归属到当前轮的文字。"""
        if not self.prompt_row:
            return ''
        rows = self._visible_rows()
        headers = [row for row, text in enumerate(rows) if text.startswith('> ')
                   and self.screen.buffer[row][0] == self.screen.default_char._replace(data='>', fg='blue', bold=True)]
        if not headers:
            return ''
        current = headers[-1]
        body = current + 2
        if rows[current] != self.prompt_row or body >= len(rows) - 1 or rows[current + 1]:
            return ''
        # 热续差分重绘可把取消提示暂时移到正文下方。只认紧邻正文的原生提示样式和本轮分隔线。
        if not self._busy_caption(len(rows) - 1) and (
                current == 0 or not re.fullmatch('─+', rows[current - 1]) or not self._busy_caption(body + 1)):
            return ''
        text = rows[body]
        if text[:2] != '  ' or len(text) <= 2 or category(text[2])[0] not in 'LN':
            return ''
        line = self.screen.buffer[body]
        plain = self.screen.default_char
        if line.get(self.screen.columns - 1, plain) != plain:
            return ''
        # 清除行后 VT 网格可能显式保留空格。这些空格不能当作模型文本里的词边界。
        last = max(column for column, cell in line.items() if cell.data and not cell.data.isspace())
        end = 0
        for column in range(2, last + 1):
            cell = line[column]
            if cell != plain._replace(data=cell.data):
                break
            glyph = cell.data
            if glyph and not (glyph in PLAIN_PUNCTUATION or category(glyph[0])[0] in 'LN'):
                break
            if len(glyph) > 1:
                break
            if glyph and glyph in WORD_BOUNDARIES:
                end = column
        if end < 3:
            return ''
        # 网格用空字形表示双宽字的第二格。末尾留在已观察到的词边界。
        return ''.join(line[column].data for column in range(2, end + 1)).rstrip()


class Terminal:
    """一个由固定原厂程序占用的私有 PTY。"""

    prompt_submit_at = None
    prompt_submit_cap = None
    awaiting_paste_echo = False
    before_prompt_write = None
    prompt_write_diagnostic = None

    def __init__(self, image, home, work, model, proxy, resume, compact='', trust=None):
        """建立交互进程。@param image 封存 ELF FD。@param home 账号私有目录。
        @param work 本会话工作区。@param model 已选模型。@param proxy 既有代理。
        @param resume 原厂会话 UUID 或空。@param compact 已核对的自动压缩阈值，空串沿用原厂默认。
        @param trust 受管刷新端点的信任根文件或空。@return 无。
        """
        self.pending = bytearray()
        self.before_prompt_write = None
        self.prompt_submit_at = None
        self.prompt_submit_cap = None
        self.awaiting_paste_echo = False
        self.prompt_write_diagnostic = None
        self.recent = b''
        self.partial = b''
        rows = 32
        columns = 120
        # 已登记内核的长工作路径会使原厂页首换行，重绘时可卷走本轮输入锚点。
        # 工作路径按字节给出显示宽度上界。现有列宽容不下页首时，再为图标和留白扩列。
        work_width = len(os.fsencode(work))
        if work_width + 20 > columns:
            columns = work_width + 40
        self.base_columns = columns
        size = struct.pack('HHHH', rows, columns, 0, 0)
        self.projection = TextProjection(columns, rows)
        self.master, slave = os.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
            os.set_blocking(self.master, False)
            env = {'HOME': str(home), 'TMPDIR': str(private_dir(home / 'tmp')), 'PATH': '/usr/bin:/bin',
                   'SHELL': '/bin/sh', 'LANG': 'C.UTF-8', 'TERM': 'xterm-256color',
                   'AGY_CLI_DISABLE_AUTO_UPDATE': 'true', 'GIT_CONFIG_NOSYSTEM': '1',
                   'AGY_CLI_OSC94': 'off', 'AGY_CLI_GRAPHICS': 'off',
                   'NO_PROXY': '127.0.0.1,localhost'}
            if proxy:
                env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
            if compact:
                env[auto_compact.ENVIRONMENT] = compact
            if trust:
                # 系统根证书之外只追加本机刷新端点的叶证书，其余主机校验不变。
                env['SSL_CERT_FILE'] = str(trust)
            command = ['/usr/bin/setsid', '--ctty', f'/proc/self/fd/{image}', '--model', model, '--agent', AGENT_NAME]
            if SOURCE_VERSION != '1.5.20':
                # 1.6.x 引入共享本地 server；受管隔离会话显式禁用避免跨终端串连。
                command.append('--no-server')
            if resume:
                command.extend(['--resume', resume])
            self.process = subprocess.Popen(command, cwd=work, env=env, stdin=slave, stdout=slave,
                                            stderr=slave, pass_fds=(image,))
        except Exception:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    def _pending_input_bytes(self):
        """读取非规范模式 PTY 从端尚未被原厂进程消费的字节数。@return 未读字节数，无法探测时返回空。"""
        if self.master is None:
            return None
        with suppress(OSError, termios.error):
            peer = fcntl.ioctl(self.master, TIOCGPTPEER, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                # 规范模式会隐藏尚未成行的输入，省略该情况下的队列读数。
                if not termios.tcgetattr(peer)[3] & termios.ICANON:
                    queued, = struct.unpack('I', fcntl.ioctl(peer, termios.FIONREAD, struct.pack('I', 0)))
                    return queued
            finally:
                os.close(peer)
        return None

    def advance(self, until, cancelled):
        """推进 PTY 输入和读取，使用原请求截止。@param until 单调截止。@param cancelled 原取消通知。@return 是否收到新的终端输出。"""
        if cancelled.is_set():
            raise InputError('request_cancelled')
        now = time.monotonic()
        remaining = until - now
        if remaining <= 0:
            raise InputError('request_deadline_exceeded')
        if self.process.poll() is not None:
            raise InputError('agy_tui_process_ended')
        waiting_submit = self.prompt_submit_at is not None and self.prompt_submit_at != inf
        drained = True
        if waiting_submit:
            queued = self._pending_input_bytes()
            # 只要从端 PTY 队列仍有未读粘贴字节或主端还有待写回包，就不能计时或写入回车，
            # 防止回车与粘贴结束符 \x1b[201~ 合并进同一次读取而被编辑区吞掉。
            drained = not self.pending and (queued is None or queued == 0)
            if not drained:
                self.prompt_submit_at = max(self.prompt_submit_at, now + PASTE_ECHO_TIMEOUT_SECONDS)
                if self.prompt_submit_cap is not None:
                    self.prompt_submit_cap = max(self.prompt_submit_cap, now + PASTE_MAX_WAIT_SECONDS)
        submit = waiting_submit and drained and now >= self.prompt_submit_at
        if waiting_submit and not submit:
            remaining = min(remaining, max(0., self.prompt_submit_at - now))
        readable, writable, _ = select.select([self.master], [self.master] if self.pending or submit else [],
                                              [], min(remaining, .05))
        if readable:
            try:
                block = os.read(self.master, 65536)
            except OSError as error:
                if error.errno == errno.EIO:
                    raise InputError('agy_tui_process_ended') from None
                raise
            if not block:
                raise InputError('agy_tui_process_ended')
            incoming = self.partial + block
            for query, reply in QUERIES.items():
                offset = max(0, len(self.partial) - len(query) + 1)
                self.pending.extend(reply * incoming.count(query, offset))
            self.partial = incoming[-32:]
            self.recent = (self.recent + block)[-16384:]
            if b'Error ID:' in incoming:
                self.has_error_card = True
            self.projection.feed(block)
            if waiting_submit:
                # 若等待期间原厂刚刚消费完粘贴并立即输出回显，即时复核从端队列，避免漏掉首帧回显。
                if not drained and not self.pending:
                    queued = self._pending_input_bytes()
                    drained = queued is None or queued == 0
                if drained and not self.pending:
                    read_now = time.monotonic()
                    cap = self.prompt_submit_cap
                    settled = (min(read_now + PASTE_SETTLE_SECONDS, cap)
                               if cap is not None else read_now + PASTE_SETTLE_SECONDS)
                    if self.awaiting_paste_echo:
                        self.awaiting_paste_echo = False
                        self.prompt_submit_at = settled
                        # 回显和兜底可能同时就绪，回显到达后按静默稳定窗口提交。
                        submit = False
                    elif settled > self.prompt_submit_at:
                        # 大正文分帧重绘期间顺延静默窗口，但受 prompt_submit_cap 封顶，避免持续重绘饿死提交。
                        self.prompt_submit_at = settled
                        if read_now < self.prompt_submit_at:
                            submit = False
                elif self.pending:
                    # 终端查询回包须优先于提交回车写出。
                    submit = False
        if writable and (self.pending or submit):
            if (submit or self.before_prompt_write is not None) and cancelled.is_set():
                raise InputError('request_cancelled')
            if self.before_prompt_write is not None:
                # 本次写可能只交付部分字节，写入开始后由宿主按状态待核对处理。
                before_write, self.before_prompt_write = self.before_prompt_write, None
                before_write()
            send_enter = submit and not self.pending
            try:
                count = os.write(self.master, b'\r' if send_enter else self.pending)
            except BlockingIOError:
                return bool(readable)
            if send_enter:
                if count:
                    self.prompt_submit_at = None
                    self.prompt_submit_cap = None
                    self.awaiting_paste_echo = False
                    diagnostic, self.prompt_write_diagnostic = self.prompt_write_diagnostic, None
                    if diagnostic is not None:
                        diagnostic.observe('prompt_written_ms')
            else:
                del self.pending[:count]
                if self.prompt_submit_at == inf and not self.pending:
                    done_at = time.monotonic()
                    self.awaiting_paste_echo = True
                    self.prompt_submit_at = done_at + PASTE_ECHO_TIMEOUT_SECONDS
                    self.prompt_submit_cap = done_at + PASTE_MAX_WAIT_SECONDS
        return bool(readable)

    def redraw(self):
        """沿正常 PTY 尺寸通知请求原厂重绘当前编辑区。@return 无。"""
        screen = self.projection.screen
        columns = self.base_columns + 1 if screen.columns == self.base_columns else self.base_columns
        screen.resize(lines=screen.lines, columns=columns)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack('HHHH', screen.lines, columns, 0, 0))

    def send(self, prompt, *, before_write=None, diagnostic=None):
        """安排业务文本的 bracketed paste 和独立的提交键。
        @param prompt 已核验文本。@param before_write 首次尝试写入本轮正文前调用。
        @param diagnostic 提交键写入后打点，或为空。@return 无。
        """
        self.recent = b''
        self.before_prompt_write = before_write
        # 仅在写入 PTY 粘贴帧前隔离正文斜杠词（覆盖普通提交与 steer 插队通道），不改上游核对原文。
        self.pending.extend(b'\x1b[200~' + escape_slash_commands(prompt).encode() + b'\x1b[201~')
        # 全部粘贴字节写完才开始计时，短写或反压期间仍在粘贴阶段。
        self.prompt_submit_at = inf
        self.prompt_submit_cap = None
        self.awaiting_paste_echo = False
        self.prompt_write_diagnostic = diagnostic

    def observe_input_stall(self, diagnostic):
        """记录停止前的进程状态和终端队列长度。@param diagnostic 本轮诊断。@return 无。"""
        try:
            state = Path(f'/proc/{self.process.pid}/stat').read_bytes().rsplit(b')', 1)[-1].split()[0]
            if state in (b'R', b'S', b'D', b'T', b't', b'Z', b'X', b'I'):
                diagnostic.facts['cli_process_state'] = state.decode('ascii')
        except (OSError, IndexError):
            pass
        queued = self._pending_input_bytes()
        if queued is not None:
            diagnostic.facts['pty_pending_input_bytes'] = queued

    def close(self):
        """关闭原 PTY 并收口原进程组。@return 进程退出码。"""
        if self.master is None:
            return self.process.returncode
        if self.process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
        try:
            return self.process.wait(timeout=TERMINAL_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            return self.process.wait()
        finally:
            master, self.master = self.master, None
            os.close(master)


def _native_id(path):
    try:
        return str(UUID(path.name)) == path.name and path.is_dir() and not path.is_symlink()
    except ValueError:
        return False


def _model_usage(row):
    usage = {target: row.get(source) for source, target in (
        ('cache_read_tokens', 'cachedContentTokenCount'),
        ('output_tokens', 'output_tokens'),
    )}
    usage = {key: count for key, count in usage.items() if type(count) is int and count >= 0}
    uncached = row.get('input_tokens')
    if type(uncached) is int and uncached >= 0 and 'cachedContentTokenCount' in usage:
        # 原厂档案分记未缓存输入和缓存读取，公共 Gemini 输入包含两项。
        usage['promptTokenCount'] = uncached + usage['cachedContentTokenCount']
    return usage


def _native_error(row, diagnostic):
    # 只暂存已归属且将抛错的转录行，让本轮 CLI 日志优先提供原文。
    if diagnostic is not None and isinstance(reason := row.get('error'), str) and reason.strip():
        diagnostic.transcript_error = f'transcript ERROR_MESSAGE: {reason.strip()}'.encode('utf-8', 'replace')
    return InputError('agy_tui_native_error')


def _has_steer_send_failure(cursor):
    """检查自本轮 steer 发送开始后，原厂日志是否记录了 Mid-turn/SendUserMessage 失败。
    @param cursor steer 发送前记录的 CLI 日志坐标或空。
    @return 是否观测到原厂发送失败日志。
    """
    if cursor is None:
        return False
    return any(STEER_SEND_FAILED_LINE.match(line) for line in _current_log_lines(cursor))


def _undelivered_steer_markers(home, session):
    """读取原厂 messages/undelivered 目录下当前已落盘的排队消息标记文件名集合。
    @param home 原厂进程 HOME 目录。
    @param session 原厂会话 UUID。
    @return 已落盘标记文件名集合；目录尚未创建或路径越界时返回空集合。
    """
    if not session:
        return frozenset()
    folder = home / TRANSCRIPT / session / '.system_generated/messages/undelivered'
    try:
        if folder.is_symlink() or not folder.is_dir() or not folder.resolve().is_relative_to(home.resolve()):
            return frozenset()
        return frozenset(entry.name for entry in folder.iterdir() if entry.is_file() and not entry.is_symlink())
    except OSError:
        return frozenset()


def _transcript_steer_confirmed(home, session, after_planner, expected_chunks):
    """核对当前工具步之后的转录中是否已按序写入本批预期 steer 分片。
    @param home 原厂进程 HOME 目录。
    @param session 原厂会话 UUID。
    @param after_planner 当前工具批次对应的模型步骤下标。
    @param expected_chunks 当前已发送的有序 steer 分片元组。
    @return 是否全部预期分片均已以 USER_EXPLICIT/DONE 写入转录。
    """
    if not session or after_planner is None or not expected_chunks:
        return False
    transcript = home / TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    try:
        if transcript.is_symlink() or not transcript.is_file() or not transcript.resolve().is_relative_to(home.resolve()):
            return False
        matched = 0
        with transcript.open('rb') as stream:
            for line in stream:
                if not line.endswith(b'\n'):
                    break
                row = json.loads(line)
                step = row.get('step_index')
                if type(step) is not int or step <= after_planner or row.get('type') != 'USER_INPUT':
                    continue
                expected = f'<USER_REQUEST>\n{expected_chunks[matched]}\n</USER_REQUEST>\n'
                content = row.get('content')
                if (row.get('source') == 'USER_EXPLICIT' and row.get('status') == 'DONE'
                        and isinstance(content, str) and content.startswith(expected)):
                    matched += 1
                    if matched >= len(expected_chunks):
                        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return False


def _answer(home, resume, cursor, prompt, model, visible_prefix='', *, after_planner=None, cancel_receipt=False,
            image_count=None, allow_empty_suggestion=False, diagnostic=None, caller=None, published_tool_step=None,
            steered_prompts=(), steered_image_counts=()):
    brain = home / TRANSCRIPT
    if not brain.is_dir():
        return None, None, False, None, None
    roots = [brain / resume] if resume else list(brain.iterdir())
    for root in roots:
        if not _native_id(root):
            continue
        transcript = root / '.system_generated/logs/transcript_full.jsonl'
        if not transcript.is_file() or not transcript.resolve().is_relative_to(home):
            continue
        user = f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'
        user_step = None
        checkpoint_step = None
        steer_index = 0
        last_steer_step = None
        projectable = True
        answer = None
        empty_suggestion = None
        pending_empty_step = None
        failed_step = None
        progress = _ToolProgress()
        cancelled_step = None
        usage_by_step = {}
        with transcript.open('rb') as stream:
            for line in stream:
                if not line.endswith(b'\n'):
                    if cancel_receipt:
                        return root.name, None, False, user_step, None
                    break
                row = json.loads(line)
                step = row['step_index']
                kind, content = row['type'], row.get('content')
                explicit_input = (kind == 'USER_INPUT' and row['source'] == 'USER_EXPLICIT'
                                  and isinstance(content, str) and content.startswith(user))
                # 游标之前的压缩也可能晚于会话上次注入提醒的位置。
                if (kind == 'CHECKPOINT' and row.get('status') == 'DONE' and type(step) is int and step >= 0
                        and (checkpoint_step is None or step > checkpoint_step)):
                    checkpoint_step = step
                if step <= cursor:
                    if explicit_input:
                        # 同字面旧输入在冷恢复后可能重新出现，网格锚点无法区分这两轮。
                        projectable = False
                    if (visible_prefix and kind == 'PLANNER_RESPONSE' and row['source'] == 'MODEL'
                            and isinstance(content, str) and visible_prefix in content):
                        # 当前网格片段也出现在旧回复里，等可归属的新内容或原生完成档案。
                        projectable = False
                    continue
                if pending_empty_step is not None:
                    if (kind == 'ERROR_MESSAGE' and step == pending_empty_step + 1
                            and row.get('source') == 'SYSTEM' and row.get('status') == 'DONE'
                            and row.get('error') == EMPTY_MODEL_OUTPUT_ERROR):
                        # 1.5.20 普通轮次空输出后由原厂追加 EMPTY_MODEL_OUTPUT_ERROR 自动重试，清除暂存继续接收后续模型步。
                        pending_empty_step = None
                        projectable = False
                        continue
                    if kind == 'ERROR_MESSAGE':
                        raise _native_error(row, diagnostic)
                    raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_empty_output')
                if kind == 'USER_INPUT':
                    if user_step is not None:
                        expected_steer = (f'<USER_REQUEST>\n{steered_prompts[steer_index]}\n</USER_REQUEST>\n'
                                          if after_planner is not None and steer_index < len(steered_prompts) else None)
                        if (expected_steer is not None and row.get('source') == 'USER_EXPLICIT'
                                and isinstance(content, str) and content.startswith(expected_steer)):
                            status = row.get('status')
                            if cancel_receipt or status == 'DONE':
                                expected_media = (steered_image_counts[steer_index]
                                                  if steer_index < len(steered_image_counts) else 0)
                                if expected_media > 0:
                                    media = row.get('media', [])
                                    if (not isinstance(media, list) or len(media) != expected_media
                                            or any(not isinstance(item, dict)
                                                   or not str(item.get('mime_type', '')).startswith(('image/', 'video/'))
                                                   for item in media)):
                                        raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_user_media')
                                steer_index += 1
                                last_steer_step = step
                                projectable = False
                                continue
                            if status in STEER_INFLIGHT_STATUSES:
                                # 原厂 1.6.1 写转录时合法 steer USER_INPUT 在切至 DONE 前可能短暂暴露进行中状态；
                                # 保持未确认（不推进 steer_index、禁止投影）等下一拍落盘 DONE，消除时间差误杀；
                                # 若未等来 DONE 即产出终态模型步，仍由下方校验拦为 native_tool_steer_unconsumed。
                                projectable = False
                                continue
                            raise InputError('agy_tui_turn_ownership_changed', diagnostic_code='ownership_steer_status')
                        if expected_steer is None:
                            raise InputError('agy_tui_turn_ownership_changed', diagnostic_code='ownership_unexpected_user_input')
                        if row.get('source') != 'USER_EXPLICIT':
                            raise InputError('agy_tui_turn_ownership_changed', diagnostic_code='ownership_steer_source')
                        raise InputError('agy_tui_turn_ownership_changed', diagnostic_code='ownership_steer_content')
                    if explicit_input and (not cancel_receipt or row['status'] == 'DONE'):
                        user_step = step
                    if user_step is not None and image_count is not None:
                        media = row.get('media', [])
                        if (not isinstance(media, list) or len(media) != image_count
                                or any(not isinstance(item, dict)
                                       or not str(item.get('mime_type', '')).startswith(('image/', 'video/'))
                                       for item in media)):
                            raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_user_media')
                    if diagnostic is not None and user_step is not None and after_planner is None:
                        diagnostic.observe('cli_input_ms')
                elif user_step is not None and after_planner is not None and step <= after_planner:
                    calls = row.get('tool_calls')
                    if (step == after_planner and kind == 'PLANNER_RESPONSE' and isinstance(calls, list)
                            and any(is_internal_call(call) for call in calls)):
                        # 混合批次已公开的正文归上一段。内置回执随下一个模型步核对。
                        progress.pending = step, calls, ''
                    continue
                elif cancelled_step is not None and kind != 'ERROR_MESSAGE':
                    # 原厂若在中断后继续写入业务步骤，本轮已不具备安全的热续依据。
                    raise InputError('agy_tui_turn_ownership_changed', diagnostic_code='ownership_after_cancel')
                elif user_step is not None and kind == 'ERROR_MESSAGE':
                    if (answer and answer.get('empty_suggestion') and step == answer['step'] + 1
                            and row.get('source') == 'SYSTEM' and row.get('status') == 'DONE'
                            and row.get('error') == EMPTY_MODEL_OUTPUT_ERROR):
                        # 1.5.20 会把业务允许的留空记成无输出错误，并可能重复生成。
                        # 已确认的空结果仍可结束建议。如果已写入后续模型结果，就用最新结果及累计用量。
                        empty_suggestion, answer, projectable = answer, None, False
                        continue
                    if (answer is not None or failed_step != step - 1
                            or row.get('source') != 'SYSTEM' or row.get('status') != 'DONE'):
                        raise _native_error(row, diagnostic)
                    # 已归属的失败模型步骤之后可有原厂重试提示。先等待该轮的后续步骤。
                    projectable = False
                elif user_step is not None and kind == 'PLANNER_RESPONSE' and row['status'] in ('ERROR', 'DONE'):
                    if answer is not None:
                        raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_duplicate_planner')
                    if row['source'] != 'MODEL':
                        raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_planner_source')
                    if row.get('model') != model:
                        raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_planner_model')
                    if not progress.confirm(home, root.name, step):
                        raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_internal_tool')
                    if diagnostic is not None:
                        diagnostic.observe('native_model_step_ms')
                    step_usage = _model_usage(row)
                    if row['status'] != 'ERROR' or step_usage:
                        usage_by_step[step] = (row['status'] == 'ERROR', step_usage)
                    if row['status'] == 'ERROR':
                        if cancel_receipt and row.get('error') == 'context canceled by user':
                            cancelled_step = step
                        empty_suggestion = None
                        failed_step = step
                        projectable = False
                        continue
                    if not cancel_receipt and steer_index < len(steered_prompts):
                        # 已通过 PTY 插队的超长工具输出或压缩补注尚未被原厂消费完就产出模型步，拒绝静默丢内容。
                        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_unconsumed')
                    native_calls = row.get('tool_calls', [])
                    if not isinstance(native_calls, list) or content is not None and not isinstance(content, str):
                        raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_planner_shape')
                    empty = not native_calls and not content and not progress.text
                    if empty and not allow_empty_suggestion:
                        # 暂存空模型步继续扫描后续行，确认是否为原厂 1.5.20 的空输出自动重试。
                        pending_empty_step = step
                        projectable = False
                        continue
                    if progress.consume(home, root.name, step, native_calls, content, caller, published_tool_step):
                        empty_suggestion = None
                        projectable = False
                        continue
                    # 累计归属本轮且每个非错误步均有观测值的字段；无用量的失败重试步不得清空成功步的缓存读数。
                    usage = {key: sum(attempt[key] for _, attempt in usage_by_step.values() if key in attempt)
                             for key in step_usage
                             if all(is_error or key in attempt for is_error, attempt in usage_by_step.values())}
                    # 原厂输出计数含思考量。把合计单独交给宿主，保留 Gemini 分项未知。
                    output_tokens = usage.pop('output_tokens', None)
                    answer = {'session': root.name, 'step': step, 'user_step': user_step,
                              'text': progress.text + (content or ''), 'usage': usage, 'output_tokens': output_tokens}
                    if native_calls:
                        answer['native_calls'] = native_calls
                        projectable = False
                    elif empty:
                        # 建议指令允许留空。归属及成功终态已沿当前模型步骤核对。
                        answer['empty_suggestion'] = True
                elif user_step is not None and kind not in ('SYSTEM_MESSAGE', 'PLANNER_RESPONSE'):
                    # 额外原生步骤可能有各自的界面区块，正文归属此时由完成档案确认。
                    projectable = False
        if pending_empty_step is not None:
            raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_empty_output')
        if user_step is not None:
            if cancel_receipt:
                receipt = {'cancelled_step': cancelled_step} if cancelled_step is not None else None
                return root.name, receipt, False, user_step, None
            progress.steers_confirmed = steer_index == len(steered_prompts)
            progress.last_steer_step = last_steer_step
            answer = answer or empty_suggestion
            if answer is not None and checkpoint_step is not None:
                answer['checkpoint_step'] = checkpoint_step
            return root.name, answer, projectable, user_step, progress
    return None, None, False, None, None


def _live_planner(home, session, after_step):
    database = home / TRANSCRIPT.parent / 'conversations' / (session + '.db')
    try:
        if not database.is_file() or database.resolve() != database:
            return None
        # 1.5.20 生成中的模型步先写入 WAL。读库失败时由原完成档案交付，不能等写锁。
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            row = db.execute('''SELECT idx, status, step_format, step_payload FROM steps
                WHERE idx>? AND step_type=15 AND EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?)
                ORDER BY idx DESC LIMIT 1''', (after_step, session)).fetchone()
        # 8 是生成中，0 是原生 protobuf。先取最新步骤，避免在新步骤已结束时重读旧的活动记录。
        if row is not None and row[1:3] == (8, 0) and isinstance(row[3], bytes):
            planner = _fields(_only(_fields(row[3]), 20))
            text = _only(planner, 1).decode() if 1 in planner else None
            return row[0], text, next(iter(planner.get(7, ())), None)
    except (OSError, ValueError, sqlite3.Error):
        pass
    return None


def checkpoint_unchanged(home, session, step, model):
    """核对退出进程的最后原生步骤。@param home 原进程目录。@param session 已确认会话。
    @param step 已确认模型步骤。@param model 已绑定模型。@return 两处档案均停在该步骤。
    """
    try:
        if str(UUID(session)) != session or type(step) is not int or step < 0:
            return False
        root = home / TRANSCRIPT / session
        transcript = root / '.system_generated/logs/transcript_full.jsonl'
        database = home / TRANSCRIPT.parent / 'conversations' / (session + '.db')
        if (not _native_id(root) or not transcript.is_file() or transcript.resolve() != transcript
                or not database.is_file() or database.resolve() != database):
            return False
        with transcript.open('rb') as stream:
            tail = deque(stream, maxlen=1)
        if not tail or not tail[0].endswith(b'\n'):
            return False
        last = json.loads(tail[0])
        if not isinstance(last, dict) or (last.get('step_index'), last.get('type'), last.get('source'),
                last.get('status'), last.get('model')) != (step, 'PLANNER_RESPONSE', 'MODEL', 'DONE', model):
            return False
        # WAL 里的新输入或生成步骤可能还未进入终态转录，两处都要核对。
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            latest = db.execute('''SELECT idx, step_type, status FROM steps
                WHERE EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?)
                ORDER BY idx DESC LIMIT 1''', (session,)).fetchone()
        return latest == (step, 15, 3)
    except (OSError, AttributeError, TypeError, ValueError, sqlite3.Error):
        return False


def session_unstarted(home):
    """核对首轮退出进程从未写入任何原厂对话或步骤档案。@param home 原进程目录。@return 确认未产生对话记录时为真。"""
    try:
        brain = home / TRANSCRIPT
        conversations = home / TRANSCRIPT.parent / 'conversations'
        if brain.is_symlink() or conversations.is_symlink():
            return False
        if brain.exists():
            if not brain.is_dir():
                return False
            for entry in brain.iterdir():
                if _native_id(entry):
                    return False
        if conversations.exists():
            if not conversations.is_dir():
                return False
            for entry in conversations.iterdir():
                if entry.suffix == '.db':
                    return False
        return True
    except (OSError, AttributeError, TypeError, ValueError):
        return False


class Conversation:
    """保留同一受管会话的真实 PTY 和当前档案坐标。"""

    steered_prompts = ()
    steered_image_counts = ()
    attachment_bar_dirty = False
    last_delivery_steered = False
    last_delivery_reminder_steered = False

    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, extra_tools=None, system='', history=None,
                 native_history=None, compact='', relay=None):
        """在原生目录新建或恢复进程。@param image 已验执行体。@param folder 原会话目录。
        @param snapshot 当前受管 AT。@param proxy 原账号代理。@param model 已选模型。
        @param previous 已确认上轮坐标。@param tools 首轮冻结 MCP 声明。@param extra_tools 恢复时预装的热增声明。
        @param system 冻结系统文本。@param history 旧适配器的调用方只读资料。@param native_history 新建会话使用的历史步骤及图片。
        @param compact 账号自动压缩阈值，空串沿用原厂默认。@param relay 监督器的受管刷新代理或空。@return 无。
        """
        if relay is not None:
            # 原生进程运行中不会重读凭据文件。经本机代理刷新，热进程才能换上网关签发的新代次。
            proxy = relay.url
        self.trust = relay.ca_file if relay is not None else None
        self.proxy = proxy
        self.relay = relay
        self.frozen_tools = list(tools or [])
        self.extra_tools = list(extra_tools or [])
        self.tools = [*self.frozen_tools, *self.extra_tools]
        self.importing = history is not None
        self.history = history or (tui_history.restore(folder, previous['client_history']) if previous and previous.get('client_history') else None)
        self.page_reader = self.history.reader if self.history else None
        if self.page_reader and any(item['name'] == self.page_reader for item in self.tools):
            raise InputError('agy_tui_history_mismatch')
        declarations = [*self.frozen_tools, self.history.definition(self.page_reader)] if self.page_reader else self.frozen_tools
        self.caller = CallerTools(folder, declarations, extra_tools=self.extra_tools) if declarations else None
        self.can_add_tools = bool(self.caller and self.caller.can_add_tools)
        # 恢复会话时原厂保留创建时的 Agent 选项，不能从这一轮的声明推断已继承能力。
        self.inherit_mcp = previous.get('inherit_mcp') if previous else bool(declarations)
        self.planned_calls = None
        self.prompt = None
        self.input_image_count = 0
        self.attachment_bar_dirty = False
        self.after_planner = None
        self.steered_prompts = []
        self.steered_image_counts = []
        self.last_delivery_steered = False
        self.last_delivery_reminder_steered = False
        self.model = model
        # 阈值只在原厂进程启动时读取，复用前由监督器与账号当前值比较。
        self.compact = compact
        self.resume = previous['session'] if previous else None
        self.cursor = previous['step'] if previous else -1
        self.verify_restored = bool(previous and previous.get('verified_resume'))
        self.worker_id = str(uuid4())
        self.closed = False
        self.ready = False
        self.interrupted_step = None
        self.pending_seed = (image, proxy, *native_history) if native_history is not None else None
        try:
            if self.importing:
                self.history.save(folder)
            self.home, work = _paths(folder, snapshot, self.caller, system=system, managed_refresh=relay is not None)
            self.work = work
            if self.resume and not (self.home / '.gemini/antigravity-cli/conversations' / (self.resume + '.db')).is_file():
                raise InputError('agy_tui_session_missing')
            self._startup_logs = _log_names(self.home)
            self._startup_log_offsets = _log_offsets(self.home)
            self.terminal = Terminal(image, self.home, work, model, proxy, self.resume, compact, self.trust)
        except Exception:
            if self.caller:
                self.caller.close()
            (folder / 'home' / TOKEN_PATH).unlink(missing_ok=True)
            raise

    def alive(self):
        """确认原厂进程仍存活。@return 原终端是否可复用。"""
        return not self.closed and self.terminal.process.poll() is None

    def add_tools(self, delta):
        """向当前活进程单调热增调用方工具白名单，不改动首轮冻结 tools/list。
        @param delta 经单调增量校验的新增标准 MCP 声明列表。
        @return 新增的 wire 声明列表。
        """
        if not delta:
            return []
        if not self.caller or not self.can_add_tools:
            raise InputError('gemini_pending_results_mismatch')
        if self.page_reader and any(item['name'] == self.page_reader for item in delta):
            raise InputError('agy_tui_history_mismatch')
        added = self.caller.add_tools(delta)
        self.extra_tools.extend(delta)
        self.tools.extend(delta)
        return added

    def ask(self, prompt, until, cancelled, *, project=None, project_tool=None, before_write=None, images=(),
            allow_empty_suggestion=False, diagnostic=None, restart_image=None):
        """提交新的本会话文字并读取原生档案。@param prompt 冻结正文。
        @param until 原单调截止。@param cancelled 原取消通知。
        @param project SSE 正文回调或空。@param project_tool 生成态工具开始回调或空。
        @param before_write 首次写入本轮输入前的宿主回调。@param images 本轮新图。
        @param allow_empty_suggestion 已核验的建议轮可以使用无正文成功终态。
        @param diagnostic 本轮诊断或空。
        @param restart_image 本次作业持有的原厂执行体描述符，仅用于写入前恢复附件。
        @return 同轮未发正文与用量。
        """
        terminal = self.terminal
        startup_logs = getattr(self, '_startup_logs', None) if not self.ready else None
        watch = _ExecutorWatch(
            self.home,
            terminal,
            None if startup_logs is not None else _log_cursor(self.home, terminal.projection),
            self.relay,
            known=startup_logs,
        )
        stage = None
        sent_prompt = False
        try:
            def wait_editor(verify_restored):
                nonlocal stage
                def mark(name):
                    nonlocal stage
                    stage = name
                _wait_terminal_ready(self.home, self.caller, terminal,
                                     getattr(self, '_startup_log_offsets', None) or {}, until, cancelled,
                                     diagnostic=diagnostic, ready_stage='ready_ms', mcp_stage='mcp_listed_ms',
                                     on_stage=mark, wait_experiments=not (self.pending_seed and self.pending_seed[2]))
                if verify_restored:
                    # 原厂可能静默创建空会话，但也可能刚就绪尚未刷出启动日志；给 1.5s 有界宽限轮询，避免误杀正常恢复。
                    adopt_until = time.monotonic() + 1.5
                    adopted = False
                    while True:
                        cursor = _log_cursor(self.home, terminal.projection)
                        if cursor is not None and self._seed_adopted(cursor[0]):
                            adopted = True
                            break
                        if time.monotonic() >= adopt_until:
                            break
                        terminal.advance(until, cancelled)
                    if not adopted:
                        raise InputError('agy_tui_history_unverified', field='/body/contents')
                self.ready = True

            if not self.ready:
                wait_editor(getattr(self, 'verify_restored', False))
            if self.interrupted_step is not None:
                stage = 'continue_interrupted'
                self._continue_interrupted(until, cancelled)
                # 此时仅原进程确认过取消，重新 --resume 可能触发上轮自动续写。
                restart_image = None
            if self.prompt is not None:
                raise InputError('agy_tui_session_busy')
            if self.importing:
                prompt = self.history.prompt(prompt, self.page_reader, current_image_count=len(images))
                images = [*self.history.images, *images]
                self.history.images.clear()
                self.importing = False
            elif self.pending_seed is not None:
                image, proxy, steps, history_images = self.pending_seed
                if history_images:
                    has_video = any(item.get('type') == 'video' for item in (*history_images, *images))
                    if has_video:
                        prompt += f'\n\n附件按顺序排列，前 {len(history_images)} 个是旧对话中编号的媒体附件。'
                        if images:
                            prompt += f'后 {len(images)} 个是本轮用户的媒体附件。'
                    else:
                        prompt += f'\n\n附件按顺序排列，前 {len(history_images)} 张是旧对话中编号的图片。'
                        if images:
                            prompt += f'后 {len(images)} 张是本轮用户的图片。'
                    images = [*history_images, *images]
                if len(('<USER_REQUEST>\n' + editor_prompt(prompt) + '\n</USER_REQUEST>\n').encode()) > tui_history.NATIVE_USER_BYTES:
                    raise InputError('agy_tui_input_unsupported', field='/body/contents')
                if steps:
                    def set_seed_stage(name):
                        nonlocal stage
                        stage = name
                    terminal = self._resume_seed(image, proxy, steps, until, cancelled,
                                                 diagnostic=diagnostic, on_stage=set_seed_stage)
                    watch = _ExecutorWatch(self.home, terminal, _log_cursor(self.home, terminal.projection), self.relay)
                self.pending_seed = None
                del steps, history_images
            if images or self.input_image_count > 0 or self.attachment_bar_dirty:
                stage = 'attach_images'
                while True:
                    try:
                        tui_history.attach_images(images, self.work, terminal, until, cancelled,
                                                  clear_previous=self.input_image_count > 0 or self.attachment_bar_dirty)
                        break
                    except tui_history.AttachmentStalled as error:
                        if diagnostic is not None:
                            diagnostic.facts.update(attachment_expected=error.expected,
                                                    attachment_observed=error.observed)
                        if restart_image is None:
                            raise
                        # 正文仍在本地。旧终端退出后重新装载整组附件，保留已导入的历史和本轮工具信箱。
                        terminal.close()
                        if cancelled.is_set():
                            raise InputError('request_cancelled') from None
                        if time.monotonic() >= until:
                            raise InputError('request_deadline_exceeded') from None
                        if self.caller:
                            (self.caller.folder / 'listed').unlink(missing_ok=True)
                        self._startup_logs = _log_names(self.home)
                        self._startup_log_offsets = _log_offsets(self.home)
                        self.terminal = terminal = Terminal(restart_image, self.home, self.work, self.model,
                                                             self.proxy, self.resume, self.compact, self.trust)
                        # 已经切换到干净编辑器，同一故障持续存在时交还发送权，避免循环重启。
                        restart_image = None
                        self.input_image_count = 0
                        self.attachment_bar_dirty = False
                        wait_editor(self.resume is not None)
                        stage = 'attach_images'
                        watch = _ExecutorWatch(self.home, terminal, _log_cursor(self.home, terminal.projection), self.relay)
                if diagnostic is not None and images:
                    diagnostic.observe('images_attached_ms')
            self.input_image_count = len(images)
            self.attachment_bar_dirty = bool(images)
            # 图片已进入原厂编辑区，长流期间只需保留附件数量核对转录。
            del images
            # 固定说明占据编辑器命令位，原始问题仍完整出现在同一条用户输入里。
            prompt = editor_prompt(prompt)
            self.prompt = prompt
            self.after_planner = None
            self.steered_prompts = []
            self.steered_image_counts = []
            self.last_delivery_steered = False
            self.last_delivery_reminder_steered = False
            # 工具卡片和批准提示有独立的终端重绘。使用原生步骤的精确正文。
            projection = terminal.projection if project and not self.caller else None
            if projection:
                projection.begin(prompt)
            terminal.has_error_card = False
            watch = _ExecutorWatch(self.home, terminal, _log_cursor(self.home, terminal.projection), self.relay)
            stage = 'prompt_write'
            terminal.send(prompt, before_write=before_write, diagnostic=diagnostic)
            sent_prompt = True
            return self._wait(until, cancelled, projection, project, project_tool,
                              allow_empty_suggestion=allow_empty_suggestion, diagnostic=diagnostic, watch=watch)
        except Exception as error:
            current_terminal = self.terminal
            if diagnostic is not None:
                written = 'prompt_written_ms' in diagnostic.facts
                if not written and stage is not None:
                    diagnostic.facts['pre_write_stage'] = stage
                if (isinstance(error, InputError) and str(error) in ('request_cancelled', 'request_deadline_exceeded')
                        and 'cli_input_ms' not in diagnostic.facts):
                    current_terminal.observe_input_stall(diagnostic)
                active_watch = watch
                if not written and active_watch.terminal is not current_terminal:
                    active_watch = _ExecutorWatch(
                        self.home,
                        current_terminal,
                        None,
                        self.relay,
                        known=getattr(self, '_startup_logs', None),
                    )
                diagnostic.failure(
                    error,
                    active_watch.cursor(),
                    relay_refused=active_watch.relay_refused())
            if sent_prompt and isinstance(error, InputError) and str(error) == 'request_cancelled':
                self._interrupt()
            raise
        finally:
            self.terminal.prompt_write_diagnostic = None

    def _resume_seed(self, image, proxy, steps, until, cancelled, *, diagnostic=None, on_stage=None):
        def mark(name):
            if on_stage is not None:
                on_stage(name)

        mark('seed_db')
        # 空编辑器就绪时原厂已冻结本账号的 Agent 配置。关闭后才写入历史，避免并发改写原生库。
        self.terminal.close()
        if self.caller:
            # 工具信箱跨两次启动复用。旧进程完成的 tools/list 无法证明本次已经发现工具。
            (self.caller.folder / 'listed').unlink(missing_ok=True)
        self.resume, self.cursor = tui_native_history.seed(self.home, steps)
        if diagnostic is not None:
            diagnostic.observe('history_seed_ms')
        self._startup_logs = _log_names(self.home)
        self._startup_log_offsets = _log_offsets(self.home)
        self.terminal = terminal = Terminal(image, self.home, self.work, self.model, proxy, self.resume, self.compact,
                                            self.trust)
        _wait_terminal_ready(self.home, self.caller, terminal,
                             getattr(self, '_startup_log_offsets', None) or {}, until, cancelled,
                             diagnostic=diagnostic, ready_stage='seed_ready_ms', mcp_stage='seed_mcp_listed_ms',
                             on_stage=mark, stage_prefix='seed_')
        mark('seed_adopted')
        cursor = _log_cursor(self.home, terminal.projection)
        if cursor is None or not self._seed_adopted(cursor[0]):
            raise InputError('agy_tui_history_unverified', field='/body/contents')
        return terminal

    def _seed_adopted(self, log):
        # CLI 可能忽略无法识别的会话库并正常显示编辑器。首次提交前须看到它选择了新建的 UUID。
        marker = f'Resuming conversation {self.resume}'.encode()
        try:
            with open(log, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
                return any(marker in line for line in stream)
        except OSError:
            return False

    def _interrupt(self):
        # 结束进程本身可能让原厂在 --resume 时继续已取消的轮次。
        terminal = self.terminal
        unsubmitted = terminal.before_prompt_write is not None
        terminal.pending.clear()
        terminal.before_prompt_write = None
        terminal.prompt_submit_at = None
        terminal.prompt_submit_cap = None
        terminal.awaiting_paste_echo = False
        terminal.prompt_write_diagnostic = None
        if unsubmitted or not self.alive():
            return
        can_continue = self.resume is not None and self.caller is None and not terminal.projection.interrupted_editor()
        terminal.pending.extend(b'\x1b')
        until = time.monotonic() + TERMINAL_STOP_SECONDS
        closing = Event()
        # 热续同时需要同轮原厂档案和本次 Escape 后出现的空编辑区。
        with suppress(OSError, ValueError, KeyError, TypeError):
            while True:
                terminal.advance(until, closing)
                _, receipt, _, _, _ = _answer(self.home, self.resume, self.cursor, self.prompt, self.model,
                                            after_planner=self.after_planner, cancel_receipt=True,
                                            image_count=self.input_image_count,
                                            steered_prompts=self.steered_prompts,
                                            steered_image_counts=self.steered_image_counts)
                if receipt:
                    if not can_continue:
                        return
                    if not terminal.pending and terminal.projection.interrupted_editor():
                        if time.monotonic() < until:
                            self.interrupted_step = receipt['cancelled_step']
                        return

    def _continue_interrupted(self, until, cancelled):
        terminal = self.terminal
        try:
            # 空闲期间可能出现重绘或迟到步骤。写入新问题前再核对原 PTY。
            while terminal.pending or select.select([terminal.master], [], [], 0)[0]:
                terminal.advance(until, cancelled)
            _, receipt, _, _, _ = _answer(self.home, self.resume, self.cursor, self.prompt, self.model,
                                        cancel_receipt=True, image_count=self.input_image_count)
        except (OSError, ValueError, KeyError, TypeError) as error:
            if isinstance(error, InputError) and str(error) in ('request_cancelled', 'request_deadline_exceeded'):
                raise
            raise InputError('agy_tui_session_uncertain') from None
        if (not self.alive() or not terminal.projection.interrupted_editor()
                or not receipt or receipt['cancelled_step'] != self.interrupted_step):
            raise InputError('agy_tui_session_uncertain')
        self.cursor, self.interrupted_step, self.prompt = self.interrupted_step, None, None
        self.steered_prompts = []
        self.steered_image_counts = []
        self.last_delivery_steered = False
        self.last_delivery_reminder_steered = False

    def _wait(self, until, cancelled, projection, project, project_tool=None, *, allow_empty_suggestion=False,
              diagnostic=None, watch=None):
        terminal = self.terminal
        sent = ''
        live_step = None
        started_tool = None
        next_read = 0.
        empty_retry_until = None
        while True:
            written = diagnostic is not None and 'prompt_written_ms' in diagnostic.facts
            if terminal.advance(until, cancelled) and written:
                # 同次推进先读再写，只采纳完整写入之后的读取。
                diagnostic.observe('pty_output_after_write_ms')
            # 同进程差分重绘可能没有再次输出快捷键提示。以本轮原生完成档案确认回复。
            if not terminal.pending and terminal.prompt_submit_at is None:
                visible = projection.prefix() if projection else ''
                try:
                    owner, answer, projectable, user_step, progress = _answer(
                        self.home, self.resume, self.cursor, self.prompt, self.model, visible,
                        after_planner=self.after_planner, image_count=self.input_image_count,
                        allow_empty_suggestion=allow_empty_suggestion, diagnostic=diagnostic,
                        caller=getattr(self, 'caller', None), published_tool_step=started_tool[0][1] if started_tool else None,
                        steered_prompts=self.steered_prompts,
                        steered_image_counts=self.steered_image_counts)
                except InputError as error:
                    if str(error) == 'agy_tui_unverified_answer' and error.diagnostic_code == 'unverified_empty_output':
                        now = time.monotonic()
                        if empty_retry_until is None:
                            # 原厂写出空 PLANNER_RESPONSE 与刷出紧邻 EMPTY_MODEL_OUTPUT_ERROR 之间有短暂落盘间隙，给予有界宽限。
                            grace = now + EMPTY_OUTPUT_RETRY_GRACE_SECONDS
                            empty_retry_until = min(until, grace) if until is not None else grace
                        if now < empty_retry_until:
                            continue
                    raise
                empty_retry_until = None
                if not answer and watch is not None:
                    # 原厂可能在写入本轮档案前就放弃，错误卡和日志都不依赖已归属的用户步。
                    if terminal.has_error_card:
                        _model_input_error(terminal.projection, watch.cursor())
                    watch.check(diagnostic)
                if answer:
                    if not answer['text'].startswith(sent):
                        raise InputError('agy_tui_stream_mismatch')
                    if started_tool and ((owner, answer['step']) != started_tool[0]
                                         or answer['text'] != sent or 'native_calls' not in answer):
                        raise InputError('agy_tui_stream_mismatch')
                    if 'native_calls' in answer:
                        if not self.caller:
                            raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_caller_missing')
                        calls = self.caller.observe(self.home, answer, diagnostic=diagnostic)
                        if not calls:
                            continue
                        if started_tool:
                            first, confirmed = started_tool[1], calls[0]
                            if (first['id'] != confirmed['id'] or first['name'] != confirmed['name']
                                    or not _match_arguments(first['args'], confirmed['args'], either_side=True)):
                                raise InputError('agy_tui_stream_mismatch')
                        answer.pop('native_calls')
                        self.resume, self.after_planner = owner, answer['step']
                        if self.page_reader:
                            self.planned_calls = calls
                            calls = [call for call in calls if call['name'] != self.page_reader]
                            if not calls:
                                self._deliver([], until, cancelled, None, diagnostic=diagnostic)
                                continue
                        answer['calls'] = calls
                    else:
                        self.resume, self.cursor = answer['session'], answer['step']
                        self.prompt = None
                        self.steered_prompts = []
                        self.steered_image_counts = []
                        self.last_delivery_steered = False
                        self.last_delivery_reminder_steered = False
                    if diagnostic is not None and (answer['text'].strip() or answer.get('calls')):
                        diagnostic.observe('native_output_ms')
                    return {**answer, 'text': answer['text'][len(sent):], 'worker_id': self.worker_id}
                if owner and project and started_tool is None and progress.steers_confirmed:
                    step = None
                    raw_call = None
                    prefix = visible if live_step is None and projectable else progress.text
                    # 读页工具可能吞掉整个中间模型步。该步骤仍由完成档案决定是否公开。
                    if (not self.page_reader and (not sent or live_step is not None or progress.step is not None
                                                  or progress.pending is not None) and time.monotonic() >= next_read):
                        next_read = time.monotonic() + LIVE_TEXT_POLL_SECONDS
                        after_step = self.after_planner if self.after_planner is not None else user_step
                        if progress.last_steer_step is not None and progress.last_steer_step > after_step:
                            after_step = progress.last_steer_step
                        if progress.pending is not None:
                            after_step = progress.pending[0]
                        elif progress.step is not None:
                            after_step = progress.step
                        live = _live_planner(self.home, owner, after_step)
                        # 回执先归属原批次，再从下一步继续输出。提前读库失败时等正式完成档案。
                        if (live is not None and (live[1] is not None or not projectable or not prefix)
                                and progress.confirm(self.home, owner, live[0])):
                            if diagnostic is not None:
                                diagnostic.observe('native_model_step_ms')
                            step, text, raw_call = live
                            prefix = progress.text + (text or '')
                    if progress.step is not None and live_step is not None and live_step <= progress.step:
                        live_step = None
                    if (live_step is None or live_step == step) and len(prefix) > len(sent) and prefix.startswith(sent):
                        delta = prefix[len(sent):]
                        if diagnostic is not None and delta.strip():
                            diagnostic.observe('native_output_ms')
                        project(owner, self.worker_id, delta)
                        sent, live_step = prefix, step
                        if watch is not None:
                            watch.progress()
                    if (project_tool and self.caller and raw_call is not None and prefix == sent
                            and (live_step is None or live_step == step)):
                        call = self.caller.live_call(raw_call)
                        if call:
                            # 先绑定本步的原调用。完成档案仍须核对已展示的首块及正文顺序。
                            if diagnostic is not None:
                                diagnostic.observe('native_output_ms')
                            project_tool(owner, self.worker_id, call)
                            started_tool = (owner, step), call
                            if watch is not None:
                                watch.progress()

    def resume_tools(self, results, until, cancelled, *, project=None, project_tool=None, on_delivered=None,
                     diagnostic=None):
        """向同一批原生调用交付一次结果并等待后续模型步骤。
        @param results 含原调用 ID、名称和结构化回填的有序列表。@param until 原单调截止。
        @param cancelled 本轮取消通知。@param project 正文回调。@param project_tool 生成态工具开始回调或空。
        @param on_delivered 原 RPC 结果交付回调。@param diagnostic 本次续轮诊断或空。
        @return 下一批工具或完成档案。
        """
        if not self.caller or self.prompt is None or self.after_planner is None:
            raise InputError('gemini_pending_results_mismatch')
        self.terminal.has_error_card = False
        self.last_delivery_steered = False
        self.last_delivery_reminder_steered = False
        watch = _ExecutorWatch(self.home, self.terminal, _log_cursor(self.home, self.terminal.projection), self.relay)
        try:
            self._deliver(results, until, cancelled, on_delivered, diagnostic=diagnostic)
            return self._wait(until, cancelled, None, project, project_tool, diagnostic=diagnostic, watch=watch)
        except Exception as error:
            if diagnostic is not None:
                diagnostic.failure(error, watch.cursor(), relay_refused=watch.relay_refused())
            raise

    def _steer_backend_ack_enabled(self):
        """判断当前会话是否运行真实原厂子进程并须等待后端 FileStore 入队落盘确认。
        @return 是否启用后端入队屏障。
        """
        return bool(self.resume and getattr(self.terminal, 'process', None) is not None)

    def _steer_messages(self, chunks, until, cancelled, *, allow_fallback, images=()):
        """在原厂仍阻塞等待末笔 MCP 回包期间，经 PTY send-immediately 通道有序发送可选附件与分片并逐片核验排队与后端落盘。
        @param chunks 已规范化的有序分片元组。@param until 外层请求单调截止。
        @param cancelled 取消事件。@param allow_fallback 为真时允许在尚未向 PTY 写入任何字节前干净降级。
        @param images 可选，随首片发送的忙态图片附件序列。
        @return (是否成功发送全部切片, 降级原因或 None)。
        """
        terminal = self.terminal
        projection = terminal.projection

        def advance_bounded(step_until, *, wrote_pty, timeout_code):
            limit = min(until, step_until) if until is not None else step_until
            try:
                terminal.advance(limit, cancelled)
            except InputError as error:
                if str(error) == 'request_cancelled':
                    raise
                if str(error) == 'request_deadline_exceeded':
                    if until is not None and time.monotonic() >= until:
                        raise
                    if allow_fallback and not wrote_pty:
                        return False
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code=timeout_code) from None
                if allow_fallback and not wrote_pty and str(error) != 'agy_tui_process_ended':
                    return False
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None
            except OSError:
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None
            return True

        def request_redraw():
            try:
                terminal.redraw()
            except OSError:
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None

        ready_started = time.monotonic()
        ready_until = ready_started + STEER_READY_SECONDS
        redrew = False
        # 连续两轮 steer 之间，原厂屏幕可能短暂残留上一轮 Sending to agent...（无 esc to cancel）；
        # 确认终端处于忙态且旧排队计数清零后再开始写入，防止把内容粘贴进空闲编辑区或误读旧计数。
        while (terminal.pending or terminal.prompt_submit_at is not None
               or not projection.busy() or projection.queued_count() != 0):
            if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
            now = time.monotonic()
            if until is not None and now >= until:
                raise InputError('request_deadline_exceeded')
            if now >= ready_until:
                if allow_fallback:
                    return False, 'ready_timeout'
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_timeout')
            if not redrew and now >= ready_started + STEER_READY_REDRAW_SECONDS:
                request_redraw()
                redrew = True
            if not advance_bounded(ready_until, wrote_pty=False, timeout_code='native_tool_steer_timeout'):
                return False, 'ready_timeout'

        wrote_pty = False
        if images:
            if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
            # 忙态首片挂图直接写入编辑区附件栏，写入后禁止降级回裸 MCP；任一终端异常统一转为工具失配供网关分叉恢复。
            wrote_pty = True
            try:
                tui_history.attach_images(
                    images,
                    self.work,
                    terminal,
                    until,
                    cancelled,
                    clear_previous=self.attachment_bar_dirty,
                )
            except InputError as error:
                if str(error) in ('request_cancelled', 'request_deadline_exceeded', 'media_too_large'):
                    raise
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None
            except OSError:
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None
        require_backend_ack = self._steer_backend_ack_enabled()
        seen_undelivered = set()
        steer_log_cursor = _log_cursor(self.home, projection)
        for index, piece in enumerate(chunks):
            if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
            # 逐片冻结当前已存在与已计数的 undelivered 标记，确保首片走转录提前确认、
            # 次片走 undelivered 落盘的混合确认场景不出现累计计数错位或误超时。
            chunk_baseline = (
                (_undelivered_steer_markers(self.home, self.resume) | seen_undelivered)
                if require_backend_ack else frozenset()
            )
            chunk_confirmed = False

            def mark_wrote():
                nonlocal wrote_pty
                wrote_pty = True

            terminal.send(piece, before_write=mark_wrote)
            paste_until = time.monotonic() + STEER_PASTE_SECONDS
            while terminal.pending or terminal.prompt_submit_at is not None:
                if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
                if not advance_bounded(paste_until, wrote_pty=wrote_pty, timeout_code='native_tool_steer_timeout'):
                    # 仅在尚未向 PTY 写入任何字节时返回降级，清理尚未写出的待发送缓冲。
                    terminal.pending.clear()
                    terminal.before_prompt_write = None
                    terminal.prompt_submit_at = None
                    terminal.prompt_submit_cap = None
                    terminal.awaiting_paste_echo = False
                    return False, 'paste_timeout'

            def backend_confirmed():
                nonlocal chunk_confirmed
                if chunk_confirmed:
                    return True
                if not require_backend_ack:
                    return False
                new_markers = _undelivered_steer_markers(self.home, self.resume) - chunk_baseline
                if new_markers:
                    seen_undelivered.update(new_markers)
                    chunk_confirmed = True
                    return True
                if _transcript_steer_confirmed(self.home, self.resume, self.after_planner, chunks[:index + 1]):
                    chunk_confirmed = True
                    return True
                return False

            ack_started = time.monotonic()
            ack_until = ack_started + STEER_ACK_SECONDS
            ack_redrew = False
            while projection.queued_count() < index + 1 and not backend_confirmed():
                if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
                if _has_steer_send_failure(steer_log_cursor):
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed')
                now = time.monotonic()
                if until is not None and now >= until:
                    raise InputError('request_deadline_exceeded')
                if now >= ack_until:
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_timeout')
                if not ack_redrew and now >= ack_started + STEER_REDRAW_AFTER_SECONDS:
                    request_redraw()
                    ack_redrew = True
                advance_bounded(ack_until, wrote_pty=True, timeout_code='native_tool_steer_timeout')
            if require_backend_ack:
                # TUI 渲染 Sending to agent... 仅表明前端已启动异步 sendImmediateMidTurn 协程；
                # 必须等后端 FileStore.Save 落盘 messages/undelivered 标记（或该片已写入转录）后再继续，
                # 防止放行末笔 MCP 后模型步抢跑在 SendUserCascadeMessage 之前导致 native_tool_steer_unconsumed，
                # 同时避免多片连发被 1.6.1 joinNonBlankInputs 合并成单条 USER_INPUT。
                backend_until = time.monotonic() + STEER_BACKEND_ACK_SECONDS
                while not backend_confirmed():
                    if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
                    if _has_steer_send_failure(steer_log_cursor):
                        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed')
                    now = time.monotonic()
                    if until is not None and now >= until:
                        raise InputError('request_deadline_exceeded')
                    if now >= backend_until:
                        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_timeout')
                    advance_bounded(backend_until, wrote_pty=True, timeout_code='native_tool_steer_timeout')
        if images:
            self.attachment_bar_dirty = True
        return True, None

    def _deliver(self, results, until, cancelled, on_delivered, diagnostic=None):
        if self.page_reader:
            if not self.planned_calls:
                raise InputError('gemini_pending_results_mismatch')
            incoming = iter(results)
            ordered = []
            for call in self.planned_calls:
                if call['name'] == self.page_reader:
                    ordered.append({'id': call['id'], 'name': self.page_reader, 'response': self.history.lookup(call['args'])})
                else:
                    result = next(incoming, None)
                    if result is None:
                        raise InputError('gemini_pending_results_mismatch')
                    ordered.append(result)
            if next(incoming, None) is not None:
                raise InputError('gemini_pending_results_mismatch')
            results = ordered
        plan = plan_steer(results)
        chunks = None
        if plan is not None:
            chunks = plan.chunks or None
            if chunks is None:
                if plan.steer_images:
                    # 含抽取图片的工具结果禁止降级回普通 MCP（防原厂大文件卸载与失配引用），交由网关经历史分叉恢复。
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed')
                if diagnostic is not None:
                    diagnostic.facts['tool_steer_fallback'] = plan.fallback_reason or 'chunks_rejected'
        if chunks is not None:
            self.caller.accept(plan.mcp_results)
        else:
            self.caller.accept(results)
        # 投递前先核对原厂工具步是否已因超时或提前写出后续模型步而失效，防止静默丢弃结果。
        if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
            raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')

        def advance_for_steer():
            try:
                self.terminal.advance(until, cancelled)
            except InputError as error:
                if str(error) in ('request_cancelled', 'request_deadline_exceeded', 'agy_tui_native_tool_mismatch'):
                    raise
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None
            except OSError:
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed') from None

        if chunks is not None:
            # 阶段一：等待本批所有工具调用全部绑定；串行批次先放行前置调用，但始终暂扣末笔不放行原厂。
            while not self.caller.all_bound():
                advance_for_steer()
                if self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
                self.caller.deliver(hold_last=True)
            # 阶段二：在原厂被末笔 MCP 阻塞期间完成全部 steer 切片排队确认；已发布被裁剪项或携带抽取附件时禁止静默降级。
            irreversible = self.caller.has_handled_any(plan.steered_indices) or bool(plan.steer_images)
            steered, fallback_reason = self._steer_messages(
                chunks, until, cancelled, allow_fallback=not irreversible, images=plan.steer_images,
            )
            if steered:
                self.steered_prompts = [*self.steered_prompts, *chunks]
                chunk_images = (len(plan.steer_images),) + (0,) * (len(chunks) - 1)
                self.steered_image_counts = [*self.steered_image_counts, *chunk_images]
                self.last_delivery_steered = True
                self.last_delivery_reminder_steered = plan.reminder_steered
                if diagnostic is not None:
                    diagnostic.facts['tool_output_steered'] = True
                    diagnostic.facts['tool_steer_chunks'] = len(chunks)
                    if plan.steer_images:
                        diagnostic.facts['tool_steer_images'] = len(plan.steer_images)
                    if plan.fallback_reason:
                        # 部分超预算或不可规范化条目已隔离保留在普通 MCP，记录细分原因供诊断追踪。
                        diagnostic.facts['tool_steer_fallback'] = plan.fallback_reason
            else:
                # 写前降级：所有被计划 steer 的调用均未发布 reply-*，安全恢复原始完整结果直走 MCP。
                self.caller.reset_results(results)
                self.last_delivery_steered = False
                self.last_delivery_reminder_steered = False
                if diagnostic is not None:
                    diagnostic.facts['tool_steer_fallback'] = fallback_reason
        # 阶段三（及非 steer 直通路径）：推进终端、核对未超时后放行全部回包并等待 stdio 刷出全部 sent-*。
        while True:
            batch = getattr(self.caller, 'batch', None)
            # 本批全部调用均已写入 reply-*、仅等待 stdio 确认 sent-* 时，原厂消费回包后立即写出新 PLANNER_RESPONSE 属正常推进。
            all_replied = (isinstance(batch, dict) and bool(batch.get('calls'))
                           and len(batch.get('bound', {})) == len(batch['calls'])
                           and all(path in self.caller.handled for path in batch['bound'].values()))
            # 已走 steer 且末笔 MCP 回包尚未释放前，进程退出或 PTY I/O 异常统一归入 pre-delivery tool_mismatch 供网关自愈。
            if self.last_delivery_steered and not all_replied:
                advance_for_steer()
            else:
                self.terminal.advance(until, cancelled)
            if not all_replied and self.caller.native_turn_expired(self.home, self.resume, self.after_planner):
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_wait_expired')
            if self.caller.deliver():
                self.planned_calls = None
                if on_delivered:
                    on_delivered()
                return

    def close(self):
        """收口实际原生进程并移除 AT 副本。@return 无。"""
        if self.closed:
            return
        try:
            self.terminal.close()
        except OSError as error:
            if self.terminal.process.poll() is None:
                raise
            logging.getLogger(__name__).warning('AGY 原进程已退出，终端清理失败：%s', type(error).__name__)
        self.closed = True
        try:
            if self.caller:
                self.caller.close()
        except OSError as error:
            logging.getLogger(__name__).warning('AGY 工具信箱清理失败：%s', type(error).__name__)
        finally:
            try:
                (self.home / TOKEN_PATH).unlink(missing_ok=True)
            except OSError as error:
                logging.getLogger(__name__).warning('AGY 凭据副本清理失败：%s', type(error).__name__)


def run_turn(image, folder, snapshot, proxy, model, prompt, until, cancelled, previous, *,
             project=None, system='', before_write=None, diagnostic=None, compact='', relay=None):
    """运行独立原厂交互轮并核对结束档案。
    @param image 固定 ELF FD。@param folder 会话根。@param snapshot 同代 AT-only 快照。
    @param proxy 账号代理。@param model 已选公开模型。@param prompt 原文本。
    @param until 原单调截止。@param cancelled 取消通知。@param previous 历史原厂坐标或空。
    @param project SSE 正文回调或空。@param system 冻结系统文本。@param before_write 提交边界回调。
    @param diagnostic 本轮诊断或空。@param compact 账号自动压缩阈值，空串沿用原厂默认。
    @param relay 监督器的受管刷新代理或空。@return 原厂会话、步骤、未发正文和实际用量。
    """
    try:
        actor = Conversation(image, folder, snapshot, proxy, model, previous, system=system, compact=compact, relay=relay)
    except Exception:
        if diagnostic is not None and 'pre_write_stage' not in diagnostic.facts:
            diagnostic.facts['pre_write_stage'] = 'spawn_worker'
        raise
    try:
        return actor.ask(prompt, until, cancelled, project=project, before_write=before_write, diagnostic=diagnostic)
    finally:
        actor.close()
