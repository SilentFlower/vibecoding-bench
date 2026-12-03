"""账号发送器的 AGY 官方交互监督器。"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from runtime_files import atomic_json, atomic_text, private_directory

from . import interactive, tui_caller_stdio, tui_caller_tools
from .adapter import INTERACTIVE, installed_revision
from .contract import InputError
from .credentials import read_private
from .gemini_contract import continuation_results
from .image_pool import ImagePool
from .process_memory import cgroup_memory
from .storage import Output, digest, private_dir
from .supervisor import EXTRA_WORKER_IDLE_SECONDS, GENERATION_SECONDS, TOOL_WAIT_SECONDS, Supervisor, deadline, validate_submission
from .tui_catalog import BUILTIN, Catalog

SESSION_KEY = re.compile('[0-9a-f]{64}')
WORKSPACE_KEY = re.compile('[0-9a-f]{32}')


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _history_key(contents, seed=''):
    for turn in contents:
        if not isinstance(turn, dict) or not isinstance(turn.get('parts'), list):
            raise InputError('agy_tui_history_mismatch')
        # 同一段正文的 SSE 分帧不改变内容身份。调用、结果和其它 Part 的顺序仍参与比较。
        parts, text = [], []
        for item in turn['parts']:
            if not isinstance(item, dict):
                raise InputError('agy_tui_history_mismatch')
            if set(item) == {'text'} and isinstance(item['text'], str):
                text.append(item['text'])
            else:
                if text:
                    parts.append({'text': ''.join(text)})
                    text.clear()
                parts.append(item)
        if text:
            parts.append({'text': ''.join(text)})
        seed = _digest([seed, {**turn, 'parts': parts}])
    return seed


@dataclass
class TurnJob:
    """冻结调用方和原轮取消信号，直到物理收口完成。"""

    api_token_id: int
    cancelled: threading.Event
    value: dict
    until: float
    scope: str | None
    revision: str
    cancellable: bool = True
    calls: list | None = None
    model_parts: list | None = None
    receipt: tuple | None = None
    following: 'TurnJob | None' = None


@dataclass
class InterruptedConversation:
    """记录同一活终端的待核对轮和此前已确认的检查点。"""

    active: dict
    checkpoint: dict


@dataclass
class IdleConversation:
    """归属和凭据均已冻结的空闲交互会话。"""

    actor: interactive.Conversation
    revision: str
    generation: int
    expires_at: int
    idle_since: float
    interruption: InterruptedConversation | None = None


class TuiSupervisor:
    """沿同一账号绑定保留独立会话及原物理许可。"""

    def __init__(self, config):
        """冻结实际环境与官方制品。@param config 发送器私有配置。@return 无。"""
        if config['source_sha256'] != interactive.SOURCE_SHA:
            raise ValueError('AGY TUI 源摘要失配')
        limit = config['memory_mib']
        memory = cgroup_memory()['max_bytes']
        if memory != ('unlimited' if limit == 0 else limit * 1024 ** 2):
            raise ValueError('AGY TUI 容器内存预算失配')
        self.config = config
        self.root = private_dir(config['work_root'])
        self.sessions = private_dir(config['session_root'])
        self.catalog = Catalog(config['tui_catalog'], config) if config.get('tui_catalog') else None
        self.pool = ImagePool(config['binary_path'], source_identity=(interactive.SOURCE_BYTES, interactive.SOURCE_SHA))
        self.revision = (installed_revision(config.get('adapter_revision'), INTERACTIVE,
                         (__file__, interactive.__file__, tui_caller_stdio.__file__, tui_caller_tools.__file__))
                         or digest(Path(interactive.__file__)))
        self.condition = threading.Condition()
        self.jobs = {}
        self.finished = deque(maxlen=256)
        self.receipts = OrderedDict()
        self.controls = {}
        self.attached = set()
        self.idle = OrderedDict()
        self.running = 0
        self.closed = False
        self.credential_generation = 0
        self.credential_identity = None
        self.output = Output()
        self.reaper = threading.Thread(target=self._reap, daemon=True)
        self.reaper.start()

    def emit(self, kind, request_id=None, **fields):
        """发出与原环境绑定的控制回执。@param kind 事件名。@param request_id 原作业。@param fields 回执字段。@return 无。"""
        self.output.emit({'protocol': 'agy-account-supervisor', 'schema_version': 1, 'type': kind,
            'account_id': self.config['account_id'], 'environment_id': self.config['environment_id'],
            'environment_generation': self.config['environment_generation'], 'request_id': request_id,
            'source_sha256': interactive.SOURCE_SHA, 'backend': INTERACTIVE, 'protocol_version': 2,
            'adapter_revision': self.revision, **fields})

    def submit(self, raw):
        """确认请求能力和独立会话后登记作业。@param raw 已鉴权的私有提交。@return 无。"""
        if raw.get('type') != 'submit' or any(raw.get(key) for key in (
                'system_prompt_policy', 'gif_frames', 'disable_safety_filtering', 'full_egress')):
            raise InputError('agy_tui_operation_unsupported')
        projection = raw.get('tui_projection', False)
        if type(projection) is not bool:
            raise InputError('agy_tui_projection_invalid')
        value = validate_submission({key: item for key, item in raw.items()
            if key not in ('client_session', 'tui_projection', 'previous_tool_attempt', 'previous_tool_revision')}, self.config)
        value['tui_projection'] = projection
        body = value['body']
        original = raw.get('previous_tool_attempt')
        expected_revision = raw.get('previous_tool_revision')
        if (original is None) != (expected_revision is None):
            raise InputError('tool_continuation_identity')
        value['tool_definitions'] = interactive.tool_definitions(body)
        plain = {key: item for key, item in body.items() if key not in ('tools', 'toolConfig')}
        history = []
        prompt = None
        if original is None:
            contents = plain.get('contents')
            if not isinstance(contents, list) or not contents:
                raise InputError('agy_tui_input_unsupported')
            history = contents[:-1]
            prompt, _ = interactive.text_turn({**plain, 'contents': contents[-1:]})
        else:
            # 回填的最后一条是工具结果。本次业务参数仍须经过首轮相同的能力检查。
            interactive.text_turn({**plain, 'contents': [{'role': 'user', 'parts': [{'text': '工具回执'}]}]})
        until = deadline(value['deadline_unix_ms'], GENERATION_SECONDS)
        session = raw.get('client_session')
        scope = None
        if session is not None:
            if not isinstance(session, str) or not SESSION_KEY.fullmatch(session):
                raise InputError('agy_tui_session_invalid')
            identity = [value[key] for key in ('account_id', 'environment_id', 'environment_generation', 'api_token_id')]
            scope = hashlib.sha256(json.dumps([*identity, session]).encode()).hexdigest()
            if prompt is not None:
                value['prompt_sha256'] = hashlib.sha256(prompt.encode()).hexdigest()
        if history and not scope:
            raise InputError('agy_tui_external_history_unsupported')
        snapshot = value['credential_snapshot']
        generation = snapshot['credential_generation']
        token = hashlib.sha256(snapshot['access_token'].encode()).digest()
        request_id = value['request_id']
        with self.condition:
            if self.closed or request_id in self.jobs or request_id in self.finished:
                raise InputError('request_already_registered')
            if generation < self.credential_generation or generation == self.credential_generation and token != self.credential_identity:
                raise InputError('stale_credential_generation')
            if original is not None:
                self._attach(original, value, until, scope, expected_revision)
                return
            if scope in self.attached:
                raise InputError('agy_tui_session_busy')
            chosen = self._choose(scope, value['model'], value.get('prompt_sha256'))
            self.credential_generation, self.credential_identity = generation, token
            if value['tool_definitions'] and not callable(getattr(chosen[3], 'tool_definitions', None)):
                raise InputError('agy_tui_caller_tools_unsupported:/body/tools')
            job = TurnJob(value['api_token_id'], threading.Event(), value, until, scope, chosen[2])
            self.jobs[request_id] = job
            if scope:
                self.attached.add(scope)
            try:
                threading.Thread(target=self._execute, args=(value, prompt, history, until, scope, job.cancelled, chosen),
                                 daemon=True).start()
            except RuntimeError:
                self.jobs.pop(request_id)
                self.attached.discard(scope)
                raise InputError('agy_tui_start_failed') from None

    def _attach(self, previous, value, until, scope, revision):
        original = self.jobs.get(previous) if isinstance(previous, str) else None
        if (not original or not original.calls or not original.receipt or original.following
                or original.cancelled.is_set() or time.monotonic() >= original.until
                or original.scope != scope or original.revision != revision
                or any(value[key] != original.value[key] for key in ('api_token_id', 'model', 'native_model'))
                or value['credential_snapshot'] != original.value['credential_snapshot']
                or original.receipt[0] != _digest(value['body']['contents'])):
            raise InputError('tool_continuation_identity')
        if ('tools' in value['body'] or 'toolConfig' in value['body']) and value['tool_definitions'] != original.value['tool_definitions']:
            raise InputError('gemini_pending_results_mismatch')
        value['tool_definitions'] = original.value['tool_definitions']
        following = TurnJob(original.api_token_id, original.cancelled, value, until, scope, revision)
        self.jobs[value['request_id']] = following
        original.following = following
        self.condition.notify_all()

    def finish_tools(self, value, done):
        """核对原等待工具的回填并暂存到同一作业。@param value 认证控制输入。@param done 私有完成通知。@return 无。"""
        request_id = value['request_id']
        previous = value['previous_request_id']
        try:
            body = value['body']
            key = _digest(body['contents'])
            with self.condition:
                job = self.jobs.get(previous)
                if job is None:
                    saved = self.receipts.get(previous)
                    if not saved or saved[0:2] != (value['api_token_id'], key) or time.monotonic() >= saved[2]:
                        raise InputError('tool_completion_failed')
                elif (job.api_token_id != value['api_token_id'] or not job.calls
                        or job.cancelled.is_set() or time.monotonic() >= job.until or value.get('gif_frames')):
                    raise InputError('tool_completion_failed')
                elif job.receipt:
                    if job.receipt[0] != key:
                        raise InputError('gemini_pending_results_mismatch')
                else:
                    results = continuation_results(job.value['body'], job.calls, body)
                    count = len(job.value['body']['contents'])
                    model, *users = body['contents'][count:]
                    if _history_key([model]) != _history_key([{'role': 'model', 'parts': job.model_parts}]):
                        raise InputError('gemini_pending_call_mismatch')
                    # 保持原生调用次序，阻止未申报的额外用户输入混入正在等待的 MCP。
                    identities = {call['id']: call['name'] for call in job.calls}
                    for user in users:
                        for part in user['parts']:
                            result = part.get('functionResponse', {})
                            if (set(part) != {'functionResponse'} or set(result) != {'id', 'name', 'response'}
                                    or identities.pop(result['id'], None) != result['name']):
                                raise InputError('gemini_pending_results_mismatch')
                    if identities:
                        raise InputError('gemini_pending_results_mismatch')
                    if ('tools' in body or 'toolConfig' in body) and interactive.tool_definitions(body) != job.value['tool_definitions']:
                        raise InputError('gemini_pending_results_mismatch')
                    job.receipt = (key, [{'id': call['id'], 'name': call['name'], 'response': result}
                                         for call, result in zip(job.calls, results, strict=True)])
            self.emit('tools_finished', request_id, previous_request_id=previous)
        except Exception as error:
            self.emit('control_error', request_id,
                      code=str(error) if isinstance(error, InputError) else 'gemini_pending_results_mismatch')
        finally:
            done.set()
            with self.condition:
                self.controls.pop(request_id, None)
                self.condition.notify_all()

    def _choose(self, scope, model, prompt_sha256):
        previous = None
        required_actor = None
        if scope:
            folder = self.sessions / scope
            try:
                previous = read_private(folder / 'session.json')
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                raise InputError('agy_tui_session_uncertain') from None
            legacy_pending = previous == {'phase': 'active', 'model': model}
            if previous is not None and not legacy_pending:
                if previous.get('phase') == 'active':
                    required_actor = self.idle.get(scope)
                    if (not required_actor or not required_actor.interruption
                            or required_actor.interruption.active != previous or not required_actor.actor.alive()):
                        raise InputError('agy_tui_session_uncertain')
                    # 仅内存中的原进程可使用此检查点。磁盘上的 active 继续阻止冷启动。
                    previous = required_actor.interruption.checkpoint
                workspace = previous.get('workspace')
                if (previous.get('phase') not in ('ready', 'empty')
                        or workspace is not None and (not isinstance(workspace, str) or not WORKSPACE_KEY.fullmatch(workspace))):
                    raise InputError('agy_tui_session_uncertain')
                if previous.get('model') != model:
                    raise InputError('agy_tui_session_model_changed')
            for name, code in (('cancelled', 'agy_tui_turn_cancelled'), ('unresolved', 'agy_tui_session_uncertain')):
                receipt = folder / name / (prompt_sha256 + '.json')
                if receipt.exists() or receipt.is_symlink():
                    raise InputError(code)
            if legacy_pending:
                if scope in self.idle:
                    raise InputError('agy_tui_session_uncertain')
                previous = self._restore_legacy(folder, model, prompt_sha256)
        try:
            kernel = self.catalog.selection()['active'] if self.catalog else BUILTIN
            if previous:
                kernel = previous.get('kernel', BUILTIN)
            if kernel == BUILTIN:
                return previous, kernel, self.revision, interactive, required_actor
            if not self.catalog:
                raise ValueError('原适配包目录不可用')
            module = self.catalog.load(kernel)
        except (OSError, ValueError, TypeError, AttributeError):
            raise InputError('agy_tui_adapter_unavailable') from None
        return previous, kernel, kernel, module, required_actor

    def _restore_legacy(self, folder, model, prompt_sha256):
        try:
            proof = read_private(folder / 'legacy-recovery.json')
            fields = {'schema_version', 'scope', 'model', 'source_sha256', 'request_id',
                      'prompt_sha256', 'session', 'step', 'archive_sha256', 'database_sha256'}
            if (set(proof) != fields or type(proof['schema_version']) is not int or proof['schema_version'] != 1
                    or proof['scope'] != folder.name or proof['model'] != model
                    or proof['source_sha256'] != interactive.SOURCE_SHA or type(proof['step']) is not int
                    or proof['step'] < 0 or not SESSION_KEY.fullmatch(proof['prompt_sha256'])
                    or proof['prompt_sha256'] == prompt_sha256
                    or any(str(UUID(proof[key])) != proof[key] for key in ('request_id', 'session'))):
                raise ValueError
            native = proof['session']
            brain = folder / 'home' / interactive.TRANSCRIPT
            archive = brain / native / '.system_generated/logs/transcript_full.jsonl'
            database = brain.parent / 'conversations' / (native + '.db')
            for path, key in ((archive, 'archive_sha256'), (database, 'database_sha256')):
                if (path.resolve(strict=True) != path or not path.is_file()
                        or not SESSION_KEY.fullmatch(proof[key]) or digest(path) != proof[key]):
                    raise ValueError
            wal = database.with_name(database.name + '-wal')
            # 主库摘要覆盖已合并的状态。未合并的事务需另行对账。
            if wal.is_symlink() or (wal.exists() and wal.stat().st_size):
                raise ValueError
            with archive.open('rb') as stream:
                last = deque(stream, maxlen=1)
            if not last or not last[0].endswith(b'\n'):
                raise ValueError
            row = json.loads(last[0])
            if not isinstance(row, dict) or (row.get('step_index'), row.get('type'), row.get('status'),
                    row.get('source'), row.get('model')) != (proof['step'], 'PLANNER_RESPONSE', 'DONE', 'MODEL', model):
                raise ValueError
            checkpoint = {'phase': 'ready', 'session': native, 'step': proof['step'], 'model': model,
                          'kernel': BUILTIN, 'workspace': None}
            directory = folder / 'unresolved'
            private_directory(directory)
            # 先持久化原轮防重。中途退出或旧宿主再次留下 active 时，同一回执不能再次放行。
            atomic_text(directory / (proof['prompt_sha256'] + '.json'),
                        json.dumps({'request_id': proof['request_id']}), replace=False)
            atomic_json(folder / 'session.json', checkpoint)
        except (OSError, ValueError, TypeError, AttributeError):
            raise InputError('agy_tui_session_uncertain') from None
        return checkpoint

    def _reap(self):
        with self.condition:
            while not self.closed:
                now = time.monotonic()
                for scope, item in list(self.idle.items()):
                    if (item.generation != self.credential_generation or not item.actor.alive()
                            or item.expires_at <= time.time_ns() // 1_000_000
                            or now - item.idle_since >= EXTRA_WORKER_IDLE_SECONDS):
                        self.idle.pop(scope)
                        item.actor.close()
                self.condition.wait(1)

    def _turn(self, folder, scoped, image, value, prompt, until, cancelled, chosen, actor, project, follow, retire, projected):
        previous, kernel, _, module, required_actor = chosen
        ready = previous if previous and previous['phase'] == 'ready' else None
        workspace = previous.get('workspace') if previous else None
        native_root = private_dir(private_dir(folder / 'workspaces') / workspace) if workspace else folder
        state = folder / 'session.json'
        keep_actor = (scoped or bool(value['tool_definitions'])) and hasattr(module, 'Conversation')
        tracks_submission = keep_actor and getattr(module, 'TRACKS_SUBMISSION', False) is True
        may_have_submitted = not tracks_submission
        restore = ready or {'phase': 'empty', 'model': value['model'], 'kernel': kernel,
                            'workspace': UUID(value['request_id']).hex}
        if required_actor:
            restore = required_actor.interruption.active

        def before_write():
            nonlocal may_have_submitted
            may_have_submitted = True

        if scoped:
            # 未确认的原轮进入对账状态，防止崩溃后把同一用户轮再次投给模型。
            checkpoint = {'session': ready['session'], 'step': ready['step']} if ready else {}
            active_state = {'phase': 'active', 'model': value['model'], 'kernel': kernel, **checkpoint,
                'workspace': workspace, 'request_id': value['request_id'], 'prompt_sha256': value['prompt_sha256']}
            atomic_json(state, active_state)
        try:
            options = {'project': project} if value['tui_projection'] and getattr(module, 'TEXT_PROJECTION', False) else {}
            if keep_actor:
                if actor is None:
                    actor = module.Conversation(image, native_root, value['credential_snapshot'], self.config['proxy_url'],
                        value['model'], ready, **({'tools': value['tool_definitions']} if value['tool_definitions'] else {}))
                if tracks_submission:
                    options['before_write'] = before_write
                answer = actor.ask(prompt, until, cancelled, **options)
            else:
                answer = module.run_turn(image, native_root, value['credential_snapshot'], self.config['proxy_url'],
                    value['model'], prompt, until, cancelled, ready, **options)
            current = value
            while answer.get('calls'):
                current, until, results = follow(answer, actor)
                try:
                    answer = actor.resume_tools(results, until, cancelled,
                                                project=project if current['tui_projection'] else None,
                                                on_delivered=lambda: retire('completed'))
                except Exception:
                    retire('cancelled' if cancelled.is_set() else 'error')
                    raise
            with self.condition:
                if scoped:
                    if cancelled.is_set():
                        self._record_cancelled(folder, value, ready)
                        atomic_json(state, restore)
                    else:
                        # 从已确认的公共输入及原生回答生成前缀凭据，后续包含工具的完整历史据此接回原 SID。
                        contents = current['body']['contents']
                        seed = ready.get('history_key', '') if ready and len(value['body']['contents']) == 1 else ''
                        last = {'role': 'model', 'parts': [{'text': ''.join(projected) + answer['text']}]}
                        atomic_json(state, {'phase': 'ready', 'session': answer['session'], 'step': answer['step'],
                            'model': value['model'], 'kernel': kernel, 'workspace': workspace,
                            'structured_history': bool(current is not value or ready and ready.get('structured_history')),
                            'history_key': _history_key([*contents, last], seed)})
                # 模型与本轮状态已收口，迟到的取消不能再改变已发布的结果。
                self.jobs[current['request_id']].cancellable = False
        except Exception as error:
            if (scoped and ready and may_have_submitted and cancelled.is_set()
                    and isinstance(error, InputError) and str(error) == 'request_cancelled'
                    and getattr(actor, 'interrupted_step', None) is not None and actor.resume == ready['session']):
                try:
                    self._record_cancelled(folder, value, ready)
                except Exception:
                    actor.close()
                    raise
                return None, actor, InterruptedConversation(active_state, ready)
            if actor:
                actor.close()
            # 1.5.20 写下本轮取消错误后，冷启动仍可能重投原轮。输入可能已写入时保留 active 待核对。
            if scoped and not may_have_submitted:
                with self.condition:
                    if not self.closed:
                        if cancelled.is_set():
                            self._record_cancelled(folder, value, ready)
                        atomic_json(state, restore)
                if required_actor and isinstance(error, InputError) and str(error) == 'agy_tui_process_ended':
                    raise InputError('agy_tui_session_uncertain') from None
            raise
        return answer, actor, None

    def _record_cancelled(self, folder, value, ready):
        receipt = private_dir(folder / 'cancelled') / (value['prompt_sha256'] + '.json')
        checkpoint = {'session': ready['session'], 'after_step': ready['step']} if ready else {}
        atomic_json(receipt, {'request_id': value['request_id'], **checkpoint})

    def _response(self, value, revision, session, worker_id, text, usage=None, *, output_tokens=None, calls=()):
        parts = ([{'text': text}] if text else []) + [{'functionCall': call} for call in calls]
        frame = {}
        if parts:
            frame['candidates'] = [{'index': 0, 'content': {'role': 'model', 'parts': parts}}]
        if usage:
            frame['usageMetadata'] = usage
        if frame or output_tokens is not None:
            wire = base64.b64encode(json.dumps(frame, ensure_ascii=False).encode()).decode()
            data = {'data_base64': wire}
            if output_tokens is not None:
                data['output_tokens'] = output_tokens
            self.emit('native_event', value['request_id'], adapter_revision=revision,
                credential_generation=value['credential_snapshot']['credential_generation'],
                event={'type': 'gemini_response', 'native_cascade_id': session, 'worker_id': worker_id,
                    'data': data})

    def _execute(self, value, prompt, history, until, scope, cancelled, chosen):
        request_id = value['request_id']
        revision = chosen[2]
        generation = value['credential_snapshot']['credential_generation']
        expires_at = value['credential_snapshot']['expires_at']
        active = False
        actor = None
        status = 'error'
        local_rejection = None
        interruption = None
        required_actor = chosen[4]
        observed = {}
        projected = []
        original = self.jobs[request_id]
        retiring = None

        def retire(result):
            nonlocal retiring
            if retiring is None:
                return
            with self.condition:
                old_id = retiring.value['request_id']
                self.emit('native_event', old_id, adapter_revision=revision, credential_generation=generation,
                          event={'type': 'tool_turn_finalized', 'status': result, **observed})
                self.emit('job_finalized', old_id, adapter_revision=revision, status=result)
                self.jobs.pop(old_id)
                self.finished.append(old_id)
                if result == 'completed':
                    self.receipts[old_id] = (retiring.api_token_id, retiring.receipt[0], retiring.until)
                    if len(self.receipts) > self.finished.maxlen:
                        self.receipts.popitem(last=False)
                retiring = None
                self.condition.notify_all()

        def follow(answer, actor):
            nonlocal original, retiring, request_id, value
            with self.condition:
                if cancelled.is_set():
                    raise InputError('request_cancelled')
                session, worker = answer['session'], answer['worker_id']
                observed.update(native_cascade_id=session, worker_id=worker)
                calls = answer['calls']
                names = {item['name'] for item in value['tool_definitions']}
                if (not calls or any(set(call) != {'name', 'id', 'args'} or call['name'] not in names
                        or not isinstance(call['id'], str) or not call['id'] or not isinstance(call['args'], dict)
                        for call in calls) or len({call['id'] for call in calls}) != len(calls)):
                    raise InputError('agy_tui_tool_identity_invalid')
                full_text = ''.join(projected) + answer['text']
                original.model_parts = ([{'text': full_text}] if full_text else []) + [{'functionCall': c} for c in calls]
                original.calls = calls
                expires = min(expires_at, time.time_ns() // 1_000_000 + TOOL_WAIT_SECONDS * 1000)
                original.until = time.monotonic() + max(0, (expires - time.time_ns() // 1_000_000) / 1000)
                self._response(value, revision, session, worker, answer['text'], answer['usage'],
                               output_tokens=answer.get('output_tokens'), calls=calls)
                self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                    event={'type': 'completed', 'native_tool_pending': True, 'native_tui_tool_wait': True,
                           'tool_wait_expires_at_ms': expires, 'cli_model': value['model'], **observed})
                while original.following is None and not cancelled.is_set():
                    remaining = original.until - time.monotonic()
                    if remaining <= 0 or not actor.alive():
                        break
                    self.condition.wait(min(remaining, 1))
                if original.following is None or cancelled.is_set():
                    raise InputError('request_cancelled' if cancelled.is_set() else 'tool_completion_failed')
                original.cancellable = False
                retiring, original = original, original.following
                results = retiring.receipt[1]
                value = original.value
                request_id = value['request_id']
                projected.clear()
                self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                          event={'type': 'request_accepted', **observed})
                return value, original.until, results

        def project(session, worker_id, text):
            if cancelled.is_set():
                raise InputError('request_cancelled')
            observed.update(native_cascade_id=session, worker_id=worker_id)
            projected.append(text)
            self._response(value, revision, session, worker_id, text)

        try:
            if history:
                # 同一作用域已占位，扫描旧档案时仍允许其他会话处理取消和新轮。
                try:
                    previous_key = (chosen[0] or {}).get('history_key')
                    if previous_key is not None and chosen[0].get('structured_history'):
                        if _history_key(history) != previous_key:
                            raise InputError('agy_tui_history_mismatch')
                    else:
                        _, texts = interactive.text_turn({'contents': value['body']['contents']})
                        interactive.verify_history(self.sessions / scope, chosen[0], texts)
                except InputError as error:
                    if cancelled.is_set():
                        raise
                    local_rejection = str(error)
                    return
            with self.condition:
                while self.running >= self.config['max_workers'] and not cancelled.is_set() and until > time.monotonic():
                    self.condition.wait(min(.25, max(0, until - time.monotonic())))
                if cancelled.is_set():
                    raise InputError('request_cancelled')
                if time.monotonic() >= until:
                    raise InputError('request_deadline_exceeded')
                if generation != self.credential_generation:
                    raise InputError('stale_credential_generation')
                retained = self.idle.get(scope)
                reusable = (retained and retained.revision == revision and retained.generation == generation
                            and retained.expires_at > time.time_ns() // 1_000_000 and retained.actor.alive()
                            and (getattr(retained.actor, 'tools', None) or []) == value['tool_definitions'])
                if required_actor and (retained is not required_actor or not reusable):
                    local_rejection = 'agy_tui_session_uncertain'
                    return
                if retained:
                    self.idle.pop(scope)
                    if reusable:
                        actor = retained.actor
                    else:
                        retained.actor.close()
                if not actor and self.running + len(self.idle) >= self.config['max_workers']:
                    _, victim = self.idle.popitem(last=False)
                    victim.actor.close()
                self.running += 1
                active = True
            image = self.pool.acquire()
            try:
                if scope:
                    answer, actor, interruption = self._turn(private_dir(self.sessions / scope), True, image, value, prompt,
                        until, cancelled, chosen, actor, project, follow, retire, projected)
                else:
                    with tempfile.TemporaryDirectory(prefix='agy-tui-', dir=self.root) as directory:
                        answer, actor, interruption = self._turn(Path(directory), False, image, value, prompt,
                            until, cancelled, chosen, None, project, follow, retire, projected)
            finally:
                os.close(image)
            if cancelled.is_set():
                raise InputError('request_cancelled')
            self._response(value, revision, answer['session'], answer.get('worker_id'), answer['text'], answer['usage'],
                           output_tokens=answer.get('output_tokens'))
            self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation, event={'type': 'completed',
                'native_cascade_id': answer['session'], 'cli_model': value['model'], 'worker_id': answer.get('worker_id'),
                'native_tool_pending': False})
            status = 'completed'
        except Exception as error:
            status = 'cancelled' if cancelled.is_set() else 'error'
            code = str(error) if isinstance(error, InputError) else 'agy_tui_execution_failed'
            if code == 'agy_tui_session_uncertain':
                local_rejection = code
            else:
                self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                          event={'type': status, 'code': code, **observed})
        finally:
            with self.condition:
                self.running -= int(active)
                if actor:
                    if (scope and (status == 'completed' or interruption) and not self.closed
                            and generation == self.credential_generation):
                        self.idle[scope] = IdleConversation(actor, revision, generation, expires_at,
                                                           time.monotonic(), interruption)
                    else:
                        actor.close()
                retire(status)
                if original.calls and original.cancellable:
                    self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                              event={'type': 'tool_turn_finalized', 'status': status, **observed})
                if original.following:
                    abandoned = original.following.value['request_id']
                    self.jobs.pop(abandoned, None)
                    self.finished.append(abandoned)
                    self.emit('job_finalized', abandoned, adapter_revision=revision, status=status)
                self.attached.discard(scope)
                self.jobs.pop(request_id)
                self.finished.append(request_id)
                if local_rejection:
                    self.emit('rejected', request_id, adapter_revision=revision, code=local_rejection)
                else:
                    self.emit('job_finalized', request_id, adapter_revision=revision, status=status)
                self.condition.notify_all()

    def cancel(self, request_id, api_token_id):
        """取消同一调用方的原会话作业。@param request_id 原作业。@param api_token_id 原调用方。@return 是否已登记。"""
        with self.condition:
            job = self.jobs.get(request_id)
            if job is None or job.api_token_id != api_token_id or not job.cancellable:
                return False
            job.cancelled.set()
            self.condition.notify_all()
            return True

    def status(self):
        """读取实际活动和执行体身份。@return 账号私有状态。"""
        with self.condition:
            residents = len(self.idle)
            return {'state': 'busy' if self.running else 'ready', 'capacity_protocol': 1,
                'active': self.running, 'workers': self.running + residents, 'idle_workers': residents, 'tool_waiting': sum(bool(job.calls) and job.cancellable for job in self.jobs.values()),
                'allocated_workers': self.running + residents, 'max_workers': self.config['max_workers'],
                'source_sha256': interactive.SOURCE_SHA, 'adapter_revision': self.revision,
                'selection': self.catalog.selection() if self.catalog else {'active': BUILTIN}}

    def close(self):
        """撤销原 PTY 并交还监督器。@return 无。"""
        with self.condition:
            self.closed = True
            for job in self.jobs.values():
                if job.cancellable:
                    job.cancelled.set()
            self.condition.notify_all()
            drained = self.condition.wait_for(lambda: not self.jobs and not self.controls, timeout=10)
        if drained:
            self.reaper.join()
            for item in self.idle.values():
                item.actor.close()
            self.idle.clear()
            self.pool.close()
            self.output.close()
            atomic_json(self.root / 'stopped.json', {'schema_version': 1,
                **{key: self.config[key] for key in ('account_id', 'environment_id', 'environment_generation')}})


def main():
    """启动账号内公开接口适配的私有监督协议。@return 退出状态。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    owner = TuiSupervisor(read_private(args.config))
    owner.emit('supervisor_ready', tui_tool_handoff=True)
    try:
        while line := sys.stdin.buffer.readline(67108865):
            value = {}
            try:
                if len(line) > 67108864 or not line.endswith(b'\n'):
                    raise InputError('supervisor_input_limit')
                value = json.loads(line)
                if not isinstance(value, dict) or value.get('schema_version') != 1:
                    raise InputError('invalid_supervisor_input')
                kind, request_id = value.get('type'), value.get('request_id')
                if kind == 'submit':
                    owner.submit(value)
                elif kind == 'finish_tools':
                    Supervisor.finish_tools_command(owner, value)
                elif kind == 'cancel':
                    owner.emit('cancel_ack', request_id, accepted=owner.cancel(request_id, value['api_token_id']))
                elif kind == 'status':
                    owner.emit('status', request_id, status=owner.status())
                elif kind == 'shutdown':
                    break
                else:
                    raise InputError('agy_tui_operation_unsupported')
            except Exception as error:
                owner.emit('rejected', value.get('request_id') if isinstance(value, dict) else None,
                    code=str(error) if isinstance(error, InputError) else 'invalid_supervisor_input')
    finally:
        owner.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
