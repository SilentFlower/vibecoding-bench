"""以原厂 AGY 交互终端提交文本并核对本轮原生档案。"""
import errno
import fcntl
import json
import os
import re
import select
import signal
import struct
import subprocess
import termios
import time
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from threading import Event
from unicodedata import category
from uuid import UUID, uuid4

from runtime_files import atomic_json

from .contract import InputError
from .credentials import TOKEN_PATH, publish_access_document, read_private
from .headless_search import PERMISSIONS
from .storage import private_dir
from .tui_caller_tools import CallerTools, tool_definitions
from .tui_caller_stdio import SERVER

SOURCE_SHA = 'f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48'
SOURCE_BYTES = 281662176
TEXT_PROJECTION = True
TRACKS_SUBMISSION = True
TRANSCRIPT = Path('.gemini/antigravity-cli/brain')
READY = b'? for shortcuts'
TERMINAL_STOP_SECONDS = 2
SHELL_ESCAPES = re.compile(r'(^\s*[/!]|(?<!\S)@|[\x00-\x08\x0b-\x1f\x7f])')
ANSI = re.compile(rb'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])')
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
PLAIN_PUNCTUATION = ' .,!?;:_-，。！？、：；'
WORD_BOUNDARIES = ' .!?，。！？、'
BUSY_CAPTION = 'esc to cancel'
INTERRUPTED_EDITOR = '  ⎿  Interrupted · What should Antigravity CLI do instead?'


def text_turn(body):
    """解析交替的纯文本历史及新轮。@param body 已冻结的 Gemini 正文。@return 新问题和待核对前缀。"""
    generation = body.get('generationConfig', {})
    if isinstance(generation, dict) and 'maxOutputTokens' in generation:
        raise InputError('agy_max_output_tokens_unsupported:/body/generationConfig/maxOutputTokens')
    if ('contents' not in body or set(body) - {'contents', 'generationConfig'}
            or not isinstance(generation, dict) or set(generation) - {'responseModalities'}
            or generation.get('responseModalities', []) not in ([], ['TEXT'])):
        raise InputError('agy_tui_input_unsupported')
    contents = body['contents']
    if not isinstance(contents, list) or len(contents) % 2 != 1:
        raise InputError('agy_tui_input_unsupported')
    texts = []
    for index, turn in enumerate(contents):
        role = 'model' if index % 2 else 'user'
        if not isinstance(turn, dict) or set(turn) != {'role', 'parts'} or turn['role'] != role:
            raise InputError('agy_tui_input_unsupported')
        parts = turn['parts']
        if not isinstance(parts, list) or len(parts) != 1:
            raise InputError('agy_tui_input_unsupported')
        part = parts[0]
        text = part.get('text') if isinstance(part, dict) and set(part) == {'text'} else None
        if not isinstance(text, str) or not text.strip():
            raise InputError('agy_tui_input_unsupported')
        texts.append(text)
    if SHELL_ESCAPES.search(texts[-1]):
        raise InputError('agy_tui_input_unsupported')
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
                else:
                    if not pending or row['source'] != 'MODEL' or row['model'] != previous['model']:
                        raise InputError('agy_tui_history_unverified')
                    if pending[1]:
                        continue
                    if row['status'] == 'ERROR':
                        continue
                    if (step > checkpoint or row['status'] != 'DONE' or not isinstance(text, str)
                            or history[checked:checked + 2] != [pending[0], text]):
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


def _paths(folder, snapshot, caller=None):
    home, work = private_dir(folder / 'home'), private_dir(folder / 'work')
    agents = private_dir(work / '.agents' / 'agents')
    spec = AGENT.replace('inheritMcp: false', 'inheritMcp: true') if caller else AGENT
    (agents / (AGENT_NAME + '.md')).write_text(spec, encoding='utf-8')
    app = home / '.gemini/antigravity-cli'
    atomic_json(app / 'cache/onboarding.json', {'consumerOnboardingComplete': True, 'onboardingComplete': True})
    settings = {'trustedWorkspaces': [str(work)], 'altScreenMode': 'always', **PERMISSIONS}
    # 原生恢复保留对话档案。重新发现本轮服务，防止前一份同名工具的缓存混入新声明。
    for cached in (app / 'mcp' / SERVER).glob('*.json'):
        cached.unlink()
    if caller:
        caller.configure(home, settings)
    else:
        (home / '.gemini/config/mcp_config.json').unlink(missing_ok=True)
    atomic_json(app / 'settings.json', settings)
    publish_access_document(home, snapshot)
    return home, work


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

    def __init__(self, image, home, work, model, proxy, resume):
        """建立交互进程。@param image 封存 ELF FD。@param home 账号私有目录。
        @param work 本会话工作区。@param model 已选模型。@param proxy 既有代理。
        @param resume 原厂会话 UUID 或空。@return 无。
        """
        self.pending = bytearray()
        self.before_prompt_write = None
        self.recent = b''
        self.partial = b''
        rows = 32
        columns = 120
        # 已登记内核的长工作路径会使原厂页首换行，重绘时可卷走本轮输入锚点。
        # 工作路径按字节给出显示宽度上界。现有列宽容不下页首时，再为图标和留白扩列。
        work_width = len(os.fsencode(work))
        if work_width + 20 > columns:
            columns = work_width + 40
        size = struct.pack('HHHH', rows, columns, 0, 0)
        self.projection = TextProjection(columns, rows)
        self.master, slave = os.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
            os.set_blocking(self.master, False)
            env = {'HOME': str(home), 'TMPDIR': str(private_dir(home / 'tmp')), 'PATH': '/usr/bin:/bin',
                   'SHELL': '/bin/sh', 'LANG': 'C.UTF-8', 'TERM': 'xterm-256color',
                   'AGY_CLI_DISABLE_AUTO_UPDATE': 'true', 'GIT_CONFIG_NOSYSTEM': '1',
                   'NO_PROXY': '127.0.0.1,localhost'}
            if proxy:
                env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
            command = ['/usr/bin/setsid', '--ctty', f'/proc/self/fd/{image}', '--model', model, '--agent', AGENT_NAME]
            if resume:
                command.extend(['--resume', resume])
            self.process = subprocess.Popen(command, cwd=work, env=env, stdin=slave, stdout=slave,
                                            stderr=slave, pass_fds=(image,))
        except Exception:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    def advance(self, until, cancelled):
        """推进 PTY 输入和读取，使用原请求截止。@param until 单调截止。@param cancelled 原取消通知。@return 无。"""
        if cancelled.is_set():
            raise InputError('request_cancelled')
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise InputError('request_deadline_exceeded')
        if self.process.poll() is not None:
            raise InputError('agy_tui_process_ended')
        readable, writable, _ = select.select([self.master], [self.master] if self.pending else [], [], min(remaining, .05))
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
            self.projection.feed(block)
        if writable:
            if self.before_prompt_write is not None:
                if cancelled.is_set():
                    raise InputError('request_cancelled')
                # 本次写可能只交付部分字节，写入开始后由宿主按状态待核对处理。
                before_write, self.before_prompt_write = self.before_prompt_write, None
                before_write()
            try:
                count = os.write(self.master, self.pending)
            except BlockingIOError:
                return
            del self.pending[:count]

    def send(self, prompt, *, before_write=None):
        """将业务文本作为一次 bracketed paste 送入已就绪编辑区。
        @param prompt 已核验文本。@param before_write 首次尝试写入本轮正文前调用。@return 无。
        """
        self.recent = b''
        self.before_prompt_write = before_write
        self.pending.extend(b'\x1b[200~' + prompt.encode() + b'\x1b[201~\r')

    def close(self):
        """关闭原 PTY 并收口原进程组。@return 进程退出码。"""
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
            os.close(self.master)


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


def _answer(home, resume, cursor, prompt, model, visible_prefix='', *, after_planner=None, cancel_receipt=False):
    brain = home / TRANSCRIPT
    if not brain.is_dir():
        return None, None, False
    roots = [brain / resume] if resume else list(brain.iterdir())
    for root in roots:
        if not _native_id(root):
            continue
        transcript = root / '.system_generated/logs/transcript_full.jsonl'
        if not transcript.is_file() or not transcript.resolve().is_relative_to(home):
            continue
        user = f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'
        matched = False
        projectable = True
        answer = None
        failed_step = None
        cancelled_step = None
        usage_by_step = {}
        with transcript.open('rb') as stream:
            for line in stream:
                if not line.endswith(b'\n'):
                    if cancel_receipt:
                        return root.name, None, False
                    break
                row = json.loads(line)
                step = row['step_index']
                kind, content = row['type'], row.get('content')
                explicit_input = (kind == 'USER_INPUT' and row['source'] == 'USER_EXPLICIT'
                                  and isinstance(content, str) and content.startswith(user))
                if step <= cursor:
                    if explicit_input:
                        # 同字面旧输入在冷恢复后可能重新出现，网格锚点无法区分这两轮。
                        projectable = False
                    if (visible_prefix and kind == 'PLANNER_RESPONSE' and row['source'] == 'MODEL'
                            and isinstance(content, str) and visible_prefix in content):
                        # 当前网格片段也出现在旧回复里，等可归属的新内容或原生完成档案。
                        projectable = False
                    continue
                if kind == 'USER_INPUT':
                    if matched:
                        raise InputError('agy_tui_turn_ownership_changed')
                    matched = explicit_input and (not cancel_receipt or row['status'] == 'DONE')
                elif matched and after_planner is not None and step <= after_planner:
                    continue
                elif cancelled_step is not None and kind != 'ERROR_MESSAGE':
                    # 原厂若在中断后继续写入业务步骤，本轮已不具备安全的热续依据。
                    raise InputError('agy_tui_turn_ownership_changed')
                elif matched and kind == 'ERROR_MESSAGE':
                    if (answer is not None or failed_step != step - 1
                            or row.get('source') != 'SYSTEM' or row.get('status') != 'DONE'):
                        raise InputError('agy_tui_native_error')
                    # 已归属的失败模型步骤之后可有原厂重试提示。先等待该轮的后续步骤。
                    projectable = False
                elif matched and kind == 'PLANNER_RESPONSE' and row['status'] == 'ERROR':
                    if answer is not None or row['source'] != 'MODEL' or row.get('model') != model:
                        raise InputError('agy_tui_unverified_answer')
                    if cancel_receipt and row.get('error') == 'context canceled by user':
                        cancelled_step = step
                    failed_step = step
                    usage_by_step[step] = _model_usage(row)
                    projectable = False
                elif matched and kind == 'PLANNER_RESPONSE' and row['status'] == 'DONE':
                    native_calls = row.get('tool_calls', [])
                    if (answer is not None or row['source'] != 'MODEL' or row.get('model') != model
                            or not isinstance(native_calls, list) or not native_calls and not content
                            or content is not None and not isinstance(content, str)):
                        raise InputError('agy_tui_unverified_answer')
                    usage_by_step[step] = _model_usage(row)
                    # 只累计归属本轮且每一步都有观测值的字段，同一步最多记一次。
                    usage = {key: sum(attempt[key] for attempt in usage_by_step.values())
                             for key in usage_by_step[step] if all(key in attempt for attempt in usage_by_step.values())}
                    # 原厂输出计数含思考量。把合计单独交给宿主，保留 Gemini 分项未知。
                    output_tokens = usage.pop('output_tokens', None)
                    answer = {'session': root.name, 'step': step, 'text': content or '', 'usage': usage,
                              'output_tokens': output_tokens}
                    if native_calls:
                        answer['native_calls'] = native_calls
                        projectable = False
                elif matched and kind not in ('SYSTEM_MESSAGE', 'PLANNER_RESPONSE'):
                    # 额外原生步骤可能有各自的界面区块，正文归属此时由完成档案确认。
                    projectable = False
        if matched:
            if cancel_receipt:
                return root.name, {'cancelled_step': cancelled_step} if cancelled_step is not None else None, False
            return root.name, answer, projectable
    return None, None, False


class Conversation:
    """保留同一受管会话的真实 PTY 和当前档案坐标。"""

    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None):
        """在原生目录新建或恢复进程。@param image 已验执行体。@param folder 原会话目录。
        @param snapshot 当前受管 AT。@param proxy 原账号代理。@param model 已选模型。
        @param previous 已确认上轮坐标。@param tools 标准 MCP 声明。@return 无。
        """
        self.tools = tools or []
        self.caller = CallerTools(folder, self.tools) if self.tools else None
        self.prompt = None
        self.after_planner = None
        self.model = model
        self.resume = previous['session'] if previous else None
        self.cursor = previous['step'] if previous else -1
        self.worker_id = str(uuid4())
        self.closed = False
        self.ready = False
        self.interrupted_step = None
        try:
            self.home, work = _paths(folder, snapshot, self.caller) if self.caller else _paths(folder, snapshot)
            if self.resume and not (self.home / '.gemini/antigravity-cli/conversations' / (self.resume + '.db')).is_file():
                raise InputError('agy_tui_session_missing')
            self.terminal = Terminal(image, self.home, work, model, proxy, self.resume)
        except Exception:
            if self.caller:
                self.caller.close()
            (folder / 'home' / TOKEN_PATH).unlink(missing_ok=True)
            raise

    def alive(self):
        """确认原厂进程仍存活。@return 原终端是否可复用。"""
        return not self.closed and self.terminal.process.poll() is None

    def ask(self, prompt, until, cancelled, *, project=None, before_write=None):
        """提交新的本会话文字并读取原生档案。@param prompt 冻结正文。
        @param until 原单调截止。@param cancelled 原取消通知。
        @param project SSE 正文回调或空。@param before_write 首次写入本轮输入前的宿主回调。
        @return 同轮未发正文与用量。
        """
        terminal = self.terminal
        if not self.ready:
            while READY not in ANSI.sub(b'', terminal.recent):
                terminal.advance(until, cancelled)
            # 原厂可以在工具发现期间重绘冷恢复的历史。就绪提示一经读到即可保留。
            while self.caller and not self.caller.listed(self.home):
                terminal.advance(until, cancelled)
            self.ready = True
        if self.interrupted_step is not None:
            self._continue_interrupted(until, cancelled)
        if self.prompt is not None:
            raise InputError('agy_tui_session_busy')
        self.prompt = prompt
        self.after_planner = None
        # 工具卡片和批准提示有独立的终端重绘。使用原生步骤的精确正文。
        projection = terminal.projection if project and not self.caller else None
        if projection:
            projection.begin(prompt)
        terminal.send(prompt, before_write=before_write)
        try:
            return self._wait(until, cancelled, projection, project)
        except InputError as error:
            if str(error) == 'request_cancelled':
                self._interrupt()
            raise

    def _interrupt(self):
        # 结束进程本身可能让原厂在 --resume 时继续已取消的轮次。
        terminal = self.terminal
        unsubmitted = terminal.before_prompt_write is not None
        terminal.pending.clear()
        terminal.before_prompt_write = None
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
                _, receipt, _ = _answer(self.home, self.resume, self.cursor, self.prompt, self.model,
                                         after_planner=self.after_planner, cancel_receipt=True)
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
            _, receipt, _ = _answer(self.home, self.resume, self.cursor, self.prompt, self.model, cancel_receipt=True)
        except (OSError, ValueError, KeyError, TypeError) as error:
            if isinstance(error, InputError) and str(error) in ('request_cancelled', 'request_deadline_exceeded'):
                raise
            raise InputError('agy_tui_session_uncertain') from None
        if (not self.alive() or not terminal.projection.interrupted_editor()
                or not receipt or receipt['cancelled_step'] != self.interrupted_step):
            raise InputError('agy_tui_session_uncertain')
        self.cursor, self.interrupted_step, self.prompt = self.interrupted_step, None, None

    def _wait(self, until, cancelled, projection, project):
        terminal = self.terminal
        sent = ''
        while True:
            terminal.advance(until, cancelled)
            # 同进程差分重绘可能没有再次输出快捷键提示。以本轮原生完成档案确认回复。
            if not terminal.pending:
                prefix = projection.prefix() if projection else ''
                owner, answer, projectable = _answer(self.home, self.resume, self.cursor, self.prompt, self.model,
                                                     prefix, after_planner=self.after_planner)
                if answer:
                    if not answer['text'].startswith(sent):
                        raise InputError('agy_tui_stream_mismatch')
                    if 'native_calls' in answer:
                        if not self.caller:
                            raise InputError('agy_tui_native_tool_mismatch')
                        calls = self.caller.observe(self.home, answer)
                        if not calls:
                            continue
                        answer.pop('native_calls')
                        self.resume, self.after_planner = owner, answer['step']
                        return {**answer, 'calls': calls, 'worker_id': self.worker_id}
                    self.resume, self.cursor = answer['session'], answer['step']
                    self.prompt = None
                    return {**answer, 'text': answer['text'][len(sent):], 'worker_id': self.worker_id}
                if owner and projectable and len(prefix) > len(sent) and prefix.startswith(sent):
                    project(owner, self.worker_id, prefix[len(sent):])
                    sent = prefix

    def resume_tools(self, results, until, cancelled, *, project=None, on_delivered=None):
        """向同一批原生调用交付一次结果并等待后续模型步骤。
        @param results 含原调用 ID、名称和结构化回填的有序列表。@param until 原单调截止。
        @param cancelled 本轮取消通知。@param project 正文回调。@param on_delivered 原 RPC 结果交付回调。
        @return 下一批工具或完成档案。
        """
        if not self.caller or self.prompt is None or self.after_planner is None:
            raise InputError('gemini_pending_results_mismatch')
        self.caller.accept(results)
        while True:
            self.terminal.advance(until, cancelled)
            if self.caller.deliver():
                if on_delivered:
                    on_delivered()
                return self._wait(until, cancelled, None, project)

    def close(self):
        """收口实际原生进程并移除 AT 副本。@return 无。"""
        if self.closed:
            return
        self.closed = True
        try:
            self.terminal.close()
        finally:
            if self.caller:
                self.caller.close()
            (self.home / TOKEN_PATH).unlink(missing_ok=True)


def run_turn(image, folder, snapshot, proxy, model, prompt, until, cancelled, previous, *, project=None):
    """运行独立原厂交互轮并核对结束档案。
    @param image 固定 ELF FD。@param folder 会话根。@param snapshot 同代 AT-only 快照。
    @param proxy 账号代理。@param model 已选公开模型。@param prompt 原文本。
    @param until 原单调截止。@param cancelled 取消通知。@param previous 历史原厂坐标或空。
    @param project SSE 正文回调或空。@return 原厂会话、步骤、未发正文和实际用量。
    """
    actor = Conversation(image, folder, snapshot, proxy, model, previous)
    try:
        return actor.ask(prompt, until, cancelled, project=project)
    finally:
        actor.close()
