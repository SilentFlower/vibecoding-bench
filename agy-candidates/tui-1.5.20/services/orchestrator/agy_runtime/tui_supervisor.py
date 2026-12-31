"""账号发送器的 AGY 官方交互监督器。"""
import argparse
import base64
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from runtime_files import atomic_json, atomic_text, private_directory

from . import (auto_compact, interactive, pdf_render, token_relay, tui_caller_stdio, tui_caller_tools, tui_history,
               tui_messages_history, tui_native_history, tui_rejections)
from .adapter import INTERACTIVE, installed_revision
from .contract import InputError
from .credentials import TOKEN_PATH, read_private
from .gemini_contract import continuation_results, system_instruction, validate_safety_settings
from .headless_search import run_search
from .image_pool import ImagePool
from .process_memory import cgroup_memory, memory
from .storage import Output, digest, private_dir
from .subagent_prompt import SUBAGENT_PROMPT_PROTOCOL
from .supervisor import (EXTRA_WORKER_IDLE_SECONDS, GENERATION_SECONDS, SUPERVISOR_COMMAND_LIMIT, TOOL_WAIT_SECONDS, Supervisor,
                         deadline, validate_snapshot, validate_submission)
from .system_prompt import NATIVE_DEFAULT_SOURCE, prepare_system
from .tui_catalog import BUILTIN, Catalog
from .tui_stream import TUI_STREAM_SECONDS

sys.dont_write_bytecode = True

SESSION_KEY = re.compile('[0-9a-f]{64}')
# AstrBot 4.30.4 在 _append_pending_follow_ups 中将这段固定的追问引导标为临时。
ASTRBOT_STEER_SHA = '5a2e96069a7776ecb8a6a438082d04d7d661a5f94c0ff63742a9c904e8ff3caa'
TOOL_RECEIPT_LIMIT = 256
# 原厂单笔 MCP 调用存在 180 秒超时上限；热等满 150 秒预留 30 秒安全裕量主动停放或收口，防止静默丢工具结果。
MCP_HOT_WAIT_SECONDS = 150
# Claude Code 子代理常以 StructuredOutput 结束且不再续轮；可停放时缩短热等，提前落盘释放活进程与内存。
STRUCTURED_OUTPUT_HOT_WAIT_SECONDS = 30
TURN_HISTORY_BUFFER = 64 * 1024
# 搜索收到取消后约 0.2 秒内退出并强制结束进程组，原轮最多在自身截止后再等这段收尾时间。
SEARCH_STOP_SECONDS = 5
# 后台批量回收旧代或超时空闲进程时的最大并发关闭数，避免多个慢退出进程串行叠加耗时。
REAP_CLOSE_CONCURRENCY = 8
WORKSPACE_KEY = re.compile('[0-9a-f]{32}')
AWAY_SUMMARY_PROMPT = (
    'The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, no markdown. '
    'Lead with the overall goal and current task, then the one next action. '
    'Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents.'
)
AWAY_SUMMARY_PROMPT_2_1_354 = (
    'The user stepped away and is coming back. Recap in under 40 words and 400 characters, 1-2 plain sentences, no markdown. '
    'Lead with the overall goal and current task, then the one next action. '
    'If plans or questions wait for the user, spend most of the words on naming each one by subject, not number, '
    'and where to read it, as a path from the project root, after the next action. '
    'Give PRs and artifacts as URLs if you have seen the URL. '
    'Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents.'
)
AWAY_SUMMARY_PROMPTS = frozenset((AWAY_SUMMARY_PROMPT, AWAY_SUMMARY_PROMPT_2_1_354))
TITLE_SYSTEM_SHA = '765b5ba2fa0a315a3c749c7e54bf5cef450084a745eb01e66371b8b6359d4752'
TITLE_SYSTEM_SHA_2_1_354 = 'aabdbcecc30249c1fd8dc08f00322640cf1c1654b2ad003e266d5f3b74fc58e8'
TITLE_SYSTEM_SHAS = frozenset((TITLE_SYSTEM_SHA, TITLE_SYSTEM_SHA_2_1_354))
SUGGESTION_SHA = '848ab6d7d37cb9e01ff58d81467438a21ff26e5287bbf510e76d387df592fb0d'
SUGGESTION_SHA_2_1_354 = 'b89856a998f995b61d3202756caaf44414cf64b2ca6da19759f795c2684ca015'
SUGGESTION_PROBABILITY_SHA_2_1_354 = '9389d4a06fbe662f9fa1e07a4842e28245523e8f147f3a6b97296da8981ae116'
SUGGESTION_SHAS = frozenset((SUGGESTION_SHA, SUGGESTION_SHA_2_1_354, SUGGESTION_PROBABILITY_SHA_2_1_354))
LEGACY_SUGGESTION = '[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]'
CLAUDE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
LEGACY_TITLE_PREFIX = 'Please write a 5-10 word title for the following conversation:'
TOPIC_TITLE_INSTRUCTION = (
    'nalyze if this message indicates a new conversation topic. If it does, extract a 2-3 word title'
)
TITLE_PROMPT_SUFFIX = (
    '\n</session>\n\nWrite the title in the predominant language of the session — a stray word or code token '
    "in another language doesn't change it, and neither does the English of these instructions."
)
TITLE_TOOLS_USED_OPEN = '<tools-used-before-summary>'
TITLE_TOOLS_USED_CLOSE_LINE = '</tools-used-before-summary>\n'
COMPACTION_TEXT_ONLY_MARKER = 'CRITICAL: Respond with TEXT ONLY'
# 与网关 tui_tool_history::is_compaction 同口径：覆盖全量 `/compact` 与 2.1.354 `/rewind` 两类局部压缩。
COMPACTION_TASK_MARKERS = (
    'Your task is to create a detailed summary of the conversation so far',
    'Your task is to create a detailed summary of the RECENT portion of the conversation',
    'Your task is to create a detailed summary of this conversation. '
    'This summary will be placed at the start of a continuing session',
)


def _strip_title_tools_used_prefix(prompt: str) -> str:
    """剥离 2.1.354 标题正文开头可选的单行 `<tools-used-before-summary>...</tools-used-before-summary>\\n` 前缀。
    @param prompt 用户轮完整正文。
    @return 剥离合法单行前缀后的正文；前缀异常时保持原样。
    """
    if not prompt.startswith(TITLE_TOOLS_USED_OPEN):
        return prompt
    rest = prompt[len(TITLE_TOOLS_USED_OPEN):]
    close_index = rest.find(TITLE_TOOLS_USED_CLOSE_LINE)
    if close_index < 0:
        return prompt
    inner = rest[:close_index]
    if '\n' in inner or '\r' in inner or '<' in inner:
        return prompt
    return rest[close_index + len(TITLE_TOOLS_USED_CLOSE_LINE):]


def _is_title_prompt(prompt: str, *, verified_system: bool) -> bool:
    """核对结构化标题请求的正文包装（兼容 2.1.354 可选前置工具标签与自定义语言单行尾缀）。
    @param prompt 用户轮完整正文。
    @param verified_system 系统段是否已通过固定 SHA-256 核验。
    @return 命中结构化标题包装时返回 True。
    """
    body = _strip_title_tools_used_prefix(prompt)
    if not body.startswith('<session>\n') or '\n</session>\n\n' not in body:
        return False
    if verified_system:
        return True
    if body.endswith(TITLE_PROMPT_SUFFIX):
        return True
    tail = body.rsplit('\n</session>\n\n', 1)[1]
    return tail.startswith('Write the title in ') and tail.endswith('.') and '\n' not in tail and len(tail) <= 128


def _digest(value):
    return _encoded_digest(tui_history.json_parts(value, sort_keys=True))[0]


def _encoded_digest(parts):
    identity, size = hashlib.sha256(), 0
    for part in parts:
        raw = part.encode()
        identity.update(raw)
        size += len(raw)
    return identity.hexdigest(), size


def _messages_auxiliary(value, prompt, *, unbound=False):
    """识别 Claude Code 的辅助轮。@param value 已核验提交。@param prompt 当前独立问题。
    @param unbound 是否已经走无绑定入口。@return 需要临时档案的请求类型或空。
    """
    if prompt is None:
        return None
    body = value['body']
    contents = body['contents']
    if contents[-1] != {'role': 'user', 'parts': [{'text': prompt}]}:
        return None
    if len(contents) > 1:
        previous = contents[-2]
        if not value['messages_history'] or not isinstance(previous, dict) or previous.get('role') != 'model':
            return None
        if prompt in AWAY_SUMMARY_PROMPTS:
            return 'away_summary'
        if (prompt == LEGACY_SUGGESTION and not value['tool_definitions']
                or prompt.startswith('[SUGGESTION MODE:')
                and hashlib.sha256(prompt.encode()).hexdigest() in (*SUGGESTION_SHAS, SUGGESTION_SHA)):
            return 'suggestion'
        if (not value['tool_definitions']
                and COMPACTION_TEXT_ONLY_MARKER in prompt
                and any(marker in prompt for marker in COMPACTION_TASK_MARKERS)):
            return 'compaction'
        return None
    if value['tool_definitions']:
        return None
    # 旧标题模板只在已分流的 Messages 轮核对，避免同名普通请求脱离原会话。
    if unbound and value['messages_history']:
        if prompt == 'Warmup' or prompt.startswith(LEGACY_TITLE_PREFIX):
            return 'title'
        system = body.get('systemInstruction')
        if isinstance(system, dict) and isinstance(parts := system.get('parts'), list) and any(
                isinstance(part, dict) and isinstance(text := part.get('text'), str)
                and TOPIC_TITLE_INSTRUCTION in text for part in parts):
            return 'title'
    if 'systemInstruction' not in body:
        # 无工具的固定标题不依赖历史协议标志。账号移除客户端系统段后仍使用完整正文包装核对。
        return 'title' if _is_title_prompt(prompt, verified_system=False) else None
    parts = body['systemInstruction']['parts']
    if (len(parts) in (2, 3) and parts[-2]['text'] == CLAUDE_IDENTITY
            and (len(parts) == 2 or parts[0]['text'].startswith('x-anthropic-billing-header:'))
            and hashlib.sha256(parts[-1]['text'].encode()).hexdigest() in (*TITLE_SYSTEM_SHAS, TITLE_SYSTEM_SHA)
            and _is_title_prompt(prompt, verified_system=True)):
        return 'title'
    return None


def _history_key(contents, seed=''):
    for turn in contents:
        if not isinstance(turn, dict) or not isinstance(turn.get('parts'), list):
            raise InputError('agy_tui_history_mismatch')
        # 同一段正文的 SSE 分帧不改变内容身份。调用、结果和其它 Part 的顺序仍参与比较。
        parts, text = [], []
        for item in turn['parts']:
            if not isinstance(item, dict):
                raise InputError('agy_tui_history_mismatch')
            fragment = interactive.plain_text(item)
            if fragment is not None:
                text.append(fragment)
            else:
                if text:
                    parts.append({'text': interactive.combine_text(text)})
                    text.clear()
                if 'functionCall' in item:
                    item = tui_caller_tools._canonicalize_json(item)
                parts.append(item)
        if text:
            parts.append({'text': interactive.combine_text(text)})
        seed = _digest([seed, {'role': 'user', **turn, 'parts': parts}])
    return seed


def _astrbot_history_key(contents, last):
    """为实际送达的临时追问生成客户端保存形态的完整摘要。
    @param contents 本次最终送达的原始轮次。@param last 已结束的模型答复。@return 可选的第二个历史键。
    """
    current = contents[-1]
    parts = current['parts']
    if current.get('role') != 'user' or len(parts) < 2 or set(parts[-1]) != {'text'}:
        return None
    marker = parts[-1]['text']
    if not isinstance(marker, str) or hashlib.sha256(marker.encode()).hexdigest() != ASTRBOT_STEER_SHA:
        return None
    # 不改写真实送出或归档的内容。只匹配最后一个已知分片，图片和历史工具仍参与摘要。
    if any('functionResponse' in part or 'functionCall' in part for part in parts):
        return None
    return _history_key([*contents[:-1], {**current, 'parts': parts[:-1]}, last])


def _bare_model_call_indices(turns):
    """收集历史中仅含 functionCall 而无非空纯文本的模型轮下标，防止归一化核对后被追加伪造正文。
    @param turns 历史轮次列表。@return 裸工具调用模型轮的 0 基下标列表。
    """
    indices = []
    for index, turn in enumerate(turns):
        if not isinstance(turn, dict) or turn.get('role') != 'model':
            continue
        parts = turn.get('parts')
        if not isinstance(parts, list):
            continue
        if not any(isinstance(part, dict) and 'functionCall' in part for part in parts):
            continue
        if not any(
            (text := interactive.plain_text(part)) is not None and text.strip()
            for part in parts
        ):
            indices.append(index)
    return indices


def _bare_model_calls_untampered(turns, bare_indices):
    """核对入站历史中已登记的裸工具调用轮未被注入非空纯文本；缺少证据（None）时 fail-closed 拒绝。
    @param turns 入站历史轮次列表。@param bare_indices 检查点记录的裸工具轮下标列表（[] 表示已确认无裸调用，None 表示无证据）。
    @return 具备有效证据且全部裸工具轮均保持无非空文本时返回 True。
    """
    if not isinstance(bare_indices, list):
        return False
    if not bare_indices:
        return True
    if not all(type(i) is int and 0 <= i < len(turns) for i in bare_indices):
        return False
    for index in bare_indices:
        turn = turns[index]
        parts = turn.get('parts') if isinstance(turn, dict) else None
        if not isinstance(parts, list):
            return False
        if any(
            (text := interactive.plain_text(part)) is not None and text.strip()
            for part in parts
        ):
            return False
    return True


def _matches_history(previous, value, key, *, history=None):
    """核对完整历史；Gemini 就绪轮额外接受已确认的临时追问别名与无 ID/前导文本归一化前缀键。
    @param previous 已读检查点。@param value 当前提交。@param key 入站历史摘要。
    @param history 可选入站历史轮次，用于 Gemini 就绪轮计算归一化前缀摘要。@return 是否一致。
    """
    if key == (previous.get('history_key') or previous.get('stop_history_key')):
        return True
    if value.get('messages_history') is False and previous.get('phase') == 'ready':
        if key == previous.get('astrbot_history_key'):
            return True
        gemini_key = previous.get('gemini_history_key')
        if (isinstance(gemini_key, str) and gemini_key and history is not None
                and _parked_prefix_key(history, messages=False) == gemini_key
                and _bare_model_calls_untampered(history, previous.get('gemini_bare_call_turns'))):
            return True
    return False


BYPASS_SIGNATURES = frozenset({
    'context_engineering_is_the_way_to_go',
    'skip_thought_signature_validator',
})


def _parked_prefix_key(turns, *, messages, seed='', strip_model_call_text=True):
    """计算停放检查点、分叉工作区路由与 Gemini 就绪轮的等价前缀摘要。Messages 沿用严格原始摘要；
    Gemini 原生入口忽略历史轮中的缺省 role、已知绕过占位签名、中转剥离的历史函数 ID，以及（默认启用时）
    含 functionCall 的模型轮中的纯文本分片；旧版存量停放检查点可传 strip_model_call_text=False 只读兼容。
    @param turns 前缀轮次列表。@param messages 是否为 Messages 入口协议。
    @param seed 可选前序摘要种子。@param strip_model_call_text 是否忽略模型工具轮纯文本分片。@return 前缀摘要。
    """
    if messages:
        return _history_key(turns, seed)
    normalized = []
    for turn in turns:
        if not isinstance(turn, dict):
            normalized.append(turn)
            continue
        role = turn.get('role', 'user')
        parts = turn.get('parts')
        if not isinstance(parts, list):
            normalized.append({**turn, 'role': role})
            continue
        has_model_call = strip_model_call_text and role == 'model' and any(
            isinstance(part, dict) and 'functionCall' in part for part in parts
        )
        cleaned_parts = []
        for part in parts:
            if not isinstance(part, dict):
                cleaned_parts.append(part)
                continue
            if has_model_call and interactive.plain_text(part) is not None:
                # Responses→Gemini 等中转可能裁剪、剥离或重排工具调用轮的前导纯文本，统一按调用本体归一化。
                continue
            item = dict(part)
            if role == 'model' and item.get('thoughtSignature') in BYPASS_SIGNATURES:
                item.pop('thoughtSignature', None)
            for field in ('functionCall', 'functionResponse'):
                entry = item.get(field)
                if isinstance(entry, dict) and 'id' in entry:
                    item[field] = {k: v for k, v in entry.items() if k != 'id'}
            cleaned_parts.append(item)
        normalized.append({**turn, 'role': role, 'parts': cleaned_parts})
    return _history_key(normalized, seed)


def _parked_id_route_key(prefix_key, calls):
    """为携带完整调用 ID 的停放工具轮构造与实参解耦的隔离路由键，避免客户端剥离未声明参数后恢复丢失隔离工作区。
    @param prefix_key 停放轮之前的前缀摘要。@param calls 停放工具调用列表。@return 稳定路由摘要或空。
    """
    if not isinstance(prefix_key, str) or not prefix_key or not isinstance(calls, list) or not calls:
        return None
    identities = []
    for call in calls:
        if not isinstance(call, dict):
            return None
        ident, name = call.get('id'), call.get('name')
        if not isinstance(ident, str) or not ident or not isinstance(name, str) or not name:
            return None
        identities.append([ident, name])
    return _digest(['parked-id-v1', prefix_key, identities])


def _extract_call_arg_schemas(tool_definitions, calls):
    """基于原工具轮已归一化的工具定义提取本轮实调工具的精简参数白名单（仅含顶层 properties 与 required 键名）。
    @param tool_definitions 原工具轮冻结的工具声明列表。@param calls 本轮模型产出的工具调用列表。
    @return 工具名到 {'properties': list[str] | None, 'required': list[str]} 的映射。
    """
    called_names = {
        call['name']
        for call in (calls or ())
        if isinstance(call, dict) and isinstance(call.get('name'), str) and call['name']
    }
    if not called_names:
        return {}
    by_name = {
        item['name']: item.get('inputSchema')
        for item in (tool_definitions or ())
        if isinstance(item, dict) and item.get('name') in called_names
    }
    schemas = {}
    for name in sorted(called_names):
        raw = by_name.get(name)
        if not isinstance(raw, dict):
            continue
        # 沿本地 #/ JSON Pointer 同步解析根 $ref，确保目标对象的 additionalProperties 与组合子纳入裁决，
        # 避免 tool_schema.normalize 仅拷贝 properties/required 后误把指向开放对象的根 $ref 当作闭对象放宽。
        target, visited = raw, set()
        unresolved_ref = False
        while isinstance(target, dict) and isinstance(target.get('$ref'), str):
            ref = target['$ref']
            if not ref.startswith('#/') or ref in visited:
                unresolved_ref = True
                break
            visited.add(ref)
            resolved = raw
            for token in ref[2:].split('/'):
                resolved = resolved.get(token.replace('~1', '/').replace('~0', '~')) if isinstance(resolved, dict) else None
            if not isinstance(resolved, dict):
                unresolved_ref = True
                break
            target = resolved
        ref_nodes = (raw, target) if visited and isinstance(target, dict) and target is not raw else (raw,)
        has_combinator = unresolved_ref or any(
            key in node for node in ref_nodes for key in ('anyOf', 'oneOf', 'allOf')
        )
        raw_additional = raw.get('additionalProperties')
        if raw_additional is False:
            open_object = False
        else:
            open_object = any(
                node.get('additionalProperties') is True or isinstance(node.get('additionalProperties'), dict)
                for node in ref_nodes
            )
        raw_props = raw.get('properties')
        props = (
            sorted(key for key in raw_props if isinstance(key, str))
            if not has_combinator and not open_object and isinstance(raw_props, dict)
            else None
        )
        req = set()
        for node in ref_nodes:
            raw_req = node.get('required')
            if isinstance(raw_req, list):
                req.update(key for key in raw_req if isinstance(key, str))
        if has_combinator:
            for node in ref_nodes:
                for comb in ('allOf', 'anyOf', 'oneOf'):
                    branches = node.get(comb)
                    if isinstance(branches, list):
                        for branch in branches:
                            if isinstance(branch, dict) and isinstance(branch.get('required'), list):
                                req.update(key for key in branch['required'] if isinstance(key, str))
        schemas[name] = {'properties': props, 'required': sorted(req)}
    return schemas


_BASH_CD_FORBIDDEN_UNQUOTED = frozenset(';|&<>$`()\'\"\\*?[]{}\x00')


def _is_valid_bash_cd_dir(directory):
    """核对被剥离的 Bash `cd` 目标仅限当前目录标识（`.` / `./`）或不含 `..` 穿越段的规范绝对路径
    （POSIX `/...` 或 Windows 盘符 `X:/...` / `X:\\...`），严格拒绝相对子目录、父目录、`~` 展开与控制字符。
    @param directory 从 `cd <dir> && ` 提取出的目录字符串。@return 是否允许作为等价剥离目标。
    """
    if (not directory or directory.startswith('//')
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in directory)):
        return False
    if directory in ('.', './'):
        return True
    is_windows_drive = (
        len(directory) >= 3
        and (('A' <= directory[0] <= 'Z') or ('a' <= directory[0] <= 'z'))
        and directory[1] == ':'
        and directory[2] in ('/', '\\')
    )
    if not directory.startswith('/') and not is_windows_drive:
        return False
    return '..' not in directory.replace('\\', '/').split('/')


def _bash_cd_prefix_stripped(actual_cmd, expected_cmd):
    """核对客户端是否仅从 Bash 命令头部剥离了单段无注入风险的 `cd <dir> && ` 前缀。
    Claude Code 在当前工作目录执行 Bash 工具时会自动把前导 `cd <cwd> && ` 从落盘历史中剥除；
    此处要求 `<dir>` 仅为 `.` / `./` 或无 `..` 穿越段的规范绝对路径且不含 shell 元字符与控制字符，
    剩余命令逐字节完全一致。
    @param actual_cmd 客户端回传的 command 字符串。@param expected_cmd 原工具轮下发的 command 字符串。
    @return 仅剥离单段合法 `cd <dir> && ` 前缀时返回 True，否则 False。
    """
    if not isinstance(actual_cmd, str) or not isinstance(expected_cmd, str) or not actual_cmd:
        return False
    if not expected_cmd.startswith('cd'):
        return False
    idx = 2
    length = len(expected_cmd)
    # `cd` 后必须紧跟至少一个水平空白，禁止换行拆分命令。
    ws_start = idx
    while idx < length and expected_cmd[idx] in (' ', '\t'):
        idx += 1
    if idx == ws_start or idx >= length:
        return False
    quote = expected_cmd[idx]
    if quote == "'":
        end_quote = expected_cmd.find("'", idx + 1)
        if end_quote < 0:
            return False
        directory = expected_cmd[idx + 1:end_quote]
        if not _is_valid_bash_cd_dir(directory):
            return False
        idx = end_quote + 1
    elif quote == '"':
        end_quote = expected_cmd.find('"', idx + 1)
        if end_quote < 0:
            return False
        directory = expected_cmd[idx + 1:end_quote]
        if (any(ch in directory for ch in ('$', '`', '\\'))
                or not _is_valid_bash_cd_dir(directory)):
            return False
        idx = end_quote + 1
    else:
        dir_start = idx
        while idx < length and expected_cmd[idx] not in (' ', '\t', '\n', '\r'):
            idx += 1
        directory = expected_cmd[dir_start:idx]
        if (any(ch in _BASH_CD_FORBIDDEN_UNQUOTED for ch in directory)
                or not _is_valid_bash_cd_dir(directory)):
            return False
    # 目录与 `&&` 之间及 `&&` 之后必须有水平空白，且剩余子串与客户端回传逐字节相等。
    sep_start = idx
    while idx < length and expected_cmd[idx] in (' ', '\t'):
        idx += 1
    if idx == sep_start or not expected_cmd.startswith('&&', idx):
        return False
    idx += 2
    after_start = idx
    while idx < length and expected_cmd[idx] in (' ', '\t'):
        idx += 1
    if idx == after_start or idx >= length:
        return False
    return expected_cmd[idx:] == actual_cmd


def _client_args_match(actual, expected, schema, *, tool_name=None):
    """按原工具轮冻结的参数白名单核对精确 ID 回填参数：允许补齐默认键、剥离非必填的 null 键、
    未在 properties 中声明的额外键，以及 Bash 工具仅剥离单段合法 `cd <dir> && ` 前缀，
    但严格拒绝共有键值改写、必填键删除（含可空必填键）与已声明非空键删除。
    @param actual 客户端回填参数。@param expected 原工具轮参数。@param schema 该工具的参数白名单或空。
    @param tool_name 原工具轮调用的工具名（仅精确匹配原始 ID 时传入）。
    @return 核对是否通过。
    """
    if not isinstance(schema, dict):
        return tui_caller_tools._match_arguments(actual, expected)
    left = tui_caller_tools._canonicalize_json(actual)
    right = tui_caller_tools._canonicalize_json(expected)
    if not isinstance(left, dict) or not isinstance(right, dict):
        return tui_caller_tools._match_arguments(left, right)
    raw_required = schema.get('required')
    if not isinstance(raw_required, list) or not all(isinstance(item, str) for item in raw_required):
        return tui_caller_tools._match_arguments(left, right)
    required = set(raw_required)
    raw_properties = schema.get('properties')
    if raw_properties is None:
        properties = None
    elif isinstance(raw_properties, list) and all(isinstance(item, str) for item in raw_properties):
        properties = set(raw_properties)
    else:
        return tui_caller_tools._match_arguments(left, right)
    for key, orig_val in right.items():
        if key in left:
            if not tui_caller_tools._match_arguments(left[key], orig_val):
                if (tool_name == 'Bash' and key == 'command'
                        and _bash_cd_prefix_stripped(left[key], orig_val)):
                    continue
                return False
            continue
        # 必填键优先拒绝：即使原值为 None，删除必填键也属于参数篡改。
        if key in required:
            return False
        if orig_val is None:
            continue
        if properties is not None and key not in properties:
            continue
        return False
    return True


def _native_model_turn(model, calls, *, call_arg_schemas=None):
    """把客户端补全或按白名单裁剪的工具参数还原为原生参数，并补齐无 ID 中转剥离的调用 ID 及剥离占位签名，仅用于核对。
    @param model 客户端模型消息。@param calls 原调用。@param call_arg_schemas 可选原工具轮冻结参数白名单。
    @return 参数与身份按原调用还原后的模型消息。
    """
    if not isinstance(model, dict) or not isinstance(model.get('parts'), list):
        return model
    native = {call['id']: call for call in calls if call.get('id')}
    parts = []
    call_index = 0
    for part in model['parts']:
        call = part.get('functionCall') if isinstance(part, dict) else None
        if isinstance(call, dict):
            updated_part = part
            if updated_part.get('thoughtSignature') in BYPASS_SIGNATURES:
                # V2 原生工具调用不携带绕过占位签名，核对 model_key 前先剥离中转注入的占位值。
                updated_part = {k: v for k, v in updated_part.items() if k != 'thoughtSignature'}
            # 必须在无 ID 补齐逻辑之前记录客户端是否真实携带原始调用 ID，避免无 ID 中转回填误入白名单放宽分支。
            inbound_id = call.get('id')
            has_inbound_id = isinstance(inbound_id, str) and bool(inbound_id)
            original = native.get(inbound_id) if 'id' in call else (
                calls[call_index] if call_index < len(calls) else None
            )
            call_index += 1
            updated_call = call
            if ('id' not in updated_call and original is not None and original.get('id')
                    and original.get('name') == updated_call.get('name')):
                # new-api 等中转会剥离 functionCall.id；按顺序且同名核验后还原原生 ID 供 model_key 精确校验。
                updated_call = {**updated_call, 'id': original['id']}
            if original is not None and original.get('name') == updated_call.get('name') and 'args' in original:
                has_args = 'args' in updated_call
                args = updated_call['args'] if has_args else {}
                # 精确匹配原始 ID 且具备原轮白名单时，按网关口径将客户端裁剪后省略的 args 视为 {} 并在核对副本中还原；
                # 无 ID 中转维持严格补齐核对。
                if (has_inbound_id and original.get('id') == inbound_id
                        and isinstance(call_arg_schemas, dict)):
                    matched = _client_args_match(
                        args, original['args'], call_arg_schemas.get(original['name']),
                        tool_name=original['name'],
                    )
                elif has_args:
                    matched = tui_caller_tools._match_arguments(args, original['args'])
                else:
                    matched = False
                if matched and (not has_args or args is not original['args']):
                    updated_call = {**updated_call, 'args': original['args']}
            if updated_call is not call:
                updated_part = {**updated_part, 'functionCall': updated_call}
            parts.append(updated_part)
        else:
            parts.append(part)
    return {**model, 'parts': parts}


def _gemini_model_turn_matches_calls(model, calls, model_key):
    """Gemini 入口下核对中转剥离/裁剪/重排前导纯文本后的模型工具轮：要求全部 functionCall 及附加字段
    与原调用逐字等价，拒绝非纯文本脏分片，且原轮原本无正文时禁止客户端注入非空文本。
    @param model 经 _native_model_turn 还原后的模型消息。
    @param calls 原模型工具调用列表。
    @param model_key 原轮完整模型消息摘要。
    @return 仅在前导纯文本存在中转差异且调用集合严格一致时返回 True。
    """
    if (not isinstance(model, dict) or set(model) > {'role', 'parts'}
            or model.get('role') != 'model' or not isinstance(model.get('parts'), list)):
        return False
    call_parts = []
    non_call_parts = []
    for part in model['parts']:
        if isinstance(part, dict) and 'functionCall' in part:
            call_parts.append(part)
        else:
            non_call_parts.append(part)
    # 严格拒绝 thought=True、inlineData 或未知字段，仅放行中转对可见纯文本分片的剥离/裁剪/重排。
    if any(interactive.plain_text(part) is None for part in non_call_parts):
        return False
    calls_only_key = _history_key([{'role': 'model', 'parts': [{'functionCall': call} for call in calls]}])
    # 原轮没有输出任何可见文本时，禁止客户端凭空注入非空伪文本（仅允许空串/空白占位）。
    if model_key == calls_only_key and any(part['text'].strip() for part in non_call_parts):
        return False
    return _history_key([{'role': 'model', 'parts': call_parts}]) == calls_only_key


def _tool_results(body, prefix, calls, model_key, *, text_followup=False, call_arg_schemas=None,
                  messages_history=True):
    """按原生批次校验回填。@param body 入站正文。@param prefix 原提交历史。@param calls 原调用。
    @param model_key 已交付模型消息的摘要。@param text_followup 原终端是否支持追加文本。
    @param call_arg_schemas 可选原工具轮冻结参数白名单。
    @param messages_history 是否为 Messages 入口协议（仅 Gemini 入口兼容中转裁剪工具轮前导纯文本）。
    @return 按调用顺序排列的结果及末尾用户文字。
    """
    count = len(prefix)
    tail = body['contents'][count:]
    if tail:
        tail = [_native_model_turn(tail[0], calls, call_arg_schemas=call_arg_schemas), *tail[1:]]
    results = continuation_results({'contents': prefix}, calls, {**body, 'contents': [*prefix, *tail]},
                                   same_calls=tui_caller_tools._same_json)
    model, *users = tail
    if _history_key([model]) != model_key and (
            messages_history or not _gemini_model_turn_matches_calls(model, calls, model_key)):
        raise InputError('gemini_pending_call_mismatch')
    identities = {call['id']: call['name'] for call in calls}
    ordered_ids = [(call['id'], call['name']) for call in calls]
    unnamed_names = []
    remaining = len(calls)
    notes = []
    for user in users:
        fragments = []
        for part in user['parts']:
            text = interactive.plain_text(part) if text_followup else None
            if text is not None and remaining == 0:
                fragments.append(text)
                continue
            result = part.get('functionResponse', {})
            # 待回填批次只接受原批次的单次终结结果。追加文字须位于完整批次之后。
            if (set(part) != {'functionResponse'}
                    or set(result) - {'id', 'name', 'response', 'willContinue', 'scheduling', 'parts'}
                    or result.get('willContinue', False) is not False
                    or result.get('scheduling', 'WHEN_IDLE') != 'WHEN_IDLE'
                    or result.get('parts', []) != []
                    or remaining <= 0):
                raise InputError('gemini_pending_results_mismatch')
            if 'id' in result:
                if not result.get('id') or identities.pop(result['id'], None) != result.get('name'):
                    raise InputError('gemini_pending_results_mismatch')
            else:
                # 停放检查点恢复时（网关可能已无内存热轮），中转可能剥离 functionResponse.id；
                # continuation_results 已按 _ordered_tool_results 核对全部名称与数量，此处延后按序配对剩余槽位。
                unnamed_names.append(result.get('name'))
            remaining -= 1
        if fragments:
            notes.append(interactive.combine_text(fragments))
    for name in unnamed_names:
        matched_id = next((ident for ident, call_name in ordered_ids
                           if ident in identities and call_name == name), None)
        if matched_id is None:
            raise InputError('gemini_pending_results_mismatch')
        identities.pop(matched_id)
    if identities:
        raise InputError('gemini_pending_results_mismatch')
    return results, '\n\n'.join(notes)


class ParkToolTurn(Exception):
    """原工具批次已经交付，关闭原进程后保存可恢复的检查点。"""


class BeforeSendRejected(InputError):
    """当前作业在写入模型输入前结束，可归还网关预留。"""

    def __init__(self, error):
        """保留可公开的准备失败分类。@param error 本次准备异常。@return 无。"""
        if isinstance(error, InputError):
            super().__init__(str(error), field=error.field, diagnostic_code=error.diagnostic_code)
        else:
            super().__init__('agy_tui_execution_failed')


def _save_visible_history(folder, previous, submitted, current, last):
    """保存本轮新增的公开历史。@param folder 会话位置。@param previous 最近确认点。@param submitted 首次入站轮次。
    @param current 最终回填后的轮次。@param last 已交付的最后一轮，回填后失败时为空。
    @return 含累计身份、文件摘要及长度的引用。"""
    prior = previous or {}
    parent = prior.get('visible_history')
    seed = prior.get('history_key') or prior.get('stop_history_key') or ''
    tail = [last] if last is not None else []
    # 完整重发的前缀已经过原身份核对。旧版会话第一次收到完整历史时可在此建立可恢复的根。
    if len(submitted) == 1:
        delta = [*current, *tail]
    elif parent and parent.get('complete') and seed and _history_key(submitted[:-1]) == seed:
        delta = [*current[len(submitted) - 1:], *tail]
    else:
        seed, parent, delta = '', None, [*current, *tail]
    end = _history_key(delta, seed)
    entry = {'parent':parent, 'seed':seed, 'rows':delta}
    digest, size = _encoded_digest(tui_history.json_parts(entry))
    directory = folder / 'visible-history'
    private_directory(directory)
    tui_history.write_history_parts(directory / digest, tui_history.json_parts(entry))
    return {'key':end, 'digest':digest, 'bytes':size, 'complete':not seed or bool(parent and parent.get('complete'))}


def _restore_visible_history(folder, head, expected):
    """在同一账号会话目录逐段恢复。@param folder 会话根。@param head 冻结引用。@param expected 客户端前缀身份。@return 原序历史。"""
    segments, seen = [], set()
    try:
        while head:
            digest = head['digest']
            if (not isinstance(digest, str) or not SESSION_KEY.fullmatch(digest) or digest in seen or head['key'] != expected):
                raise ValueError
            seen.add(digest)
            entry = read_private(folder / 'visible-history' / digest, expected_bytes=head['bytes'])
            if (_encoded_digest(tui_history.json_parts(entry))[0] != digest
                    or _history_key(entry['rows'], entry['seed']) != expected):
                raise ValueError
            segments.append(entry['rows'])
            expected, head = entry['seed'], entry['parent']
        if expected:
            # 旧版只保存了摘要，调用方完整前缀能补齐该段。保留原身份，避免静默舍弃旧消息。
            raise InputError('agy_tui_visible_history_required', field='/body/contents')
    except (OSError, TypeError, KeyError, ValueError) as error:
        if isinstance(error, InputError):
            raise
        raise InputError('agy_tui_history_unverified', field='/body/contents') from None
    return [row for segment in reversed(segments) for row in segment]


def _visible_model_turn(turn):
    """剥离模型消息中的思考片段，仅保留与公开检查点可比的可见内容。@param turn 单条模型历史。@return 可见副本。"""
    if not isinstance(turn, dict) or not isinstance(turn.get('parts'), list):
        return turn
    parts = [part for part in turn['parts']
             if not (isinstance(part, dict) and part.get('thought') is True and set(part) <= {'text', 'thought', 'thoughtSignature'})]
    return {**turn, 'parts': parts}


def _plain_turn_text(turn):
    """拼合单条历史中的纯文本片段。@param turn 单条历史。@return 纯文本串。"""
    if not isinstance(turn, dict) or not isinstance(turn.get('parts'), list):
        return ''
    texts = [fragment for part in turn['parts'] if isinstance(part, dict)
             and (fragment := interactive.plain_text(part)) is not None]
    return interactive.combine_text(texts) if texts else ''


def _shadow_history_match(folder, candidate, history, full_key, *, allow_tail):
    """核对辅助请求历史是否与主会话就绪检查点一致。@param folder 主会话目录。@param candidate 主检查点。
    @param history 辅助请求前文。@param full_key 前文摘要。@param allow_tail 是否允许尾轮匹配。@return 匹配方式或空。
    """
    recorded_key = candidate.get('history_key')
    if not isinstance(recorded_key, str) or not SESSION_KEY.fullmatch(recorded_key):
        return None
    if recorded_key == full_key:
        return 'exact'
    if not allow_tail or not history:
        return None
    head = candidate.get('visible_history')
    if (not isinstance(head, dict) or head.get('key') != recorded_key
            or not isinstance(head.get('digest'), str) or not SESSION_KEY.fullmatch(head['digest'])
            or type(head.get('bytes')) is not int or head['bytes'] <= 0):
        return None
    try:
        entry = read_private(folder / 'visible-history' / head['digest'], expected_bytes=head['bytes'])
        if _encoded_digest(tui_history.json_parts(entry))[0] != head['digest']:
            return None
        rows = entry.get('rows')
        if not isinstance(rows, list) or not rows:
            return None
        if len(history) >= len(rows) and _history_key(history[-len(rows):]) == _history_key(rows):
            return 'tail'
        last_model = rows[-1]
        if not isinstance(last_model, dict) or last_model.get('role') != 'model':
            return None
        visible_last = _visible_model_turn(history[-1])
        if _history_key([visible_last]) != _history_key([last_model]):
            return None
        if len(_plain_turn_text(last_model).strip()) >= 16:
            return 'tail'
        if len(rows) >= 2 and len(history) >= 2 and _history_key([history[-2]]) == _history_key([rows[-2]]):
            return 'tail'
    except (OSError, TypeError, KeyError, ValueError, InputError):
        return None
    return None


def _clear_directory(folder):
    """清空影子工作区内的临时文件，保留固定外层目录。@param folder 影子目录。@return 无。"""
    try:
        if folder.is_symlink() or not folder.is_dir() or folder.resolve() != folder:
            return
        for entry in folder.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    except OSError:
        pass


def _replace_database(staged, database):
    """将已关闭的副本原子发布到原路径。@param staged 完整副本。@param database 目标库。@return 无。"""
    # 旧 WAL 不能挂到新库上。先移开附属文件，发布失败时原库仍可带原 WAL 继续。
    moved = []
    try:
        for suffix in ('-wal', '-shm', '-journal'):
            side = database.with_name(database.name + suffix)
            if side.exists():
                old = staged.with_name(staged.name + '.old' + suffix)
                os.replace(side, old)
                moved.append((old, side))
        os.replace(staged, database)
    except OSError:
        for old, side in moved:
            os.replace(old, side)
        raise
    for old, _ in moved:
        with suppress(OSError):
            old.unlink()


def _clone_shadow_checkpoint(shadow):
    """备份原生库和两份转录的追加位置。@param shadow 已独占的主会话。@return (作用域目录, 失败原因)。"""
    shadow_dir = None
    try:
        shadow_dir = private_dir(shadow['folder'] / 'shadow')
        if shadow_dir.is_symlink() or shadow_dir.resolve() != shadow_dir:
            return None, 'clone_error'
        _clear_directory(shadow_dir)
        source_db = shadow['source_db']
        if source_db.is_symlink() or not source_db.is_file() or source_db.resolve() != source_db:
            return None, 'clone_error'
        backup = shadow_dir / 'backup.db'
        session_id = shadow['session']
        brain = shadow['source_root'] / 'home' / interactive.TRANSCRIPT / session_id
        transcript = brain / 'transcript.jsonl'
        logs = brain / '.system_generated/logs'
        compact = logs / 'transcript.jsonl'
        full = logs / 'transcript_full.jsonl'
        chunks = logs / 'chunks'
        if any(path.is_symlink() or path.resolve() != path for path in (transcript, logs, compact, full, chunks)):
            return None, 'clone_error'
        with closing(sqlite3.connect(source_db.as_uri() + '?mode=ro', uri=True, timeout=0)) as src:
            src.execute('BEGIN')
            latest = src.execute(
                'SELECT idx, step_type, status FROM steps '
                'WHERE EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?) '
                'ORDER BY idx DESC LIMIT 1', (session_id,)).fetchone()
            if latest != (shadow['step'], 15, 3):
                _clear_directory(shadow_dir)
                return None, 'db_changed'
            # 已退出的进程通常已合并 WAL。此时逐字节保留文件头，仍有 WAL 时按同一读事务备份。
            wal = source_db.with_name(source_db.name + '-wal')
            if wal.exists() and wal.stat().st_size:
                with closing(sqlite3.connect(backup)) as dst:
                    src.backup(dst)
            else:
                with source_db.open('rb') as original, backup.open('xb') as copy:
                    shutil.copyfileobj(original, copy)
                    copy.flush()
                    os.fsync(copy.fileno())
        backup.chmod(0o600)
        # 先发布恢复依据再借用原路径。原厂完整转录与紧凑转录均参与后续回滚核对。
        atomic_json(shadow_dir / 'restore.json', {
            'source_db': str(source_db), 'backup_db': str(backup), 'transcript': str(transcript),
            'transcript_size': transcript.stat().st_size if transcript.exists() else None,
            'compact_size': compact.stat().st_size if compact.exists() else None,
            'full_size': full.stat().st_size if full.exists() else None})
        return shadow['folder'], None
    except (OSError, ValueError, sqlite3.Error):
        if shadow_dir is not None:
            _clear_directory(shadow_dir)
        return None, 'clone_error'


def _recover_shadow_backup(folder):
    """原进程退出后归还主库，兼容恢复中途重启。@param folder 主会话作用域目录。@return 无。"""
    directory = folder / 'shadow'
    marker = directory / 'restore.json'
    if not marker.exists():
        return
    saved = read_private(marker)
    database = Path(saved['source_db'])
    backup = directory / 'backup.db'
    transcript = Path(saved['transcript'])
    logs = transcript.parent / '.system_generated/logs'
    compact = logs / 'transcript.jsonl'
    full = logs / 'transcript_full.jsonl'
    chunks = logs / 'chunks'
    # 恢复记录只授权本会话内的文件，不能沿原厂目录里的链接截断外部转录或删除外部目录。
    if any(not path.is_relative_to(folder) or path.is_symlink() or path.resolve() != path
           for path in (database, backup, transcript, logs, compact, full, chunks)):
        raise ValueError('影子恢复目录越界')
    if backup.exists():
        _replace_database(backup, database)
    for path, key in ((transcript, 'transcript_size'), (compact, 'compact_size'), (full, 'full_size')):
        if key in saved and path.exists():
            if saved[key] is None:
                path.unlink()
            elif path.stat().st_size > saved[key]:
                # 只截断影子追加的字节，避免原文件已变短时被 os.truncate 补零破坏 JSONL。
                os.truncate(path, saved[key])
    # AGY 1.6.1 TranscriptAppender 在 logs/chunks/ 下维护分片镜像；若仅截断主转录而不清理分片，
    # 下次追加会触发 appendMissingFromChunks 把旧影子步骤复活回主文件，导致后续同文重试连环 502。
    # 删除分片目录后，1.6.1 下次写入会经 backfillChunksFromOSFile 按已还原的主转录无损重建。
    if chunks.is_dir():
        shutil.rmtree(chunks)
    # _paths 每次启动都重写 Agent、权限和 MCP 配置。崩溃遗留的 AT 会阻止下一次发布，须一起收口。
    (database.parent.parent / TOKEN_PATH.name).unlink(missing_ok=True)
    marker.unlink()
    _clear_directory(directory)


def _rollback_paths_valid(folder, saved, *, require_backup=True):
    """校验单槽主会话回滚清单的路径边界、符号链接、检查点坐标与转录长度字段。
    @param folder 主会话作用域目录。@param saved 回滚清单字典。
    @param require_backup 尚未换库时要求 backup.db 必须存在。
    @return (source_db, backup, transcript, compact, full, chunks)。
    """
    if (not isinstance(saved, dict) or saved.get('schema_version') != 1
            or saved.get('scope') != folder.name):
        raise ValueError('回滚清单格式或作用域不符')
    checkpoint = saved.get('checkpoint')
    if not isinstance(checkpoint, dict) or checkpoint.get('phase') != 'ready':
        raise ValueError('回滚检查点未就绪')
    session_id = checkpoint.get('session')
    step = checkpoint.get('step')
    workspace = checkpoint.get('workspace')
    if (not isinstance(session_id, str) or str(UUID(session_id)) != session_id
            or type(step) is not int or step < 0):
        raise ValueError('回滚检查点会话或步数无效')
    if workspace is not None and (not isinstance(workspace, str) or not WORKSPACE_KEY.fullmatch(workspace)):
        raise ValueError('回滚检查点工作区无效')
    if saved.get('workspace') != workspace:
        raise ValueError('回滚清单工作区不一致')
    for key in ('transcript_size', 'compact_size', 'full_size'):
        size = saved.get(key)
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError('回滚转录长度无效')
    folder_resolved = folder.resolve()
    if folder.is_symlink() or folder_resolved != folder:
        raise ValueError('回滚作用域目录异常')
    rollback_dir = folder / 'rollback'
    backup = rollback_dir / 'backup.db'
    source_root = (folder / 'workspaces' / workspace) if workspace else folder
    source_db = source_root / 'home/.gemini/antigravity-cli/conversations' / (session_id + '.db')
    brain = source_root / 'home' / interactive.TRANSCRIPT / session_id
    transcript = brain / 'transcript.jsonl'
    logs = brain / '.system_generated/logs'
    compact = logs / 'transcript.jsonl'
    full = logs / 'transcript_full.jsonl'
    chunks = logs / 'chunks'
    if (saved.get('source_db') != str(source_db)
            or saved.get('backup_db') != str(backup)
            or saved.get('transcript') != str(transcript)):
        raise ValueError('回滚路径清单不匹配')
    checked_paths = (
        rollback_dir, backup, source_root, source_db.parent, source_db,
        brain, transcript, logs, compact, full, chunks,
    )
    for path in checked_paths:
        if path.is_symlink() or not path.is_relative_to(folder):
            raise ValueError('回滚路径存在符号链接或越界')
        # 逐级校验现有路径不经由软链逃逸，尚未创建的文件至少校验其实际解析位置仍严格对齐自身。
        if path.resolve() != path:
            raise ValueError('回滚路径解析越界')
    if require_backup and not backup.is_file():
        raise ValueError('回滚备份库缺失')
    return source_db, backup, transcript, compact, full, chunks


def _save_rollback_checkpoint(folder, ready):
    """在主轮写入前用 SQLite 在线备份拍摄单槽滚动回滚快照；发布前先失效旧清单，失败则 fail-open 降级。
    @param folder 主会话作用域目录。@param ready 当前已确认 ready 检查点。
    @return 成功落盘快照时返回 True，否则清理残余并返回 False。
    """
    rollback_dir = None
    try:
        if not isinstance(ready, dict) or ready.get('phase') != 'ready':
            return False
        session_id = ready.get('session')
        step = ready.get('step')
        workspace = ready.get('workspace')
        if (not isinstance(session_id, str) or str(UUID(session_id)) != session_id
                or type(step) is not int or step < 0):
            return False
        if workspace is not None and (not isinstance(workspace, str) or not WORKSPACE_KEY.fullmatch(workspace)):
            return False
        if folder.is_symlink() or folder.resolve() != folder:
            return False
        rollback_dir = private_dir(folder / 'rollback')
        if rollback_dir.is_symlink() or rollback_dir.resolve() != rollback_dir:
            return False
        source_root = (folder / 'workspaces' / workspace) if workspace else folder
        source_db = source_root / 'home/.gemini/antigravity-cli/conversations' / (session_id + '.db')
        brain = source_root / 'home' / interactive.TRANSCRIPT / session_id
        transcript = brain / 'transcript.jsonl'
        logs = brain / '.system_generated/logs'
        compact = logs / 'transcript.jsonl'
        full = logs / 'transcript_full.jsonl'
        chunks = logs / 'chunks'
        if any(path.is_symlink() or not path.is_relative_to(folder) or path.resolve() != path
               for path in (source_root, source_db.parent, source_db, brain, transcript, logs, compact, full, chunks)):
            return False
        if not source_db.is_file():
            return False
        # 先失效旧恢复清单再写入新备份库，杜绝滚动中途崩溃留下“新数据库配旧清单”错配。
        (rollback_dir / 'restore.json').unlink(missing_ok=True)
        (rollback_dir / 'applying.json').unlink(missing_ok=True)
        tmp_backup = rollback_dir / 'backup.db.tmp'
        tmp_backup.unlink(missing_ok=True)
        with closing(sqlite3.connect(source_db.as_uri() + '?mode=ro', uri=True, timeout=0)) as src:
            src.execute('BEGIN')
            latest = src.execute(
                'SELECT idx, step_type, status FROM steps '
                'WHERE EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?) '
                'ORDER BY idx DESC LIMIT 1', (session_id,)).fetchone()
            if latest != (step, 15, 3):
                _clear_directory(rollback_dir)
                return False
            with closing(sqlite3.connect(tmp_backup)) as dst:
                src.backup(dst)
        tmp_backup.chmod(0o600)
        backup = rollback_dir / 'backup.db'
        os.replace(tmp_backup, backup)
        manifest = {
            'schema_version': 1,
            'scope': folder.name,
            'workspace': workspace,
            'source_db': str(source_db),
            'backup_db': str(backup),
            'transcript': str(transcript),
            'transcript_size': transcript.stat().st_size if transcript.exists() else None,
            'compact_size': compact.stat().st_size if compact.exists() else None,
            'full_size': full.stat().st_size if full.exists() else None,
            'checkpoint': copy.deepcopy(ready),
        }
        atomic_json(rollback_dir / 'restore.json', manifest)
        return True
    except (OSError, ValueError, sqlite3.Error) as error:
        if rollback_dir is not None:
            _clear_directory(rollback_dir)
        logging.getLogger(__name__).warning('AGY 主会话回滚快照拍摄跳过：%s', type(error).__name__)
        return False


def _apply_rollback_backup(folder, saved, *, resuming=False):
    """在确认热进程与影子均已退出后原子应用回滚快照；换库后遇故障保留 applying.json 供补偿恢复。
    @param folder 主会话作用域目录。@param saved 已校验的回滚清单。
    @param resuming 是否为崩溃后由 applying.json 触发的幂等补偿。@return 无。
    """
    source_db, backup, transcript, compact, full, chunks = _rollback_paths_valid(
        folder, saved, require_backup=not resuming,
    )
    if backup.exists():
        # 写哨兵和换库前先只读校验普通备份文件的 SQLite 完整性与末步坐标，防止损坏备份覆写可用主库。
        checkpoint = saved['checkpoint']
        with closing(sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True, timeout=0)) as check:
            latest = check.execute(
                'SELECT idx, step_type, status FROM steps '
                'WHERE EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?) '
                'ORDER BY idx DESC LIMIT 1', (checkpoint['session'],)).fetchone()
        if latest != (checkpoint['step'], 15, 3):
            raise ValueError('回滚备份库校验失败')
    rollback_dir = folder / 'rollback'
    applying = rollback_dir / 'applying.json'
    if not resuming:
        atomic_json(applying, saved)
    db_replaced = resuming and not backup.exists()
    try:
        if backup.exists():
            _replace_database(backup, source_db)
            db_replaced = True
        for path, key in ((transcript, 'transcript_size'), (compact, 'compact_size'), (full, 'full_size')):
            if key in saved and path.exists():
                if saved[key] is None:
                    path.unlink()
                elif path.stat().st_size > saved[key]:
                    # 仅截断回滚点之后追加的字节，防止原文件较短时 os.truncate 补零破坏 JSONL。
                    os.truncate(path, saved[key])
        # AGY 1.6.1 维护 logs/chunks/ 分片镜像，必须同步清除防 appendMissingFromChunks 复活被回滚步骤。
        if chunks.is_dir():
            shutil.rmtree(chunks)
        (source_db.parent.parent / TOKEN_PATH.name).unlink(missing_ok=True)
        atomic_json(folder / 'session.json', saved['checkpoint'])
    except (OSError, ValueError):
        # 换库前失败可直接撤回哨兵保持原会话不动；换库后失败必须保留 applying.json 以便下次幂等补完。
        if not db_replaced:
            with suppress(OSError):
                applying.unlink(missing_ok=True)
        raise
    applying.unlink(missing_ok=True)
    _clear_directory(rollback_dir)


def _clear_rollback_backup(folder):
    """在安全切往新工作区后清理指向旧工作区的过期回滚快照（若正在补偿应用则不触碰）。
    @param folder 主会话作用域目录。@return 无。
    """
    rollback_dir = folder / 'rollback'
    applying = rollback_dir / 'applying.json'
    try:
        if applying.exists() or applying.is_symlink():
            return
        _clear_directory(rollback_dir)
    except OSError:
        pass


def _canonical_history_guard_keys(previous, value, history, full_key):
    """按已启用 history_prompt_key 的检查点推导规范化防重键列表与 prompt_sha256。
    @param previous 已匹配检查点。@param value 当前提交参数。
    @param history 入站前文历史。@param full_key 本轮完整内容摘要。
    @return (canonical_key, keys)。
    """
    known_history = previous.get('history_key') or previous.get('stop_history_key')
    if not value.get('cold_tool_receipt') and len(history) < len(value['body']['contents']):
        canonical_key = _history_key(value['body']['contents'][len(history):], known_history)
    else:
        canonical_key = full_key
    keys = [canonical_key] if canonical_key == full_key else [canonical_key, full_key]
    return canonical_key, keys


def _guard_prompt_receipts(folder, keys):
    for name, code in (('cancelled', 'agy_tui_turn_cancelled'), ('unresolved', 'agy_tui_session_uncertain')):
        for key in keys:
            receipt = folder / name / (key + '.json')
            if receipt.exists() or receipt.is_symlink():
                raise InputError(code)


def _valid_restart(point, origin, revision, generation):
    """验证私有恢复坐标再拼接路径。@param point 保存的坐标。@param origin 公开会话范围。
    @param revision 受信内核摘要。@param generation 来源代次。@return 坐标是否完整且属于该请求。"""
    if not isinstance(point, dict):
        return False
    workspace = point.get('workspace')
    try:
        return (point.get('origin') == origin and point.get('revision') == revision
                and type(point.get('generation')) is int and point['generation'] == generation
                and type(point.get('step')) is int and point['step'] >= 0
                and isinstance(point.get('session'), str) and str(UUID(point['session'])) == point['session']
                and 'workspace' in point and (workspace is None or isinstance(workspace, str)
                                              and WORKSPACE_KEY.fullmatch(workspace) is not None)
                and isinstance(point.get('tools'), str) and SESSION_KEY.fullmatch(point['tools']) is not None)
    except ValueError:
        return False


def _split_frozen_tools(saved, incoming_tools, *, allowed_new_names=()):
    """依据既有检查点的 restart 工具摘要校验工具集合一致性，并拆分出首轮冻结表与已解锁热增表。
    除 allowed_new_names（如停放 ToolSearch 回包中带 tool_reference 发现的新工具）外，
    入站集合必须精确匹配检查点已活跃的工具集合，避免未发现的新工具被静默藏在冻结 tools/list 后。
    @param saved 已保存的会话检查点（含 restart）。
    @param incoming_tools 当前轮标准化后的完整工具声明列表。
    @param allowed_new_names 可选允许在本次恢复中通过 tool_reference 新解锁的工具名集合。
    @return 兼容时返回 (frozen_tools, extra_tools)；删改旧工具或含无发现证据的新增工具返回 None。
    """
    point = saved.get('restart') if isinstance(saved, dict) else None
    if not isinstance(point, dict) or not isinstance(point.get('tools'), str):
        return None
    incoming = incoming_tools or []
    if point['tools'] == _digest(incoming) and 'active_tools' not in point:
        return list(incoming), []
    frozen_names = point.get('frozen_tool_names')
    if (point.get('frozen_has_lazy') is not True
            or not isinstance(frozen_names, list) or not frozen_names
            or not incoming):
        return None
    inc_by_name = {}
    for item in incoming:
        name = item.get('name') if isinstance(item, dict) else None
        if not isinstance(name, str) or name in inc_by_name:
            return None
        inc_by_name[name] = item
    if any(not isinstance(name, str) or name not in inc_by_name for name in frozen_names):
        return None
    frozen = [inc_by_name[name] for name in frozen_names]
    if _digest(frozen) != point['tools']:
        return None
    if 'active_tools' in point:
        active_names = point.get('active_tool_names')
        if (not isinstance(active_names, list)
                or any(not isinstance(name, str) or name not in inc_by_name for name in active_names)):
            return None
        active = [inc_by_name[name] for name in active_names]
        if _digest(active) != point['active_tools']:
            return None
        known_names = set(active_names)
    else:
        known_names = set(frozen_names)
    # 仅放行检查点已解锁的工具与本次明确经 tool_reference 发现的工具；其余新增工具走正常重建注册。
    allowed_set = set(allowed_new_names)
    if not (set(inc_by_name) <= (known_names | allowed_set)):
        return None
    frozen_set = set(frozen_names)
    ordered_extra = [name for name in active_names if name not in frozen_set] if 'active_tools' in point else []
    extra_seen = set(ordered_extra)
    extra = [inc_by_name[name] for name in ordered_extra]
    extra.extend(item for item in incoming if item['name'] not in frozen_set and item['name'] not in extra_seen)
    return frozen, extra


def _frozen_tools_from_parked(parked):
    """从停放载荷中还原首轮冻结工具集，兼容尚未保存 frozen_tool_names 的旧停放检查点。
    @param parked 已保存的 parked_tool 字典。
    @return 首轮冻结工具声明列表。
    """
    saved_tools = parked.get('tool_definitions') or []
    frozen_names = parked.get('frozen_tool_names')
    if isinstance(frozen_names, list) and frozen_names:
        by_name = {item['name']: item for item in saved_tools if isinstance(item, dict) and isinstance(item.get('name'), str)}
        if all(isinstance(name, str) and name in by_name for name in frozen_names):
            return [by_name[name] for name in frozen_names]
    return list(saved_tools)


def _expand_history_tool_references(turns, tools, frozen_tools=None):
    """为历史导入/停放恢复生成浅拷贝，将其中的 Messages ToolSearch tool_reference 展开为完整 Schema 与调用指引。
    不原地改写原始 turns，保护历史摘要与回执身份不变。
    @param turns 待写入原生对话库的原始历史轮次列表。
    @param tools 当前轮完整工具列表。
    @param frozen_tools 可选首轮冻结工具列表（缺省视作全量 tools）。
    @return 仅浅拷贝受影响条目的轮次列表；无命中返回原列表。
    """
    if not turns or not tools:
        return turns
    frozen = list(frozen_tools) if frozen_tools else list(tools)
    frozen_names = {item['name'] for item in frozen}
    extra = [item for item in tools if item['name'] not in frozen_names]
    lookup = tui_caller_tools.build_tool_reference_lookup(frozen, extra)
    if not lookup:
        return turns
    changed = False
    out_turns = []
    for turn in turns:
        parts = turn.get('parts') if isinstance(turn, dict) else None
        if not isinstance(parts, list):
            out_turns.append(turn)
            continue
        turn_changed = False
        new_parts = []
        for part in parts:
            resp_entry = part.get('functionResponse') if isinstance(part, dict) else None
            if isinstance(resp_entry, dict) and isinstance(resp_entry.get('response'), dict):
                expanded = tui_caller_tools.expand_response_tool_references(resp_entry['response'], lookup)
                if expanded is not resp_entry['response']:
                    turn_changed = True
                    changed = True
                    new_parts.append({**part, 'functionResponse': {**resp_entry, 'response': expanded}})
                    continue
            new_parts.append(part)
        out_turns.append({**turn, 'parts': new_parts} if turn_changed else turn)
    return out_turns if changed else turns


def _resume_checkpoint(folder, source, saved, value, history, *, pdf_budget=None, until=None, cancelled=None):
    """同代停放在原库旁暂存，安装交接仍导入独立工作区。
    @param folder 本轮所属目录。@param source 旧对话库。@param saved 原检查点。
    @param value 当前私有作业。@param history 本轮已核对前文。@param pdf_budget 可选共享 PDF 预算。
    @param until 外层单调截止。@param cancelled 取消事件。@return 待发布的原生坐标或空。
    """
    point = saved['restart']
    parked = saved.get('parked_tool')
    allowed_new = ()
    if parked and value['messages_history']:
        # 停放中的 ToolSearch 恢复允许本次尾批 functionResponse 内经 tool_reference 发现的新增工具。
        tail_responses = [
            part['functionResponse']
            for turn in history[parked['prefix_count']:]
            if isinstance(turn, dict) and isinstance(turn.get('parts'), list)
            for part in turn['parts']
            if isinstance(part, dict) and isinstance(part.get('functionResponse'), dict)
        ]
        allowed_new = tui_caller_tools.tool_reference_names(tail_responses)
    split = _split_frozen_tools(saved, value['tool_definitions'], allowed_new_names=allowed_new)
    if (saved.get('agent_system_sha256') != value['agent_system_sha256']
            or saved.get('effective_progress_prompt') != value['effective_progress_prompt']
            or saved.get('effective_subagent_prompt') != value['effective_subagent_prompt']
            or saved.get('reminder_sha256') != value['applied_reminder']
            or split is None):
        return None
    frozen_tools, extra_tools = split
    session = point['session']
    # 原工作区进入原厂系统词。沿用已核对的 restart 坐标，None 就是作用域根目录。
    workspace = point.get('workspace', '')
    reuse = source.name != 'upgrade.db' and (workspace is None or
                                            isinstance(workspace, str) and WORKSPACE_KEY.fullmatch(workspace))
    if reuse:
        destination = source.with_name(f'.{session}.resume-{uuid4().hex}.tmp')
    else:
        workspace = uuid4().hex
        target = folder / 'workspaces' / workspace
        destination = target / 'home/.gemini/antigravity-cli/conversations' / (session + '.db')
    tail, tail_images = [], []
    if parked:
        # 先在写入暂存库或替换原库之前完成尾批 PDF 渲染与媒体校验；InputError 直接透传以保留原检查点。
        # 按本次实际入口协议传 messages 标志，防止把 Gemini 业务 JSON 中的 result 字段误当 Claude 媒体块解析。
        tail_turns = history[parked['prefix_count']:]
        if value['messages_history'] and value['tool_definitions']:
            tail_turns = _expand_history_tool_references(tail_turns, value['tool_definitions'], frozen_tools)
        tail, tail_images = tui_history.native_history(
            tail_turns,
            messages=value['messages_history'],
            pdf_budget=pdf_budget,
            until=until,
            cancelled=cancelled,
        )
    try:
        if not reuse:
            directory = folder
            private_directory(directory)
            for part in destination.parent.relative_to(folder).parts:
                directory = directory / part
                private_directory(directory)
        end = tui_native_history.resume_copy(
            source, destination, session, point['step'], tail,
            point.get('planner_sha256'),
            reject_external_media=(source.name == 'upgrade.db' and interactive.SOURCE_VERSION != '1.5.20'),
        )
    except (ValueError, TypeError, OSError, sqlite3.Error):
        if reuse:
            with suppress(OSError):
                destination.unlink(missing_ok=True)
        elif target.resolve() == target:
            shutil.rmtree(target, ignore_errors=True)
        return None
    result = {'phase': 'ready', 'session': session, 'step': end, 'workspace': workspace,
              'inherit_mcp': bool(value['tool_definitions']), 'structured_history': True, 'verified_resume': True}
    if extra_tools:
        result['frozen_tools'] = frozen_tools
        result['extra_tools'] = extra_tools
    for key in ('reminder_step', 'lazy_hint_step', 'cwd_hint_step', 'checkpoint_step'):
        if type(saved.get(key)) is int:
            result[key] = saved[key]
    if isinstance(saved.get('cwd_hint_cwd'), str):
        result['cwd_hint_cwd'] = saved['cwd_hint_cwd']
    if tail_images:
        result['tail_images'] = tail_images
    if reuse:
        result['staged_db'] = destination
    return result


def _client_extension(value, offset):
    """按网关标记读取稳定扩展。@param value 已验证作业。@param offset 稳定块之前的用户分片数。
    @return 保留用户权限的提醒。正文只用于压缩恢复。
    """
    body = value['body']
    rows = body.get('contents')
    if (not value['messages_history'] or 'systemInstruction' in body or not isinstance(rows, list)
            or type(offset) is not int or offset <= 0):
        raise InputError('invalid_system_prompt_policy')
    # 客户端压缩后，最前面可能是摘要和占位答复。只按用户分片计数，避免依赖模型历史的分块方式。
    for row in rows:
        if not isinstance(row, dict) or row.get('role') != 'user':
            continue
        parts = row.get('parts')
        if not isinstance(parts, list):
            raise InputError('invalid_system_prompt_policy')
        if offset < len(parts):
            break
        offset -= len(parts)
    else:
        raise InputError('invalid_system_prompt_policy')
    if not offset or any(not isinstance(part, dict) or 'functionResponse' in part for part in parts):
        raise InputError('invalid_system_prompt_policy')
    # 网关把相邻同类分片合为一块，首个稳定块之后按当轮、稳定交替。只取标记起点之后的稳定块。
    stable = []
    for index, part in enumerate(parts[offset:]):
        text = interactive.plain_text(part)
        if not text or not text.startswith('\n\n<system-reminder>\n') or not text.endswith('\n</system-reminder>'):
            raise InputError('invalid_system_prompt_policy')
        if index % 2 == 0:
            stable.append(text[2:])
    return '\n\n'.join(stable)


def _checkpoint_reminder(value):
    """合并本次检查点需要恢复的用户提醒。@param value 已投影作业。@return 扩展和账号提醒原文。"""
    return '\n\n'.join(text for text in (value.get('client_extension'), value.get('reminder')) if text)


def _cwd_hint_needed(cwd, saved_step, saved_cwd, checkpoint_step):
    """判断本轮是否需要注入或补注客户端工作目录纠偏。@param cwd 当前有效目录。
    @param saved_step 上次注入步号。@param saved_cwd 上次注入目录。@param checkpoint_step 最近压缩步号。
    @return 需要注入时为真。
    """
    return bool(cwd) and (
        type(saved_step) is not int
        or saved_cwd != cwd
        or (type(checkpoint_step) is int and checkpoint_step > saved_step)
    )


def _image_order_note(history_count, current_count, *, has_video=False):
    """构造与 interactive.Conversation.ask 一致的历史附件说明，供容量预算判定复用。
    @param history_count 历史附件数。@param current_count 本轮附件数。@param has_video 是否含视频附件。@return 附加说明或空串。
    """
    if not history_count:
        return ''
    if has_video:
        note = f'\n\n附件按顺序排列，前 {history_count} 个是旧对话中编号的媒体附件。'
        if current_count:
            note += f'后 {current_count} 个是本轮用户的媒体附件。'
        return note
    note = f'\n\n附件按顺序排列，前 {history_count} 张是旧对话中编号的图片。'
    if current_count:
        note += f'后 {current_count} 张是本轮用户的图片。'
    return note


def _format_pdf_suffix(label_spans, pdf_notes, *, offset=0):
    """按合并历史/停放尾批后的全局 1-based 附件位置格式化当前轮名称标签与截断提示。
    @param label_spans 相对 1-based (start, end, displayName) 列表。@param pdf_notes 截断提示列表。
    @param offset 前置历史或停放尾批图片数。@return 需追加到正文末尾的文本或空串。
    """
    parts = []
    labels = pdf_render.format_media_labels(label_spans, offset=offset)
    if labels:
        parts.append('本轮附件名称（按序号）' + json.dumps(labels, ensure_ascii=False))
    parts.extend(pdf_notes)
    return ('\n' + '\n'.join(parts)) if parts else ''


def _append_pdf_suffix(prompt, label_spans, pdf_notes, value, *, offset=0, tail_note='', check_limit=True):
    """将按全局偏移格式化后的 PDF 名称与截断提示附加到正文，并在超 192KB 时按逆序撤回可选提示。
    @param prompt 待追加的正文。@param label_spans 相对名称范围列表。@param pdf_notes 截断提示列表。
    @param value 当前作业字典。@param offset 前置历史图片数。@param tail_note 额外附件说明。
    @param check_limit 是否执行 192KB 预算校验。@return 追加后的正文。
    """
    pdf_suffix = _format_pdf_suffix(label_spans, pdf_notes, offset=offset)
    if not pdf_suffix:
        return prompt
    prompt = interactive.native_text(prompt + pdf_suffix)
    rollbacks = value.get('optional_hint_rollbacks')
    if rollbacks:
        rollbacks[:] = [(interactive.native_text(text + pdf_suffix), flag) for text, flag in rollbacks]
        if check_limit:
            while rollbacks:
                framed = '<USER_REQUEST>\n' + interactive.editor_prompt(prompt) + tail_note + '\n</USER_REQUEST>\n'
                if len(framed.encode()) <= tui_history.NATIVE_USER_BYTES:
                    break
                prompt, flag = rollbacks.pop()
                value.pop(flag, None)
    if check_limit:
        framed = '<USER_REQUEST>\n' + interactive.editor_prompt(prompt) + tail_note + '\n</USER_REQUEST>\n'
        if len(framed.encode()) > tui_history.NATIVE_USER_BYTES:
            raise InputError('agy_tui_input_unsupported', field='/body/contents')
    return prompt


def _try_append_optional_hint(prompt, hint_body, contents_offset, tail_note=''):
    """在原厂编辑区单轮容量预算内追加可选系统提示，超限时静默省略以保全用户输入。
    @param prompt 当前待发送文本。@param hint_body 提示正文（不含外层标签）。
    @param contents_offset 末轮下标。@param tail_note 额外追加的附件说明。@return (最终文本, 是否已追加)。
    """
    hint = f'<system-reminder>\n{hint_body.strip()}\n</system-reminder>'
    try:
        candidate, _ = interactive.text_turn(
            {'contents': [{'role': 'user', 'parts': [{'text': prompt + '\n\n' + hint}]}]},
            contents_offset=contents_offset,
        )
        framed = '<USER_REQUEST>\n' + interactive.editor_prompt(candidate) + tail_note + '\n</USER_REQUEST>\n'
        if len(framed.encode()) > tui_history.NATIVE_USER_BYTES:
            return prompt, False
    except InputError:
        return prompt, False
    return candidate, True


def _same_side_query_input(value, previous):
    """比较在途侧路输入。@param value 新提交。@param previous 原提交。@return 任一身份摘要相同。"""
    return (value['prompt_sha256'] == previous.get('prompt_sha256')
            or value['plain_input_key'] is not None and value['plain_input_key'] == previous.get('plain_input_key'))


def _same_history_turn_input(value, previous, history_prefix_key, history_full_key):
    """判断两笔带历史 Messages 在途作业是否针对同一历史与同一轮输入，防止增删工具声明并行双发。
    @param value 新提交载荷。@param previous 在途作业载荷。
    @param history_prefix_key 新提交历史前缀摘要。@param history_full_key 新提交完整入站输入摘要。
    @return 同文同前缀或完整输入一致时返回 True。
    """
    prev_full = previous.get('history_full_key')
    if prev_full is not None and prev_full == history_full_key:
        return True
    if previous.get('prompt_sha256') == history_full_key:
        return True
    prev_prefix = previous.get('history_prefix_key')
    if prev_prefix is not None and prev_prefix != history_prefix_key:
        return False
    return _same_side_query_input(value, previous)


def _text_timeout_history(folder, previous, history, value):
    """恢复超时前已核对的历史。@param folder 会话目录。@param previous 已关闭的原轮记录。
    @param history 本次客户端前文。@param value 独立的新请求。@return 用于新原生轮的前文。
    """
    original = previous['timed_out_input']
    expected = previous['stop_history_key']
    current = value['body']['contents'][-1]
    original_key = original['key']
    history_key = _history_key(history) if history else expected
    if history_key != expected:
        tail = history[-1:]
        if _history_key(tail) != original_key or _history_key(tail, expected) != history_key:
            raise InputError('agy_tui_history_mismatch', field='/body/contents')
    else:
        current_key = _history_key([current])
        if current_key == original_key:
            raise InputError('agy_tui_session_uncertain', diagnostic_code='agy_tui_text_timeout_replay')
        if not history:
            # 后续超时期间，较早的无前文重发仍须遵守原防重回执。
            _guard_prompt_receipts(folder, (value['prompt_sha256'], 'recovery-' + current_key))
            history = _restore_visible_history(folder, previous.get('visible_history'), expected)
        original_input = _restore_visible_history(folder, original, original_key)
        history = [*history, *original_input]
        history_key = _history_key(original_input, expected)
    # 随新轮导入原输入作为历史资料。公开历史仍按客户端实发内容保存，供下一问核对。
    value['prompt_sha256'] = _history_key([current], history_key)
    return history


@dataclass
class TurnJob:
    """冻结调用方和原轮取消信号，直到物理收口完成。"""

    api_token_id: int
    cancelled: threading.Event
    value: dict
    until: float
    scope: str | None
    revision: str
    checkpoint_scope: str | None = None
    has_prior_history: bool = False
    side_query: bool = False
    cancellable: bool = True
    calls: list | None = None
    model_key: str | None = None
    receipt: tuple | None = None
    following: 'TurnJob | None' = None
    parkable: bool = False
    park_requested: bool = False
    closing: bool = False
    text_followup: bool = False
    relay_enabled: bool = False
    wait_cap: float | None = None
    search_cancelled: threading.Event | None = None
    can_add_tools: bool = False
    page_reader: str | None = None
    pending_tools: list | None = None
    call_arg_schemas: dict | None = None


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


@dataclass(eq=False)
class _ReapingWorker:
    """记录正在锁外关闭的交互进程及其作用域，防止重复关闭和同作用域凭据冲突。"""

    actor: interactive.Conversation
    scope: str | None
    closing: bool = True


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
                         (__file__, interactive.__file__, tui_caller_stdio.__file__, tui_caller_tools.__file__,
                          tui_history.__file__, tui_native_history.__file__, tui_rejections.__file__, token_relay.__file__))
                         or digest(Path(interactive.__file__)))
        self.condition = threading.Condition()
        self.diagnostic_lock = threading.Lock()
        self.jobs = {}
        self.finished = deque(maxlen=256)
        self.receipts = OrderedDict()
        self.controls = {}
        self.attached = set()
        self.shadow_attached = {}
        self.idle = OrderedDict()
        self.running = 0
        self.reaping = []
        self.reaping_scopes = {}
        self.closed = False
        self.credential_generation = 0
        self.credential_identity = None
        # 网关送来的最新访问凭据，供热进程到期前经本机端点换用。
        self.refresh_snapshot = None
        try:
            self.relay = token_relay.TokenRelay(config.get('proxy_url'), self._current_refresh)
        except (OSError, ValueError, subprocess.SubprocessError):
            # 缺少证书工具时退回原有的只读访问凭据，网关按声明不再推送新代次。
            logging.warning('AGY 受管刷新代理不可用，原生进程沿用启动时的访问凭据')
            self.relay = None
        self.output = Output()
        self.reaper = threading.Thread(target=self._reap, daemon=True)
        self.reaper.start()

    def _current_refresh(self):
        with self.condition:
            return dict(self.refresh_snapshot) if self.refresh_snapshot else None

    def _relay_options(self, module):
        """选择原生进程的刷新方式。@param module 已登记的交互适配。@return 支持时交给适配的代理参数。"""
        return {'relay': self.relay} if self.relay is not None and getattr(module, 'MANAGED_REFRESH', False) else {}

    def _record_refresh(self, snapshot):
        """保留代次最新、到期最晚的网关快照，并同步延长可受管刷新的等待工具轮截止。调用方持有条件锁。
        @param snapshot 已核验快照。@return 无。
        """
        current = self.refresh_snapshot
        if current is None or (snapshot['credential_generation'], snapshot['expires_at']) > (
                current['credential_generation'], current['expires_at']):
            self.refresh_snapshot = dict(snapshot)
            self._extend_relay_waiters()

    def _extend_relay_waiters(self):
        """受管刷新收到更晚到期的快照时，按 TOOL_WAIT_SECONDS 上限同步延长等待中的可停放工具轮。
        调用方持有条件锁。@return 无。
        """
        refresh = self.refresh_snapshot
        if refresh is None or not self.jobs:
            return
        now_ms = time.time_ns() // 1_000_000
        now_mono = time.monotonic()
        target = now_mono + max(0, (refresh['expires_at'] - now_ms) / 1000)
        for job in self.jobs.values():
            if (job.relay_enabled and job.wait_cap is not None and job.calls
                    and job.following is None and not job.park_requested and not job.cancelled.is_set()):
                extended = min(job.wait_cap, target)
                if extended > job.until:
                    job.until = extended

    def emit(self, kind, request_id=None, **fields):
        """发出与原环境绑定的控制回执。@param kind 事件名。@param request_id 原作业。@param fields 回执字段。@return 无。"""
        self.output.emit({'protocol': 'agy-account-supervisor', 'schema_version': 1, 'type': kind,
            'account_id': self.config['account_id'], 'environment_id': self.config['environment_id'],
            'environment_generation': self.config['environment_generation'], 'request_id': request_id,
            'source_sha256': interactive.SOURCE_SHA, 'backend': INTERACTIVE, 'protocol_version': 2,
            'adapter_revision': self.revision, **fields})

    def _owns_submission(self, value):
        return value.get('type') in ('submit', 'search') and all(
            type(value.get(key)) is type(self.config[key]) and value[key] == self.config[key]
            for key in ('account_id', 'environment_id', 'environment_generation'))

    def _capture_status(self, enabled):
        if enabled is not True:
            return 'disabled'
        try:
            private_directory(Path(self.config['capture_root']))
        except (KeyError, OSError, TypeError, ValueError):
            return 'failed'
        return 'queued'

    def _record_rejection(self, value, error):
        if not self._owns_submission(value) or value.get('capture_enabled') is not True:
            return
        # 诊断单独持锁，文件系统故障不改变已发出的私有拒绝及作业状态。
        with self.diagnostic_lock:
            try:
                tui_rejections.record(self.sessions / 'input-rejections.json', value.get('request_id'), error)
            except (OSError, ValueError):
                pass

    def _record_safety_policy(self, value):
        requested = value['requested_safety_settings']
        if requested and value['capture_enabled']:
            with self.diagnostic_lock:
                try:
                    tui_rejections.record_safety_policy(self.sessions / 'safety-policy.json', value['request_id'], requested)
                except (OSError, ValueError):
                    pass

    def submit(self, raw):
        """确认请求能力和独立会话后登记作业。@param raw 已鉴权的私有提交。@return 无。"""
        if raw.get('type') != 'submit':
            raise InputError('agy_tui_operation_unsupported')
        projection = raw.get('tui_projection', False)
        followup = raw.get('tui_tool_followup', False)
        verified_history = raw.get('tui_tool_history_verified', False)
        history_fork = raw.get('tui_history_fork', False)
        if (type(projection) is not bool or type(followup) is not bool
                or type(verified_history) is not bool or verified_history and not followup
                or type(history_fork) is not bool or history_fork and followup):
            raise InputError('agy_tui_projection_invalid')
        generation_seconds = TUI_STREAM_SECONDS if projection else GENERATION_SECONDS
        original = raw.get('previous_tool_attempt')
        expected_revision = raw.get('previous_tool_revision')
        relayed = raw.get('credential_relay')
        if relayed is not None:
            # 热续轮仍以开出工具时的快照核对归属；新代次只交给本机刷新端点，且必须未过期。
            validate_snapshot(relayed, self.config)
        # 仅当本监督器已启用受管刷新、本次属于热续轮且携带未过期新代次时，才允许原快照仅豁免过期检查。
        allow_expired_snapshot = (
            original is not None
            and expected_revision is not None
            and relayed is not None
            and self.relay is not None
        )
        value = validate_submission({key: item for key, item in raw.items()
            if key not in ('client_session', 'shadow_session', 'tui_projection', 'messages_history', 'previous_tool_attempt',
                           'previous_tool_revision', 'tui_tool_followup', 'tui_tool_history_verified',
                           'tui_history_fork', 'auto_compact_override', 'credential_relay', 'client_cwd',
                           'client_extension_offset')}, self.config,
            generation_seconds=generation_seconds,
            allow_expired_snapshot=allow_expired_snapshot)
        if relayed is not None and relayed['credential_generation'] < value['credential_snapshot']['credential_generation']:
            raise InputError('invalid_access_snapshot')
        client_cwd = raw.get('client_cwd')
        # client_cwd 属于可选纠偏提示，非法值静默降级为省略，绝不因可选字段拒绝正常请求。
        if (not isinstance(client_cwd, str) or not client_cwd or len(client_cwd.encode('utf-8')) > 4096
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in client_cwd)):
            client_cwd = None
        value['client_cwd'] = client_cwd
        value['auto_compact_override'] = auto_compact.normalize(raw.get('auto_compact_override'))
        value['messages_history'] = raw.get('messages_history') is True
        if 'client_extension_offset' in raw:
            value['client_extension'] = _client_extension(value, raw['client_extension_offset'])
        value['tui_projection'] = projection
        value['history_prompt_key'] = verified_history or history_fork
        body = value['body']
        value['generation_config'] = body.get('generationConfig', {})
        if (original is None) != (expected_revision is None):
            raise InputError('tool_continuation_identity')
        if followup and original is not None:
            raise InputError('agy_tui_history_unverified', field='/body/contents')
        value['plain_input_key'] = None
        value['can_fork_plain_input'] = False
        if value.get('gif_frames') and tui_history.has_gif(body, messages=value['messages_history']):
            raise InputError('agy_tui_operation_unsupported', field='/body/contents')
        tool_notices = []
        value['tool_definitions'] = interactive.tool_definitions(body, notices=tool_notices)
        value['tool_compatibility_notes'] = tool_notices
        value['has_system_policy'] = 'system_prompt_policy' in raw or 'systemInstruction' in body
        plain = {key: item for key, item in body.items() if key not in ('tools', 'toolConfig', 'systemInstruction')}
        requested_safety_settings = []
        if value.get('disable_safety_filtering') and 'safetySettings' in plain:
            # 已冻结账号覆盖的请求只从交互输入移除该项。原正文仍参与工具归属和续轮核对。
            requested_safety_settings = plain.pop('safetySettings')
            validate_safety_settings(requested_safety_settings)
        value['requested_safety_settings'] = requested_safety_settings
        history = []
        prompt = None
        cold_receipt = False
        value['current_images'] = []
        if original is None:
            contents = plain.get('contents')
            if not isinstance(contents, list) or not contents:
                raise InputError('agy_tui_input_unsupported', field='/body/contents')
            history = contents[:-1]
            current = contents[-1]
            count = 0
            # 从旧客户端恢复时，末条用户消息可能先附已结束的回填，再提出新问题。
            # 真正等待中的作业由 previous_tool_attempt 进入独立的 _attach，始终核对原批次。
            if isinstance(current, dict) and current.get('role', 'user') == 'user':
                parts = current.get('parts')
                if isinstance(parts, list):
                    # 较早的备注和回填可以交错。最后一个回填之后的独立输入才是本轮，保留原始顺序。
                    count = next((i + 1 for i in range(len(parts) - 1, -1, -1)
                                  if isinstance(parts[i], dict) and 'functionResponse' in parts[i]), 0)
                if count and count < len(parts):
                    history = [*history, {**current, 'parts': parts[:count]}]
                    current = {**current, 'parts': parts[count:]}
                else:
                    if count and (history_fork or raw.get('client_session') is not None):
                        cold_receipt = True
                        # 原进程已退出时，真实工具结果随完整历史导入。此提示只用来触发模型续答。
                        history = contents
                        current = {'role': 'user', 'parts': [{'text': '根据本轮已提供的工具结果继续完成原任务。'}]}
                    count = 0
            prompt, _ = interactive.text_turn({**plain, 'contents': [current]}, contents_offset=len(contents) - 1,
                                               parts_offset=count, current_images=value['current_images'],
                                               defer_labels=True)
            if not cold_receipt and all(interactive.plain_text(part) is not None for part in current['parts']):
                value['plain_input_key'] = _history_key([current])
                value['can_fork_plain_input'] = bool(history and not followup)
        else:
            # 回填的最后一条是工具结果。本次业务参数仍须经过首轮相同的能力检查。
            interactive.text_turn({**plain, 'contents': [{'role': 'user', 'parts': [{'text': '工具回执'}]}]})
        until = deadline(value['deadline_unix_ms'], generation_seconds)
        session = raw.get('client_session')
        shadow_session = raw.get('shadow_session')
        if shadow_session is not None and (
                not isinstance(shadow_session, str) or not SESSION_KEY.fullmatch(shadow_session)
                or session is not None or original is not None or not value['messages_history']
                or followup or verified_history or history_fork):
            raise InputError('agy_tui_session_invalid')
        scope = None
        identity = [value[key] for key in ('account_id', 'environment_id', 'environment_generation', 'api_token_id')]
        if session is not None:
            if not isinstance(session, str) or not SESSION_KEY.fullmatch(session):
                raise InputError('agy_tui_session_invalid')
            scope = hashlib.sha256(json.dumps([*identity, session]).encode()).hexdigest()
            if cold_receipt or verified_history or history_fork:
                # 新轮用完整历史定位，避免两次独立的「继续」共用旧文字的待核对回执。
                value['prompt_sha256'] = _history_key(body['contents'])
            elif prompt is not None:
                # 无图旧回执继续按原文命中；计算附件防重摘要时排除仅用于报错定位的诊断路径 field，
                # 防止完整历史与增量重发或换分片重试因下标变化产生不同摘要而绕过待核对回执。
                media_identity = [{k: v for k, v in item.items() if k != 'field'}
                                  for item in value['current_images']]
                value['prompt_sha256'] = (_digest([prompt, media_identity]) if media_identity
                                          else hashlib.sha256(prompt.encode()).hexdigest())
        # 客户端的辅助请求独立展示，后续主轮不会重发它们。原工具回执仍按调用方身份核对。
        auxiliary = _messages_auxiliary(value, prompt, unbound=scope is None)
        value['allow_empty_suggestion'] = auxiliary == 'suggestion'
        checkpoint_scope = None if auxiliary else scope
        # 辅助键只允许查找副本。两端模板识别有差异时仍然使用独立目录，绝不写入主检查点。
        lookup_scope = (hashlib.sha256(json.dumps([*identity, shadow_session]).encode()).hexdigest()
                        if shadow_session is not None else scope)
        shadow_full_key = None
        if (auxiliary in ('away_summary', 'suggestion', 'compaction') and lookup_scope and history and value['messages_history']
                and original is None and not value['current_images']
                and not (history_fork or followup or cold_receipt or verified_history)):
            try:
                shadow_full_key = _history_key(history)
            except InputError:
                shadow_full_key = None
        side_candidate = bool(checkpoint_scope and value['messages_history'] and not history and not value['tool_definitions']
                              and not followup and not cold_receipt and original is None)
        if history_fork and (original is not None or not history):
            raise InputError('agy_tui_history_unverified', field='/body/contents')
        if followup and (not checkpoint_scope or not value['messages_history'] or cold_receipt or not history):
            raise InputError('agy_tui_history_mismatch', field='/body/contents')
        value['cold_tool_receipt'] = cold_receipt or verified_history
        snapshot = value['credential_snapshot']
        generation = snapshot['credential_generation']
        token = hashlib.sha256(snapshot['access_token'].encode()).digest()
        request_id = value['request_id']
        with self.condition:
            if self.closed or request_id in self.jobs or request_id in self.finished:
                raise InputError('request_already_registered')
            if original is not None:
                # 同一作业用原快照完成接续。新作业的凭据高水位只约束新进程。
                self._attach(original, value, until, scope, expected_revision, relayed=relayed)
                return
            if generation < self.credential_generation or generation == self.credential_generation and token != self.credential_identity:
                raise InputError('stale_credential_generation')
            if checkpoint_scope:
                # 物理工作区与公开会话分开，原回填仍由原作业按公开会话领取。
                if history_fork:
                    checkpoint_scope = _digest([scope, request_id])
                elif history:
                    checkpoint_scope = self._history_workspace(
                        scope, history, messages=value['messages_history'], model=value['model'],
                    )
                if checkpoint_scope != scope:
                    value['history_origin'] = scope
            single_turn_full_key = None
            single_turn_guard_keys = None
            single_turn_messages = bool(
                checkpoint_scope and value['messages_history'] and not history
                and not followup and not cold_receipt and original is None
            )
            tools_scope = _digest([scope, 'tools', value['model']]) if single_turn_messages else None
            model_scope = _digest([scope, 'model', value['model']]) if single_turn_messages else None
            if checkpoint_scope and not history:
                # 单轮无历史请求在持锁路径仅计算一次完整输入摘要，供公开会话防重指针核对与停放隔离复用。
                single_turn_full_key = _history_key(body['contents'])
                single_turn_guard_keys = (
                    value['prompt_sha256'],
                    single_turn_full_key,
                    *(['recovery-' + value['plain_input_key']] if value['plain_input_key'] is not None else ()),
                )
                self._guard_parked_new_dialogue(scope, single_turn_full_key, single_turn_guard_keys)
            if single_turn_messages and any(
                    job.scope == scope and _same_side_query_input(value, job.value)
                    for job in self.jobs.values()):
                # 公开会话下主工作区、工具隔离工作区与临时侧路统一保持同文互斥，防止变更工具声明绕过防重。
                raise InputError('agy_tui_session_busy')
            if single_turn_messages and checkpoint_scope == scope:
                # 反向核对同模型工具隔离工作区的防重回执与崩溃遗留 active 状态。
                self._guard_cross_workspace_turn(
                    tools_scope, value, single_turn_full_key, single_turn_guard_keys,
                )
            history_messages_turn = bool(
                scope and checkpoint_scope and value['messages_history'] and history
                and not followup and not cold_receipt and not history_fork and original is None
            )
            history_prefix_key = None
            history_full_key = None
            history_guard_keys = None
            no_tools_scope = None
            if history_messages_turn:
                history_prefix_key = _history_key(history)
                history_full_key = _history_key(body['contents'])
                history_guard_keys = (
                    value['prompt_sha256'],
                    history_full_key,
                    *(['recovery-' + value['plain_input_key']] if value['plain_input_key'] is not None else ()),
                )
                # 按完整入站输入确定性派生隔离无工具工作区：同文重试（无论带工具或无工具）命中同一路径便于双向防重，
                # 同一主检查点下的多笔异文无工具侧路互不碰撞，且无工具子流续轮经 history-workspaces 延续热缓存。
                no_tools_scope = _digest([scope, 'no_tools', value['model'], history_full_key])
                value['history_prefix_key'] = history_prefix_key
                value['history_full_key'] = history_full_key
                if any(
                        job.scope == scope and job.has_prior_history
                        and job.value.get('model') == value['model']
                        and _same_history_turn_input(value, job.value, history_prefix_key, history_full_key)
                        for job in self.jobs.values()):
                    # 公开会话下主工作区与隔离无工具工作区对同前缀同文请求保持双向在途互斥，防止增删工具声明并行双发。
                    raise InputError('agy_tui_session_busy')
                if value['tool_definitions'] and checkpoint_scope != no_tools_scope:
                    # 反向核对同输入隔离无工具工作区的防重回执、超时输入与崩溃遗留 active 状态。
                    self._guard_cross_workspace_turn(
                        no_tools_scope, value, history_full_key, history_guard_keys,
                        history_prefix_key=history_prefix_key,
                    )
            if checkpoint_scope in self.attached:
                prior = [job for job in self.jobs.values() if job.checkpoint_scope == checkpoint_scope]
                # 并行的 Messages 网页摘要可以共用模型和系统词，按各笔正文区分独立输入。
                if side_candidate and prior and all(
                        not _same_side_query_input(value, job.value)
                        and (job.calls or job.value.get('tool_definitions') or job.has_prior_history
                             or job.value.get('model') != value['model'] or job.value['messages_history'])
                        for job in prior):
                    # 独立请求使用临时工作区，原作业保留会话占用和工具回填。
                    _guard_prompt_receipts(self.sessions / checkpoint_scope, single_turn_guard_keys)
                    checkpoint_scope, auxiliary = None, 'side_query'
                elif (single_turn_messages and not side_candidate and checkpoint_scope == scope and prior
                        and all(not job.has_prior_history and not job.calls
                                and not job.value.get('tool_definitions')
                                and not _same_side_query_input(value, job.value)
                                for job in prior)):
                    # 主作用域仅被先到的无工具单轮侧路占用时，带工具主首轮迁至专属工具工作区并行启动，
                    # 避免首轮连环 409 与后续 mcp_upgrade 污染，第 2 轮起经 history-workspaces 自动回接热进程。
                    self._guard_cross_workspace_turn(
                        scope, value, single_turn_full_key, single_turn_guard_keys,
                    )
                    # 同步核对同模型专属工作区，防止切模型失败留下的 unresolved/active 被工具工作区绕过。
                    self._guard_cross_workspace_turn(
                        model_scope, value, single_turn_full_key, single_turn_guard_keys,
                    )
                    if tools_scope in self.attached or model_scope in self.attached:
                        raise InputError('agy_tui_session_busy')
                    checkpoint_scope = tools_scope
                    value['history_origin'] = scope
                elif value['can_fork_plain_input'] and prior and all(
                        job.value['plain_input_key'] != value['plain_input_key'] for job in prior):
                    # 已登记的原作业保留占用。待重放的旧输入仍按原会话回执拦截。
                    _guard_prompt_receipts(self.sessions / checkpoint_scope, (
                        value['prompt_sha256'], _history_key(body['contents']),
                        'recovery-' + value['plain_input_key']))
                    raise InputError('agy_tui_session_busy', diagnostic_code='agy_tui_distinct_text_history')
                else:
                    raise InputError('agy_tui_session_busy')
            shadow_fork = None
            shadow_scope = None
            if shadow_full_key is not None:
                selected_shadow = self._select_shadow_fork(lookup_scope, value, history, auxiliary, shadow_full_key)
                if selected_shadow is not None:
                    shadow_fork, chosen = selected_shadow
                    shadow_scope = shadow_fork['scope']
            initial_prompt_sha256 = value.get('prompt_sha256')
            initial_history_prompt_key = value['history_prompt_key']
            if shadow_fork is None:
                try:
                    chosen = self._choose(checkpoint_scope, value, history, verified_history=verified_history,
                                          side_candidate=side_candidate)
                except InputError as error:
                    if error.diagnostic_code != 'agy_tui_new_dialogue_model' or checkpoint_scope != scope:
                        raise
                    # 已收口的主工作区与新模型各有档案。相同模型的无历史新轮共用这一工作区。
                    checkpoint_scope = _digest([scope, 'model', value['model']])
                    if checkpoint_scope in self.attached:
                        raise InputError('agy_tui_session_busy') from None
                    value['history_origin'] = scope
                    chosen = self._choose(checkpoint_scope, value, history, side_candidate=side_candidate)
            previous = chosen[0] or {}
            # 仅在新代尚无任何本地状态时查看安装方留存的旧代检查点（支持同二进制跨修订与连续多代空闲升级）。
            if (checkpoint_scope and history and not (history_fork or followup or verified_history)
                    and not previous and value['environment_generation'] > 1):
                upgrade = self._find_upgrade_checkpoint(identity, session, history, value, chosen)
                if upgrade:
                    value['restart_from'] = upgrade
                    if upgrade[1].get('parked_tool'):
                        # 跨代工具仍经过下方的期限、凭据、调用参数和单次结果校验。
                        previous = upgrade[1]
                        chosen = (previous, *chosen[1:])
            uncertain_attempt = previous.pop('uncertain_attempt', None)
            if (shadow_fork is None and single_turn_messages and not side_candidate
                    and checkpoint_scope == scope and chosen[4] is None
                    and previous.get('phase') == 'ready' and not uncertain_attempt
                    and 'timed_out_input' not in previous
                    and self._ready_mcp_capability(checkpoint_scope, previous) is False):
                # 主作用域已被先前的无工具单轮写为 ready(inherit_mcp=False)；无历史带工具 Messages 新首轮
                # 迁至工具专属工作区独立起势，避免经 mcp_upgrade 把无关侧路历史注入主对话。
                self._guard_cross_workspace_turn(
                    scope, value, single_turn_full_key, single_turn_guard_keys,
                )
                self._guard_cross_workspace_turn(
                    model_scope, value, single_turn_full_key, single_turn_guard_keys,
                )
                if tools_scope in self.attached or model_scope in self.attached:
                    raise InputError('agy_tui_session_busy')
                checkpoint_scope = tools_scope
                value['history_origin'] = scope
                chosen = self._choose(checkpoint_scope, value, history, verified_history=verified_history,
                                      side_candidate=False)
                previous = chosen[0] or {}
                uncertain_attempt = previous.pop('uncertain_attempt', None)
            if shadow_fork is None and single_turn_messages and not uncertain_attempt:
                # 无历史增量重试（仅携带 [Q]，无论带工具或无工具）命中已有历史的主检查点时，按已确认历史摘要还原完整输入摘要，
                # 反向核对对应隔离无工具工作区，防止 H+Q 在 no_tools_scope 写入未决/失败后被增量重试绕过防重。
                known_history = previous.get('history_key') or previous.get('stop_history_key')
                if isinstance(known_history, str) and SESSION_KEY.fullmatch(known_history):
                    continued_full_key = _history_key(body['contents'], known_history)
                    continued_no_tools = _digest([scope, 'no_tools', value['model'], continued_full_key])
                    if continued_no_tools != checkpoint_scope:
                        if continued_no_tools in self.attached:
                            raise InputError('agy_tui_session_busy')
                        self._guard_cross_workspace_turn(
                            continued_no_tools,
                            value,
                            continued_full_key,
                            (*single_turn_guard_keys, continued_full_key),
                            history_prefix_key=known_history,
                        )
            if (shadow_fork is None and history_messages_turn and not value['tool_definitions']
                    and checkpoint_scope != no_tools_scope and chosen[4] is None
                    and previous.get('phase') == 'ready' and not uncertain_attempt
                    and 'timed_out_input' not in previous and 'parked_tool' not in previous
                    and self._ready_mcp_capability(checkpoint_scope, previous) is True):
                # 主带工具工作区已就绪（inherit_mcp=True）时，无工具带历史侧路迁至隔离无工具工作区，
                # 防止覆写主会话检查点导致下一主轮 agy_tui_history_mismatch，同时保留无工具子流续轮缓存。
                # 若原工作区已启用 history_prompt_key 且当前前缀精确衔接已确认检查点，沿用 _choose 收敛后的
                # 完整输入摘要查重，避免文本超时恢复留下的旧短正文 / recovery- 回执误拦推进后的合法新轮。
                known_origin_history = previous.get('history_key') or previous.get('stop_history_key')
                origin_guard_keys = (
                    (history_full_key,)
                    if (previous.get('history_prompt_key') is True
                        and known_origin_history
                        and _matches_history(previous, value, history_prefix_key))
                    else history_guard_keys
                )
                self._guard_cross_workspace_turn(
                    checkpoint_scope, value, history_full_key, origin_guard_keys,
                    history_prefix_key=history_prefix_key,
                )
                if no_tools_scope in self.attached:
                    raise InputError('agy_tui_session_busy')
                checkpoint_scope = no_tools_scope
                value['history_origin'] = scope
                # 还原首次 _choose(主工作区) 可能改写的防重键与标记，确保新隔离工作区按自身状态独立核验。
                if initial_prompt_sha256 is not None:
                    value['prompt_sha256'] = initial_prompt_sha256
                value['history_prompt_key'] = initial_history_prompt_key
                chosen = self._choose(checkpoint_scope, value, history, verified_history=verified_history,
                                      side_candidate=False)
                previous = chosen[0] or {}
                uncertain_attempt = previous.pop('uncertain_attempt', None)
            cold_followup = verified_history and (chosen[0] is None or uncertain_attempt is not None)
            parked = previous.get('parked_tool')
            parked_side_query = side_candidate and 'parked_tool' in previous
            dialogue_guard_key = None
            if (checkpoint_scope and not history and not side_candidate and parked
                    and not uncertain_attempt and 'timed_out_input' not in previous):
                # 停放检查点严格等待带非空历史的 functionResponse；空历史单轮必为全新对话，
                # 核对原停放目录与同模型专属目录防重回执后分配全新隔离工作区，既保护原停放热恢复，又避免复用已 ready 隔离目录串上下文。
                _guard_prompt_receipts(self.sessions / checkpoint_scope, single_turn_guard_keys)
                if previous.get('model') != value['model']:
                    model_scope = _digest([scope, 'model', value['model']])
                    if model_scope != checkpoint_scope:
                        self._guard_workspace_replay(model_scope, single_turn_guard_keys)
                next_scope = _digest([scope, request_id])
                if next_scope in self.attached:
                    raise InputError('agy_tui_session_busy')
                checkpoint_scope = next_scope
                value['history_origin'] = scope
                value['history_prompt_key'] = verified_history or history_fork
                chosen = self._choose(checkpoint_scope, value, history, side_candidate=side_candidate)
                previous = chosen[0] or {}
                uncertain_attempt = previous.pop('uncertain_attempt', None)
                parked = previous.get('parked_tool')
                dialogue_guard_key = single_turn_full_key
            if (shadow_fork is None and checkpoint_scope and history
                    and not followup and not cold_receipt and not history_fork and original is None
                    and chosen[4] is None and not uncertain_attempt
                    and not value.get('rollback_pending')
                    and 'timed_out_input' not in previous and 'stop_history_key' not in previous):
                ready_mismatch = (
                    previous.get('phase') == 'ready'
                    and bool(previous.get('history_key'))
                    and not _matches_history(previous, value, _history_key(history), history=history)
                )
                parked_without_response = bool(
                    parked and not parked_side_query
                    and not (not value['tool_definitions'] and parked.get('tool_definitions'))
                    and not any(
                        'functionResponse' in part
                        for turn in body['contents'][parked['prefix_count']:]
                        for part in turn.get('parts', ())
                    )
                )
                if ready_mismatch or parked_without_response:
                    rollback = self._select_rollback_candidate(
                        self.sessions / checkpoint_scope,
                        scope,
                        checkpoint_scope,
                        no_tools_scope,
                        value,
                        history,
                        chosen,
                        initial_prompt_sha256,
                        initial_history_prompt_key,
                    )
                    if rollback is not None:
                        previous = copy.deepcopy(rollback['checkpoint'])
                        # 同步切换 chosen 元组，保证 _execute() 与 _turn() 沿回滚目标检查点校验并 --resume。
                        chosen = (previous, *chosen[1:])
                        parked = None
                        parked_side_query = False
                        value['rollback_from'] = rollback
            if followup:
                history_key = _history_key(history)
                if cold_followup:
                    # 本机缺少可接续档案时，才使用网关按持久回执核验过的完整结果。
                    previous.update(phase='empty', model=value['model'], kernel=chosen[1],
                                    workspace=uuid4().hex, stop_history_key=history_key, history_prompt_key=True)
                    chosen = (previous, *chosen[1:])
                elif previous.get('phase') != 'empty' or not previous.get('stop_history_key'):
                    raise InputError('agy_tui_history_unverified', field='/body/contents')
                elif history_key != previous['stop_history_key']:
                    raise InputError('agy_tui_history_mismatch', field='/body/contents')
            if cold_receipt and not parked and not history_fork:
                # 已送达的工具结果只能从同一历史快照导入。核对后直接触发模型续答。
                recovery_key = previous.get('tool_recovery_key')
                if recovery_key != value['prompt_sha256']:
                    hint = 'agy_tui_history_unavailable' if not previous else None
                    raise InputError('gemini_pending_results_mismatch', diagnostic_code=hint)
            elif parked and not parked_side_query:
                if parked['expires_at_ms'] <= time.time_ns() // 1_000_000:
                    raise InputError('gemini_pending_results_mismatch', diagnostic_code='agy_tui_history_unavailable')
                parked_frozen = _frozen_tools_from_parked(parked)
                if generation < parked['credential_generation']:
                    raise InputError('gemini_pending_results_mismatch')
                parked_delta = []
                if 'tools' in body or 'toolConfig' in body:
                    parked_delta = tui_caller_tools.monotonic_tool_delta(
                        parked['tool_definitions'], value['tool_definitions'],
                    )
                    if parked_delta is None or (parked_delta and not tui_caller_tools.has_lazy_tools(parked_frozen)):
                        raise InputError('gemini_pending_results_mismatch')
                prefix = history[:parked['prefix_count']]
                gemini_prefix = parked.get('gemini_prefix_key')
                prefix_matches = (
                    _history_key(prefix) == parked['prefix_key']
                    or (not value['messages_history']
                        and isinstance(gemini_prefix, str)
                        and (
                            (gemini_prefix == _parked_prefix_key(prefix, messages=False)
                             and _bare_model_calls_untampered(prefix, parked.get('gemini_bare_call_turns')))
                            # 只读兼容升级前旧内核落盘的 gemini_prefix_key（保留历史工具轮正文）。
                            or gemini_prefix == _parked_prefix_key(prefix, messages=False, strip_model_call_text=False)
                        ))
                )
                if not prefix_matches:
                    raise InputError('gemini_pending_history_mismatch')
                # 回填之外的用户输入已留给提示或历史。原批次只核对到最后一项结果。
                receipt_contents = body['contents'] if cold_receipt else None
                if not cold_receipt:
                    for index in range(len(history) - 1, len(prefix), -1):
                        user = history[index]
                        parts = user['parts']
                        last = next((offset for offset in range(len(parts) - 1, -1, -1)
                                     if 'functionResponse' in parts[offset]), None)
                        if last is not None:
                            receipt_contents = [*history[:index], {**user, 'parts': parts[:last + 1]}]
                            break
                if receipt_contents is None:
                    raise InputError('agy_tui_history_mismatch', field='/body/contents')
                parked_schemas = (
                    parked['call_arg_schemas']
                    if isinstance(parked.get('call_arg_schemas'), dict)
                    else _extract_call_arg_schemas(parked.get('tool_definitions'), parked['calls'])
                )
                parked_results, _ = _tool_results(
                    {**body, 'contents': receipt_contents},
                    prefix,
                    parked['calls'],
                    parked['model_key'],
                    call_arg_schemas=parked_schemas,
                    messages_history=bool(value.get('messages_history', True)),
                )
                if not value['messages_history']:
                    # 停放恢复沿监督器实际交付的 model_key 继承真实裸调用索引，不被中转剥离正文反推误记；
                    # 旧停放缺失 gemini_bare_call_turns 时已通过 strip_model_call_text=False 核验前文未剥离正文。
                    inherited_bare = (
                        list(parked['gemini_bare_call_turns'])
                        if isinstance(parked.get('gemini_bare_call_turns'), list)
                        else _bare_model_call_indices(prefix)
                    )
                    parked_calls_only = _history_key([{'role': 'model', 'parts': [{'functionCall': c} for c in parked['calls']]}])
                    if parked['model_key'] == parked_calls_only:
                        inherited_bare.append(parked['prefix_count'])
                    tail_offset = parked['prefix_count'] + 2
                    if len(body['contents']) > tail_offset:
                        inherited_bare.extend(
                            tail_offset + i for i in _bare_model_call_indices(body['contents'][tail_offset:])
                        )
                    value['gemini_bare_call_turns'] = inherited_bare
                if parked_delta:
                    # 仅放行在 Messages 回包中带 tool_reference 发现证据的新增工具，防止无发现入口的新工具被静默隐藏。
                    if (not value['messages_history']
                            or not ({item['name'] for item in parked_delta} <= tui_caller_tools.tool_reference_names(parked_results))):
                        raise InputError('gemini_pending_results_mismatch')
                if not ('tools' in body or 'toolConfig' in body) or not parked_delta:
                    value['tool_definitions'] = parked['tool_definitions']
                frozen_names = {item['name'] for item in parked_frozen}
                extra_after_park = [item for item in value['tool_definitions'] if item['name'] not in frozen_names]
                if extra_after_park:
                    value['frozen_tools'] = parked_frozen
                    value['extra_tools'] = extra_after_park
                point = previous.get('restart')
                if (not value.get('restart_from')
                        and _valid_restart(point, scope, chosen[2], value['environment_generation'])):
                    parent = self.sessions / checkpoint_scope
                    if point['workspace']:
                        parent = parent / 'workspaces' / point['workspace']
                    source = parent / 'home/.gemini/antigravity-cli/conversations' / (point['session'] + '.db')
                    value['restart_from'] = source, previous
            inherit_mcp = previous.get('inherit_mcp')
            value['mcp_upgrade'] = False
            if shadow_fork is None and previous.get('phase') == 'ready' and chosen[4] is None and value['tool_definitions']:
                inherit_mcp = self._ready_mcp_capability(checkpoint_scope, previous)
                # 旧检查点缺少证据时仍保留原会话与缓存，只有已知冻结为关闭时才迁移。
                value['mcp_upgrade'] = inherit_mcp is False
                if not value['mcp_upgrade']:
                    # 同代普通 ready 重启（空闲驱逐、压缩阈值变更或影子退役后重建）同步还原首轮冻结工具集，防止前缀失配。
                    ready_split = _split_frozen_tools(previous, value['tool_definitions'])
                    if ready_split is not None and ready_split[1]:
                        value['frozen_tools'], value['extra_tools'] = ready_split
                        value['tool_definitions'] = [*ready_split[0], *ready_split[1]]
            value['previous_inherit_mcp'] = inherit_mcp
            # 能力升级会创建新的原生 Agent。本轮使用已核对的当前设置，旧 Agent 摘要只约束恢复。
            pinned_prompt = (shadow_fork is not None
                             or (not parked_side_query and not cold_followup and not value['mcp_upgrade']
                                 and (previous.get('phase') == 'ready' or 'stop_history_key' in previous or parked)))
            prompt_changed = False if shadow_fork is not None else (pinned_prompt and self._project_pinned_system(value, previous))
            if parked_side_query or side_candidate and prompt_changed:
                # 停放回执和已冻结的系统提示继续归主会话，侧路使用当前内核与自己的提示。
                _guard_prompt_receipts(self.sessions / checkpoint_scope, single_turn_guard_keys)
                checkpoint_scope, auxiliary = None, 'side_query'
                chosen = self._choose(checkpoint_scope, value, history)
                previous = {}
                value['previous_inherit_mcp'] = None
                pinned_prompt = False
            if not pinned_prompt:
                progress = value['system_prompt_policy'].get('progress_prompt')
                subagent = value['system_prompt_policy'].get('subagent_prompt')
                if auxiliary:
                    progress = 'off' if progress is not None else None
                    subagent = 'off' if subagent is not None else None
                self._project_system(value, progress, subagent)
            reminder_index = value['reminder_index']
            if value['current_images'] and not getattr(chosen[3], 'CURRENT_IMAGES', False):
                raise InputError('agy_tui_input_unsupported', field=f"/body/contents/{len(body['contents']) - 1}/parts")
            if (value['policy_report'] is not None or value.get('disable_safety_filtering')) and not getattr(
                    chosen[3], 'SYSTEM_PROMPT_POLICY', False):
                raise InputError('agy_tui_system_prompt_unsupported')
            # 固定版恢复会话时使用档案中的原 Agent 正文，须在投递前核对实际能用的指令。
            if pinned_prompt and prompt_changed:
                raise InputError('agy_tui_system_prompt_session_changed')
            importing = shadow_fork is None and (value['mcp_upgrade'] or bool(history) and previous.get('phase') != 'ready')
            if importing:
                # 导入原因与上游缓存读数分别记录。真正写入原生历史后才发布。
                value['history_seed_reason'] = (
                    'mcp_upgrade' if value['mcp_upgrade'] else 'parked_tool' if parked and not parked_side_query
                    else 'history_fork' if history_fork else 'auxiliary' if auxiliary
                    else 'stop_history' if previous.get('stop_history_key') else 'external_history')
            if importing and not value['mcp_upgrade'] and not getattr(chosen[3], 'CLIENT_HISTORY', False):
                raise InputError('agy_tui_external_history_unsupported')
            value['history_reminder'] = ''
            if shadow_fork is not None:
                # 影子克隆已复用主检查点上下文与提醒，保持离席摘要/建议提示词纯净；若克隆阶段回退冷灌再按冷路径补注。
                shadow_fork['raw_prompt'] = prompt
                value['applied_reminder'] = previous.get('reminder_sha256')
                value['shadow_fork'] = shadow_fork
            else:
                if value.get('restart_from') is not None:
                    # 保留未拼入冷导入提醒的原文，若 _resume_checkpoint 命中原原生库则避免重复注入提醒。
                    value['restart_raw_prompt'] = prompt
                applied_reminder = None if importing else previous.get('reminder_sha256')
                # 扩展已在首轮用户消息和冷导入历史中。只有压缩越过上次位置才需要补回。
                compacted = previous.get('checkpoint_step')
                last_reminder = previous.get('reminder_step')
                restore = (not importing and type(compacted) is int
                           and (type(last_reminder) is not int or compacted > last_reminder))
                if value.get('client_extension') and (not history or importing):
                    value['reminder_injected'] = True
                if value['reminder'] is not None or restore and value.get('client_extension'):
                    inject = True
                    if importing:
                        # 短提醒随当前输入提交，避免埋在待压缩的长历史开头。
                        if (value['system_prompt_policy'].get('user_reminder_index') is not None
                                and reminder_index != len(body['contents']) - 1):
                            hint = f'历史第 {reminder_index + 1} 轮的用户提醒\n' + value['reminder']
                            value['history_reminder'], _ = interactive.text_turn({'contents': [{'parts': [{'text': hint}]}]})
                    elif value['reminder_sha256'] != applied_reminder:
                        if applied_reminder or reminder_index != len(body['contents']) - 1:
                            raise InputError('agy_tui_system_reminder_history_mismatch')
                    else:
                        inject = restore
                    if inject:
                        if not value['history_reminder']:
                            reminder = _checkpoint_reminder(value) if restore else value['reminder']
                            prompt, _ = interactive.text_turn({'contents': [{'role': 'user', 'parts': [
                                {'text': prompt + '\n\n' + reminder}]}]}, contents_offset=len(body['contents']) - 1)
                        value['reminder_injected'] = True
                        applied_reminder = value['reminder_sha256']
                value['applied_reminder'] = applied_reminder
                lazy_hint_step = previous.get('lazy_hint_step')
                checkpoint_step = previous.get('checkpoint_step')
                rollbacks = []
                if (not value['agent_system'].strip() and value['tool_definitions']
                        and (importing or type(lazy_hint_step) is not int
                             or type(checkpoint_step) is int and checkpoint_step > lazy_hint_step)
                        and tui_caller_tools.has_lazy_tools(value['tool_definitions'])):
                    # 空 Agent 正文保留原厂系统词，按需加载指引在单轮字节预算内随当前用户轮提交。
                    before_lazy = prompt
                    prompt, injected = _try_append_optional_hint(
                        prompt, interactive.LAZY_TOOL_HINT, len(body['contents']) - 1,
                    )
                    if injected:
                        value['lazy_hint_injected'] = True
                        rollbacks.append((before_lazy, 'lazy_hint_injected'))
                if (not auxiliary and value['client_cwd']
                        and (importing or _cwd_hint_needed(
                            value['client_cwd'], previous.get('cwd_hint_step'),
                            previous.get('cwd_hint_cwd'), checkpoint_step))):
                    # 原厂 CLI 始终会在 <user_information> 写入容器隔离目录，在单轮字节预算内按需补注真实 cwd。
                    before_cwd = prompt
                    prompt, injected = _try_append_optional_hint(
                        prompt, interactive.client_cwd_hint(value['client_cwd']), len(body['contents']) - 1,
                    )
                    if injected:
                        value['cwd_hint_injected'] = True
                        rollbacks.append((before_cwd, 'cwd_hint_injected'))
                if rollbacks:
                    # 保留注入前快照，若冷导入阶段追加历史附件说明后突破 192KB 上限则按逆序回退。
                    value['optional_hint_rollbacks'] = rollbacks
            if cold_followup:
                previous.update(agent_system_sha256=value['agent_system_sha256'],
                                effective_progress_prompt=value['effective_progress_prompt'],
                                effective_subagent_prompt=value['effective_subagent_prompt'])
                value['cold_followup'] = True
                value['uncertain_attempt'] = uncertain_attempt
            self.credential_generation, self.credential_identity = generation, token
            self._record_refresh(snapshot)
            if relayed is not None:
                self._record_refresh(relayed)
            if value['tool_definitions'] and not callable(getattr(chosen[3], 'tool_definitions', None)):
                raise InputError('agy_tui_caller_tools_unsupported:/body/tools')
            if dialogue_guard_key is not None:
                # 仅在全部写前预检通过后于同一条件锁内写入公开会话防重指针，保证在途/未决/取消重试跨原停放恢复不失守。
                dialogue_guard_path = (
                    private_dir(self.sessions / scope / 'parked-new-dialogue')
                    / (dialogue_guard_key + '.json')
                )
                atomic_json(dialogue_guard_path, {'scope': checkpoint_scope})
                value['dialogue_guard_path'] = dialogue_guard_path
            # 完整前文会在投递前释放。保留结构标识供并发侧路核对。
            job = TurnJob(value['api_token_id'], threading.Event(), value, until, scope, chosen[2],
                          checkpoint_scope=checkpoint_scope, has_prior_history=bool(history),
                          side_query=auxiliary == 'side_query')
            self.jobs[request_id] = job
            if checkpoint_scope:
                self.attached.add(checkpoint_scope)
            if shadow_scope:
                self.shadow_attached[shadow_scope] = job
            try:
                value['prior_history'] = history
                threading.Thread(target=self._execute, args=(value, prompt, until, checkpoint_scope, job.cancelled, chosen),
                                 daemon=True).start()
            except RuntimeError:
                self.jobs.pop(request_id)
                self.attached.discard(checkpoint_scope)
                if shadow_scope:
                    self.shadow_attached.pop(shadow_scope)
                self._clear_dialogue_guard(value)
                raise InputError('agy_tui_start_failed') from None

    def search(self, raw):
        """登记独立搜索或关联原工具的搜索。@param raw 已鉴权的私有提交。@return 无。"""
        value = validate_submission(raw, self.config)
        until = deadline(value['deadline_unix_ms'])
        request_id = value['request_id']
        snapshot = value['credential_snapshot']
        generation = snapshot['credential_generation']
        token = hashlib.sha256(snapshot['access_token'].encode()).digest()
        with self.condition:
            if self.closed or request_id in self.jobs or request_id in self.finished:
                raise InputError('request_already_registered')
            previous = value['body']['previous_request_id']
            parent = self.jobs.get(previous)
            if previous is not None:
                if (not parent or not parent.calls or not parent.cancellable or parent.cancelled.is_set()
                        or parent.following or parent.park_requested or parent.search_cancelled is not None
                        or parent.until <= time.monotonic()
                        or any(parent.value[key] != value[key] for key in ('api_token_id', 'model', 'native_model'))
                        or not any(call['name'] in ('WebSearch', 'web_search')
                            and isinstance(query := call['args'].get('query'), str) and query.strip() == value['body']['query']
                            for call in parent.calls)):
                    raise InputError('search_parent_mismatch')
                until = min(until, parent.until)
            if generation < self.credential_generation or generation == self.credential_generation and token != self.credential_identity:
                raise InputError('stale_credential_generation')
            job = TurnJob(value['api_token_id'], threading.Event(), value, until, None, self.revision)
            self.jobs[request_id] = job
            if parent:
                parent.search_cancelled = job.cancelled
            try:
                threading.Thread(target=self._execute_search, args=(job, parent), daemon=True).start()
            except RuntimeError:
                self.jobs.pop(request_id)
                if parent:
                    parent.search_cancelled = None
                raise InputError('search_start_failed') from None
            self.credential_generation, self.credential_identity = generation, token

    def _reaping_scopes(self):
        """返回按作用域计数的回收中映射；兼容跳过 __init__ 的测试夹具。@return 作用域计数字典。"""
        return self.__dict__.setdefault('reaping_scopes', {})

    def _begin_reap_locked(self, scope, actor, *, closing=True):
        """在持有条件锁时将进程登记到回收列表并递增其作用域计数。
        @param scope 进程所属检查点作用域，可为空。
        @param actor 待关闭的交互进程。
        @param closing 当前调用方是否立即在锁外执行关闭。
        @return 新登记的回收条目。
        """
        entry = _ReapingWorker(actor, scope, closing=closing)
        self.reaping.append(entry)
        if scope:
            scopes = self._reaping_scopes()
            scopes[scope] = scopes.get(scope, 0) + 1
        return entry

    def _complete_reap_locked(self, entry):
        """在持有条件锁时注销已收口的回收条目、递减作用域计数并唤醒等待线程。
        @param entry 已完成收口的回收条目。
        @return 无。
        """
        if entry in self.reaping:
            self.reaping.remove(entry)
            scope = getattr(entry, 'scope', None)
            if scope:
                scopes = self._reaping_scopes()
                remaining = scopes.get(scope, 0) - 1
                if remaining > 0:
                    scopes[scope] = remaining
                else:
                    scopes.pop(scope, None)
        self.condition.notify_all()

    def _close_reaping_entry(self, entry):
        """在条件锁外关闭单个待回收进程；若因 OSError 未收口则保留占位交由后台巡检重试。
        @param entry 已登记且标记 closing=True 的回收条目。
        @return 是否已完成收口并释放占位。
        """
        try:
            entry.actor.close()
        except OSError:
            # 仍存活的终端继续占用物理名额和同作用域凭据保护，交由下一次后台巡检重试关闭。
            with self.condition:
                entry.closing = False
            return False
        except Exception as error:
            with self.condition:
                self._complete_reap_locked(entry)
            logging.getLogger(__name__).warning('AGY 待回收进程关闭失败：%s', type(error).__name__)
            return True
        with self.condition:
            self._complete_reap_locked(entry)
        return True

    def _close_reaping_batch(self, entries):
        """在条件锁外关闭一批待回收进程；多项时使用受限并发避免串行叠加退出超时。
        @param entries 已登记且标记 closing=True 的回收条目列表。
        @return 无。
        """
        if not entries:
            return
        if len(entries) == 1:
            self._close_reaping_entry(entries[0])
            return
        limit = threading.Semaphore(REAP_CLOSE_CONCURRENCY)

        def run(entry):
            try:
                self._close_reaping_entry(entry)
            finally:
                limit.release()

        threads = []
        fallback = []
        for index, entry in enumerate(entries):
            limit.acquire()
            thread = threading.Thread(target=run, args=(entry,), daemon=True)
            try:
                thread.start()
                threads.append(thread)
            except RuntimeError:
                limit.release()
                fallback.extend(entries[index:])
                break
        for entry in fallback:
            self._close_reaping_entry(entry)
        for thread in threads:
            thread.join()

    def _close_actors_concurrently(self, actors):
        """在监督器关停阶段于锁外并发关闭残留进程并等待全部关闭线程退出。
        @param actors 待关闭的交互进程列表。
        @return 无。
        """
        if not actors:
            return
        if len(actors) == 1:
            actors[0].close()
            return
        limit = threading.Semaphore(REAP_CLOSE_CONCURRENCY)
        errors = []
        error_lock = threading.Lock()

        def run(actor):
            try:
                actor.close()
            except Exception as error:
                with error_lock:
                    errors.append(error)
            finally:
                limit.release()

        threads = []
        fallback = []
        for index, actor in enumerate(actors):
            limit.acquire()
            thread = threading.Thread(target=run, args=(actor,), daemon=True)
            try:
                thread.start()
                threads.append(thread)
            except RuntimeError:
                limit.release()
                fallback.extend(actors[index:])
                break
        for actor in fallback:
            try:
                actor.close()
            except Exception as error:
                with error_lock:
                    errors.append(error)
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]

    def _pop_eviction_victim(self):
        """优先驱逐未被主轮或快照读取占用的空闲进程，保留现有物理容量上限。
        @return 被驱逐空闲进程的 (scope, IdleConversation)。
        """
        # 创建影子进程时优先保留原对话。只有原进程可回收时仍须释放名额，否则单工位会互等。
        borrowed = None
        for candidate_scope in self.idle:
            if candidate_scope in self.attached:
                continue
            if candidate_scope in self.shadow_attached:
                if borrowed is None:
                    borrowed = candidate_scope
                continue
            return candidate_scope, self.idle.pop(candidate_scope)
        if borrowed is not None:
            return borrowed, self.idle.pop(borrowed)
        return self.idle.popitem(last=False)

    def _wait_for_worker_slot(self, until, cancelled, *, scope=None):
        """在持有条件锁时等待可用物理进程名额及同作用域回收完成。
        @param until 请求单调截止时间。
        @param cancelled 取消事件。
        @param scope 当前作业独占的检查点作用域，为空时仅等待全局物理名额。
        @return 无。
        """
        reaping_scopes = self._reaping_scopes()
        while ((self.running + len(self.reaping) >= self.config['max_workers']
                or (scope and scope in reaping_scopes))
               and not cancelled.is_set() and until > time.monotonic()):
            self.condition.wait(min(.25, max(0, until - time.monotonic())))
        if cancelled.is_set():
            raise InputError('request_cancelled')
        if time.monotonic() >= until:
            raise InputError('request_deadline_exceeded')

    def _execute_search(self, job, parent):
        value = job.value
        request_id = value['request_id']
        snapshot = value['credential_snapshot']
        reserved = False
        status = 'error'
        try:
            while True:
                evicted = None
                with self.condition:
                    if parent is None:
                        self._wait_for_worker_slot(job.until, job.cancelled)
                    if snapshot['credential_generation'] != self.credential_generation:
                        raise InputError('stale_credential_generation')
                    if parent is None:
                        if self.running + len(self.reaping) + len(self.idle) >= self.config['max_workers'] and self.idle:
                            victim_scope, victim = self._pop_eviction_victim()
                            evicted = self._begin_reap_locked(victim_scope, victim.actor)
                        elif self.running + len(self.reaping) >= self.config['max_workers']:
                            continue
                        else:
                            self.running += 1
                            reserved = True
                            break
                    else:
                        break
                if evicted is not None:
                    # 释放条件锁后再关闭被驱逐进程，防止慢退出阻塞全局调度。
                    self._close_reaping_entry(evicted)
            # 原工具轮等待回填时借用其许可。原轮收到续答前须等搜索归还许可。
            image = self.pool.acquire()
            try:
                with tempfile.TemporaryDirectory(prefix='search-', dir=self.root) as folder:
                    result = run_search(image, private_dir(folder), value['model'], snapshot,
                        self.config['proxy_url'], value['body']['query'], job.until, job.cancelled)
            finally:
                os.close(image)
            if job.cancelled.is_set():
                raise InputError('request_cancelled')
            self.emit('search_result', request_id, result=result)
            status = 'completed'
        except Exception as error:
            self.emit('error', request_id, code=str(error) if isinstance(error, InputError) else 'headless_search_failed')
        finally:
            with self.condition:
                self.running -= int(reserved)
                if parent:
                    parent.search_cancelled = None
                self.jobs.pop(request_id)
                job.value.clear()
                self.finished.append(request_id)
                try:
                    self.emit('job_finalized', request_id, status=status)
                finally:
                    self.condition.notify_all()

    def _find_upgrade_checkpoint(self, identity, session, history, value, chosen):
        """在最近数代及同二进制的相邻内核目录中查找受管安装留存的匹配检查点。
        @param identity 当前 [account_id, environment_id, environment_generation, api_token_id]。
        @param session 公开显式会话键。@param history 本次完整前文。
        @param value 当前私有提交。@param chosen 当前内核选择。
        @return (upgrade_db_path, saved_checkpoint) 或空。
        """
        current_gen = identity[2]
        roots = [self.sessions]
        parent = self.sessions.parent
        if parent.is_dir() and not parent.is_symlink():
            try:
                siblings = [
                    entry for entry in parent.iterdir()
                    if entry != self.sessions and SESSION_KEY.fullmatch(entry.name)
                    and not entry.is_symlink() and entry.is_dir()
                ]
                siblings.sort(key=lambda entry: entry.stat().st_mtime_ns, reverse=True)
            except OSError:
                siblings = []
            roots.extend(siblings[:4])
        for prev_gen in range(current_gen - 1, max(0, current_gen - 5), -1):
            old_origin = hashlib.sha256(
                json.dumps([*identity[:2], prev_gen, identity[3], session]).encode()
            ).hexdigest()
            for sessions_dir in roots:
                found = self._upgrade_checkpoint(
                    old_origin, history, value, chosen,
                    sessions_dir=sessions_dir, expected_generation=prev_gen,
                )
                if found is not None:
                    return found
        return None

    def _upgrade_checkpoint(self, origin, history, value, chosen, *, sessions_dir=None, expected_generation=None):
        """核验安装交接的公开会话、分叉路径和精确历史，拒绝借用不确定状态。
        @param origin 旧代的公开作用域。@param history 本次完整历史。@param value 私有提交。
        @param chosen 新内核选择。@param sessions_dir 可选旧修订会话根目录。@param expected_generation 可选来源代次。
        @return 可尝试复制的原生库和检查点，或空。
        """
        base = sessions_dir or self.sessions
        generation = (value['environment_generation'] - 1) if expected_generation is None else expected_generation
        try:
            scope = self._history_workspace(
                origin, history, sessions_dir=base, messages=value['messages_history'], model=value['model'],
            )
            folder = base / scope
            source = folder / 'upgrade.db'
            if not source.is_file() or source.resolve() != source:
                return None
            saved = read_private(folder / 'session.json')
            point = saved['restart']
            same_revision = base == self.sessions
            expected_revision = chosen[2] if same_revision else base.name
            saved_source = point.get('source_sha256')
            compatible_kernel = (
                saved['kernel'] == chosen[1] if same_revision
                else (saved.get('kernel') == BUILTIN or bool(SESSION_KEY.fullmatch(str(saved.get('kernel', '')))))
            )
            # 仅 1.5.20 历史修订可能省略 source_sha256；1.6.1 及后续版本要求来源摘要精确匹配，避免跨二进制误用旧库。
            source_compatible = (
                saved_source == interactive.SOURCE_SHA
                or (saved_source is None and interactive.SOURCE_VERSION == '1.5.20')
            )
            if (not _valid_restart(point, origin, expected_revision, generation)
                    or not source_compatible
                    or not compatible_kernel or saved['model'] != value['model']
                    or saved.keys() & {'timed_out_input', 'stop_history_key', 'uncertain_attempt', 'client_history'}):
                return None
            if saved['phase'] == 'ready':
                if (saved.get('parked_tool') or not _matches_history(saved, value, _history_key(history), history=history)
                        or (point['session'], point['step']) != (saved['session'], saved['step'])):
                    return None
            elif (saved['phase'] != 'empty' or not saved.get('parked_tool')
                    or not any('functionResponse' in part for turn in history[-1:] for part in turn.get('parts', []))):
                return None
            keys = [value['prompt_sha256'], _history_key(value['body']['contents'])]
            if value['plain_input_key']:
                keys.append('recovery-' + value['plain_input_key'])
            _guard_prompt_receipts(folder, keys)
            if scope != origin:
                _guard_prompt_receipts(base / origin, keys)
            return source, saved
        except InputError:
            raise
        except (OSError, KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _main_parked_matches(base, scope, history, last_model_index, model):
        """判断主工作区停放检查点是否按精确调用 ID 匹配当前回填，避免隔离工作区的无 ID 归一化键抢占原停放路由。
        @param base 会话根目录。@param scope 公开主工作区散列。@param history 客户端历史轮次。
        @param last_model_index 历史中末条含 functionCall 的模型轮次下标。@param model 可选目标模型名。
        @return 主工作区是否精确命中当前工具回填。
        """
        try:
            state = read_private(base / scope / 'session.json')
        except (OSError, ValueError):
            return False
        if not isinstance(state, dict):
            return False
        if model is not None and state.get('model') != model:
            return False
        parked = state.get('parked_tool')
        if not isinstance(parked, dict):
            return False
        prefix_count = parked.get('prefix_count')
        if type(prefix_count) is not int or last_model_index != prefix_count:
            return False
        prefix = history[:prefix_count]
        gemini_prefix = parked.get('gemini_prefix_key')
        prefix_ok = (
            _history_key(prefix) == parked.get('prefix_key')
            or (isinstance(gemini_prefix, str)
                and (
                    (gemini_prefix == _parked_prefix_key(prefix, messages=False)
                     and _bare_model_calls_untampered(prefix, parked.get('gemini_bare_call_turns')))
                    or gemini_prefix == _parked_prefix_key(prefix, messages=False, strip_model_call_text=False)
                ))
        )
        if not prefix_ok:
            return False
        req_ids = [
            part['functionCall'].get('id')
            for part in history[last_model_index].get('parts', ())
            if isinstance(part, dict) and isinstance(part.get('functionCall'), dict)
        ]
        parked_calls = parked.get('calls')
        if (not req_ids or not all(isinstance(item, str) and item for item in req_ids)
                or not isinstance(parked_calls, list)):
            return False
        parked_ids = [
            item.get('id')
            for item in parked_calls
            if isinstance(item, dict) and isinstance(item.get('id'), str) and item.get('id')
        ]
        return len(parked_ids) == len(parked_calls) and req_ids == parked_ids

    def _history_workspace(self, scope, history, *, sessions_dir=None, messages=True, model=None):
        """按历史前缀、精确调用 ID 与模型身份查回公开会话的隔离工作区，优先精确键与主停放精确匹配，旧无模型键回退时核对模型归属。
        @param scope 公开会话散列。@param history 客户端历史轮次。@param sessions_dir 可选会话根目录。
        @param messages 是否 Messages 历史。@param model 可选目标模型名。@return 目标工作区散列。
        """
        base = sessions_dir or self.sessions
        routes = base / scope / 'history-workspaces'
        if not routes.is_dir():
            return scope
        exact_anchors = [_history_key(history)]
        fuzzy_anchors = []
        if not messages:
            for candidate_key in (
                _parked_prefix_key(history, messages=False),
                _parked_prefix_key(history, messages=False, strip_model_call_text=False),
            ):
                if candidate_key not in fuzzy_anchors:
                    fuzzy_anchors.append(candidate_key)
        last_model_index = None
        for index in range(len(history) - 1, -1, -1):
            if history[index].get('role') == 'model':
                if any('functionCall' in part for part in history[index]['parts']):
                    last_model_index = index
                    exact_anchors.append(_history_key(history[:index + 1]))
                    if not messages:
                        for candidate_key in (
                            _parked_prefix_key(history[:index + 1], messages=False),
                            _parked_prefix_key(history[:index + 1], messages=False, strip_model_call_text=False),
                        ):
                            if candidate_key not in fuzzy_anchors:
                                fuzzy_anchors.append(candidate_key)
                break

        def resolve(keys, *, check_model):
            for key in keys:
                try:
                    entry = read_private(routes / (key + '.json'))
                    workspace = entry['scope']
                    if not isinstance(workspace, str) or not SESSION_KEY.fullmatch(workspace):
                        raise ValueError
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, KeyError, TypeError):
                    raise InputError('agy_tui_history_unverified', field='/body/contents') from None
                if check_model and model is not None:
                    # 旧版无模型路由键回退时必须核对目标工作区模型归属，防止跨模型历史摘要碰撞抢占路由。
                    try:
                        saved = read_private(base / workspace / 'session.json')
                    except FileNotFoundError:
                        saved = None
                    except (OSError, ValueError):
                        return workspace
                    if isinstance(saved, dict):
                        saved_model = saved.get('model')
                        if isinstance(saved_model, str) and saved_model != model:
                            continue
                return workspace
            return None

        if model:
            found = resolve([_digest(['model', model, key]) for key in exact_anchors], check_model=False)
            if found is not None:
                return found
        found = resolve(exact_anchors, check_model=True)
        if found is not None:
            return found
        if last_model_index is not None:
            # 进入 ID 路由或无 ID Gemini 归一化路由前统一核对一次主停放精确匹配，既保护主工作区停放又避免重复读盘。
            if self._main_parked_matches(base, scope, history, last_model_index, model):
                return scope
            # 隔离工作区停放工具轮在客户端按 schema 剥离未声明参数后会改变精确摘要；
            # 仅对携带完整非空调用 ID 的模型轮按 (前文前缀摘要, 有序 call_id/name) 查回原停放工作区，
            # Gemini 入口与停放落盘统一使用归一化前缀键，查回后仍由 _tool_results 执行完整白名单与签名校验。
            model_calls = [
                part['functionCall']
                for part in history[last_model_index].get('parts', ())
                if isinstance(part, dict) and isinstance(part.get('functionCall'), dict)
            ]
            park_id_prefixes = (
                (_history_key(history[:last_model_index]),)
                if messages
                else (
                    _parked_prefix_key(history[:last_model_index], messages=False),
                    _parked_prefix_key(history[:last_model_index], messages=False, strip_model_call_text=False),
                )
            )
            seen_id_keys = set()
            for park_id_prefix in park_id_prefixes:
                parked_id_key = _parked_id_route_key(park_id_prefix, model_calls)
                if parked_id_key is None or parked_id_key in seen_id_keys:
                    continue
                seen_id_keys.add(parked_id_key)
                if model:
                    found = resolve([_digest(['model', model, parked_id_key])], check_model=False)
                    if found is not None:
                        return found
                found = resolve([parked_id_key], check_model=True)
                if found is not None:
                    return found
        if fuzzy_anchors:
            if model:
                found = resolve([_digest(['model', model, key]) for key in fuzzy_anchors], check_model=False)
                if found is not None:
                    return found
            found = resolve(fuzzy_anchors, check_model=True)
            if found is not None:
                return found
        return scope

    def _remember_history_workspace(self, value, scope, key):
        """在公开会话下原子登记隔离工作区历史路由（按模型隔离路由键，避免不同模型同问同答或无 ID 归一化互相抢占）。
        @param value 当前作业载荷。@param scope 隔离工作区散列。@param key 历史摘要键。@return 无。
        """
        origin = value.get('history_origin')
        if origin:
            routes = private_dir(self.sessions / origin / 'history-workspaces')
            model = value.get('model')
            route_key = _digest(['model', model, key]) if isinstance(model, str) and model else key
            atomic_json(routes / (route_key + '.json'), {'scope': scope})

    def _ready_mcp_capability(self, target_scope, previous):
        """探测已就绪检查点的 MCP 工具能力状态（True/False/None），合并单轮与带历史路径的重复探测逻辑。
        @param target_scope 目标工作区散列。
        @param previous 已读取的 session.json 字典。
        @return 已冻结启用返回 True，冻结关闭返回 False，缺少证据返回 None。
        """
        inherit_mcp = previous.get('inherit_mcp')
        if type(inherit_mcp) is not bool and target_scope not in getattr(self, 'shadow_attached', ()):
            folder = self.sessions / target_scope
            workspace = previous.get('workspace')
            home = (folder / 'workspaces' / workspace if workspace else folder) / 'home'
            inherit_mcp = tui_caller_tools.session_mcp_capability(
                home, previous.get('session'), previous.get('step'), interactive.AGENT_NAME,
            )
        return inherit_mcp if type(inherit_mcp) is bool else None

    def _guard_cross_workspace_turn(self, target_scope, value, full_key, guard_keys, *, history_prefix_key=None):
        """核对跨工作区的防重回执、超时输入与崩溃遗留 active 状态，防止切分工具/无工具工作区后经增删工具声明绕过防重。
        @param target_scope 待核对的对向工作区散列。
        @param value 当前提交载荷。
        @param full_key 本轮完整入站内容摘要。
        @param guard_keys 本轮提示、完整内容及恢复防重键集合。
        @param history_prefix_key 可选历史前缀摘要；非空时同步按末轮正文与 stop_history_key 核对带历史超时状态。
        @return 无；命中防重回执、档案损坏或同文未决状态时抛出对应 InputError。
        """
        folder = self.sessions / target_scope
        _guard_prompt_receipts(folder, guard_keys)
        try:
            saved = read_private(folder / 'session.json')
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            raise InputError('agy_tui_session_uncertain') from None
        if not isinstance(saved, dict):
            raise InputError('agy_tui_session_uncertain')
        timed_out = saved.get('timed_out_input')
        if isinstance(timed_out, dict):
            timed_out_key = timed_out.get('key')
            if timed_out_key == full_key:
                raise InputError('agy_tui_session_uncertain')
            if history_prefix_key is not None:
                last_turn_key = value['plain_input_key']
                if last_turn_key is None:
                    last_turn_key = _history_key(value['body']['contents'][-1:])
                if timed_out_key == last_turn_key and saved.get('stop_history_key') in (None, history_prefix_key):
                    raise InputError('agy_tui_session_uncertain')
        if saved.get('phase') == 'active':
            # 正在执行的异文作业允许跨工作区并行（同文已由公开 scope 级在途互斥拦截）；
            # 若无在途占用，则属于崩溃遗留的未决 active 状态，匹配同文或无法区分正文时必须阻断。
            if target_scope in self.attached:
                return
            saved_prompt = saved.get('prompt_sha256')
            if (saved_prompt in guard_keys
                    or (value['plain_input_key'] is not None
                        and saved.get('plain_input_key') == value['plain_input_key'])
                    or not isinstance(saved_prompt, str)
                    or not SESSION_KEY.fullmatch(saved_prompt)):
                raise InputError('agy_tui_session_uncertain')

    def _guard_workspace_replay(self, target_scope, guard_keys):
        """核对目标工作区的在途占用、取消/未决回执及活动状态，防止跨工作区重复提交。
        @param target_scope 待核对的工作区散列。
        @param guard_keys 待核对的提示、完整内容及恢复防重键集合。
        @return 无；存在未收口占用或防重回执时抛出对应 InputError。
        """
        if target_scope in self.attached:
            raise InputError('agy_tui_session_busy')
        target_folder = self.sessions / target_scope
        _guard_prompt_receipts(target_folder, guard_keys)
        try:
            target_state = read_private(target_folder / 'session.json')
        except FileNotFoundError:
            target_state = None
        except (OSError, ValueError):
            raise InputError('agy_tui_session_uncertain') from None
        if target_state is not None:
            if (not isinstance(target_state, dict)
                    or target_state.get('phase') not in ('ready', 'empty')
                    or 'timed_out_input' in target_state
                    or 'uncertain_attempt' in target_state):
                raise InputError('agy_tui_session_uncertain')

    def _guard_parked_new_dialogue(self, scope, full_key, guard_keys):
        """核对公开会话在停放隔离期间登记的单轮防重指针，避免原停放恢复后同文重试绕过隔离工作区防重。
        @param scope 公开会话散列。
        @param full_key 本轮完整入站内容摘要。
        @param guard_keys 待核对的提示、完整内容及恢复防重键集合。
        @return 无；若前次隔离单轮仍在途、已取消、未决或异常留活则抛出对应 InputError。
        """
        guard_path = self.sessions / scope / 'parked-new-dialogue' / (full_key + '.json')
        try:
            record = read_private(guard_path)
            target_scope = record['scope']
            if not isinstance(target_scope, str) or not SESSION_KEY.fullmatch(target_scope):
                raise ValueError
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError):
            raise InputError('agy_tui_session_uncertain') from None
        self._guard_workspace_replay(target_scope, guard_keys)
        # 前次隔离单轮已安全收口（ready/已停放/无防重回执的写前空退），清理陈旧指针以便后续轮换全新工作区。
        with suppress(OSError):
            guard_path.unlink(missing_ok=True)

    @staticmethod
    def _clear_dialogue_guard(value):
        """在单轮隔离新对话确认安全收口后移除公开会话下的防重指针。
        @param value 当前作业载荷字典。
        @return 无。
        """
        guard_path = value.pop('dialogue_guard_path', None)
        if guard_path is not None:
            with suppress(OSError):
                guard_path.unlink(missing_ok=True)

    def _clear_recovered_dialogue_guard(self, value, previous, workspace_scope):
        """隔离工作区经 recoverable_tool 精确冷续恢复收口后，核对目标工作区归属并解除原首轮公开防重指针。
        @param value 当前冷续恢复作业载荷字典。@param previous 恢复前读取的检查点字典。@param workspace_scope 当前工作区散列。
        @return 无。
        """
        if not (isinstance(previous, dict) and previous.get('tool_recovery_key')):
            return
        origin = value.get('history_origin')
        guard_key = previous.get('dialogue_guard_key')
        if (not isinstance(origin, str) or not SESSION_KEY.fullmatch(origin)
                or not isinstance(guard_key, str) or not SESSION_KEY.fullmatch(guard_key)):
            return
        guard_path = self.sessions / origin / 'parked-new-dialogue' / (guard_key + '.json')
        try:
            record = read_private(guard_path)
        except (OSError, ValueError):
            return
        if isinstance(record, dict) and record.get('scope') == workspace_scope:
            with suppress(OSError):
                guard_path.unlink(missing_ok=True)

    def _shadow_candidates(self, scope, value, history):
        """按优先级列出同公开会话的潜在主工作区作用域（含精确匹配、主作用域、模型作用域及最近分叉路由）。"""
        candidates = []
        seen = set()

        def add(target):
            if isinstance(target, str) and SESSION_KEY.fullmatch(target) and target not in seen:
                seen.add(target)
                candidates.append(target)

        try:
            add(self._history_workspace(scope, history, messages=value['messages_history'], model=value['model']))
        except InputError:
            pass
        add(scope)
        add(_digest([scope, 'model', value['model']]))
        routes = self.sessions / scope / 'history-workspaces'
        if routes.is_dir() and not routes.is_symlink():
            try:
                files = [entry for entry in routes.iterdir() if entry.suffix == '.json' and not entry.is_symlink() and entry.is_file()]
                files.sort(key=lambda entry: entry.stat().st_mtime_ns, reverse=True)
            except OSError:
                files = []
            for entry in files[:16]:
                if len(candidates) >= 11:
                    break
                try:
                    data = read_private(entry)
                    add(data.get('scope'))
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
        return candidates

    def _select_shadow_fork(self, scope, value, history, auxiliary, full_key):
        """在持有条件锁时只读寻找与辅助请求对齐且空闲的主会话就绪检查点。@return (shadow_info, chosen) 或 None。"""
        shadow_attached = self.__dict__.setdefault('shadow_attached', {})
        allow_tail = auxiliary in ('away_summary', 'compaction')
        for candidate_scope in self._shadow_candidates(scope, value, history):
            if candidate_scope in self.attached or candidate_scope in shadow_attached:
                continue
            candidate_folder = self.sessions / candidate_scope
            applying_marker = candidate_folder / 'rollback' / 'applying.json'
            if applying_marker.exists() or applying_marker.is_symlink():
                # 主会话正待崩溃回滚补偿，影子入口严禁借用该工作区，直接跳过走冷降级。
                continue
            try:
                _recover_shadow_backup(candidate_folder)
                candidate = read_private(candidate_folder / 'session.json')
            except (FileNotFoundError, OSError, ValueError):
                continue
            if (not isinstance(candidate, dict) or candidate.get('phase') != 'ready'
                    or candidate.get('model') != value['model']
                    or candidate.keys() & {'parked_tool', 'timed_out_input', 'stop_history_key', 'uncertain_attempt'}
                    or candidate.get('client_history')):
                continue
            session_id = candidate.get('session')
            step = candidate.get('step')
            workspace = candidate.get('workspace')
            try:
                if not isinstance(session_id, str) or str(UUID(session_id)) != session_id:
                    continue
            except ValueError:
                continue
            if type(step) is not int or step < 0:
                continue
            if workspace is not None and (not isinstance(workspace, str) or not WORKSPACE_KEY.fullmatch(workspace)):
                continue
            source_root = (candidate_folder / 'workspaces' / workspace) if workspace else candidate_folder
            source_db = source_root / 'home' / '.gemini/antigravity-cli/conversations' / (session_id + '.db')
            try:
                if source_db.is_symlink() or not source_db.is_file() or source_db.resolve() != source_db:
                    continue
            except OSError:
                continue
            candidate_kernel = candidate.get('kernel', BUILTIN)
            try:
                if candidate_kernel == BUILTIN:
                    rev, module = self.revision, interactive
                else:
                    if not self.catalog:
                        continue
                    rev, module = candidate_kernel, self.catalog.load(candidate_kernel)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if not hasattr(module, 'Conversation'):
                continue
            inherit_mcp = candidate.get('inherit_mcp')
            if type(inherit_mcp) is not bool:
                inherit_mcp = tui_caller_tools.session_mcp_capability(
                    source_root / 'home', session_id, step, interactive.AGENT_NAME)
            if value['tool_definitions'] and inherit_mcp is False:
                continue
            # 压缩摘要故意剥离工具声明，以防模型在压缩时误调工具；复用主库时 _paths() 不挂 MCP，安全且免冷灌。
            if auxiliary != 'compaction' and type(inherit_mcp) is bool and bool(value['tool_definitions']) != inherit_mcp:
                continue
            match_kind = _shadow_history_match(candidate_folder, candidate, history, full_key, allow_tail=allow_tail)
            if match_kind is None:
                continue
            try:
                prompt_changed = self._project_pinned_system(value, candidate)
            except InputError:
                continue
            if prompt_changed:
                continue
            if value['reminder'] is not None and value['reminder_sha256'] != candidate.get('reminder_sha256'):
                continue
            if (value['policy_report'] is not None or value.get('disable_safety_filtering')) and not getattr(
                    module, 'SYSTEM_PROMPT_POLICY', False):
                continue
            if value['tool_definitions'] and not callable(getattr(module, 'tool_definitions', None)):
                continue
            # 原厂把 HOME 和工作目录写入系统词。影子轮沿用同一路径，公开检查点仍只读。
            shadow_checkpoint = {'phase': 'ready', 'session': session_id, 'step': step, 'workspace': workspace}
            if value['tool_definitions']:
                # 影子轮同步沿用主会话首轮冻结工具表，避免把热增工具写入 tools/list 破坏主会话前缀缓存。
                shadow_split = _split_frozen_tools(candidate, value['tool_definitions'])
                if shadow_split is not None and shadow_split[1]:
                    shadow_checkpoint['frozen_tools'], shadow_checkpoint['extra_tools'] = shadow_split
            if type(inherit_mcp) is bool:
                shadow_checkpoint['inherit_mcp'] = inherit_mcp
            if candidate.get('reminder_sha256') is not None:
                shadow_checkpoint['reminder_sha256'] = candidate['reminder_sha256']
            shadow_info = {
                'scope': candidate_scope,
                'folder': candidate_folder,
                'source_root': source_root,
                'source_db': source_db,
                'session': session_id,
                'step': step,
                'match': match_kind,
            }
            return shadow_info, (shadow_checkpoint, candidate_kernel, rev, module, None)
        return None

    def _prepare_cold_auxiliary(self, value, prompt, history):
        """影子克隆遇并发写入或读盘异常时，按原辅助冷灌路径重算系统提示与输入。"""
        progress = value['system_prompt_policy'].get('progress_prompt')
        subagent = value['system_prompt_policy'].get('subagent_prompt')
        progress = 'off' if progress is not None else None
        subagent = 'off' if subagent is not None else None
        self._project_system(value, progress, subagent)
        with self.condition:
            chosen = self._choose(None, value, history)
        if (value['policy_report'] is not None or value.get('disable_safety_filtering')) and not getattr(
                chosen[3], 'SYSTEM_PROMPT_POLICY', False):
            raise InputError('agy_tui_system_prompt_unsupported')
        if history and not getattr(chosen[3], 'CLIENT_HISTORY', False):
            raise InputError('agy_tui_external_history_unsupported')
        if value['tool_definitions'] and not callable(getattr(chosen[3], 'tool_definitions', None)):
            raise InputError('agy_tui_caller_tools_unsupported:/body/tools')
        value['previous_inherit_mcp'] = None
        value['history_reminder'] = ''
        value['applied_reminder'] = None
        value.pop('reminder_injected', None)
        value.pop('lazy_hint_injected', None)
        value.pop('cwd_hint_injected', None)
        value.pop('optional_hint_rollbacks', None)
        body = value['body']
        reminder_index = value['reminder_index']
        if value['reminder'] is not None:
            if (value['system_prompt_policy'].get('user_reminder_index') is not None
                    and reminder_index != len(body['contents']) - 1):
                hint = f'历史第 {reminder_index + 1} 轮的用户提醒\n' + value['reminder']
                value['history_reminder'], _ = interactive.text_turn({'contents': [{'parts': [{'text': hint}]}]})
            else:
                prompt, _ = interactive.text_turn({'contents': [{'role': 'user', 'parts': [
                    {'text': prompt + '\n\n' + value['reminder']}]}]}, contents_offset=len(body['contents']) - 1)
            value['reminder_injected'] = True
            value['applied_reminder'] = value['reminder_sha256']
        if (not value['agent_system'].strip() and value['tool_definitions']
                and tui_caller_tools.has_lazy_tools(value['tool_definitions'])):
            prompt, injected = _try_append_optional_hint(
                prompt, interactive.LAZY_TOOL_HINT, len(body['contents']) - 1,
            )
            if injected:
                value['lazy_hint_injected'] = True
        return chosen, prompt

    def _project_system(self, value, progress, subagent):
        """生成本次原生提示。@param value 已验证的提交。@param progress 冻结的进度位置。
        @param subagent 冻结的子代理位置。@return 无。
        """
        value.update(agent_system='', agent_system_sha256=None, reminder=None, reminder_sha256=None,
                     reminder_index=None, policy_report=None, effective_progress_prompt=progress,
                     effective_subagent_prompt=subagent)
        if not value['has_system_policy'] and progress is None and subagent is None:
            return
        body = value['body']
        policy = dict(value['system_prompt_policy'])
        requested = {}
        for key, mode in (('progress_prompt', progress), ('subagent_prompt', subagent)):
            requested[key] = policy.pop(key, None)
            if mode is not None:
                policy[key] = mode
        system = system_instruction(body)
        agent_system, projected, report, index = prepare_system(system, body.get('contents'), policy)
        if not system:
            report['source'] = NATIVE_DEFAULT_SOURCE
        if value.get('client_extension'):
            report['client_extension_checkpoint'] = True
        # 账号选择可能在两轮之间变化，回执同时记录所选位置和冻结后实际应用的位置。
        for key, mode in requested.items():
            if mode is not None:
                report[key] = mode
                report.setdefault(f'{key}_applied',
                                  'system' if key == 'progress_prompt' and 'user_reminder_index' in policy else 'off')
        value.update(agent_system=agent_system, policy_report=report, reminder_index=index,
                     agent_system_sha256=hashlib.sha256(agent_system.encode()).hexdigest() if agent_system else None)
        if index is not None:
            reminder = projected[index]['parts'][-1]['text']
            value.update(reminder=reminder, reminder_sha256=hashlib.sha256(reminder.encode()).hexdigest())

    def _project_pinned_system(self, value, previous):
        # 恢复会话时沿用已冻结的账号提示位置，当前设置用于独立的新会话。
        self._project_system(value, previous.get('effective_progress_prompt'), previous.get('effective_subagent_prompt'))
        return previous.get('agent_system_sha256') != value['agent_system_sha256']

    def _attach(self, previous, value, until, scope, revision, *, relayed=None):
        original = self.jobs.get(previous) if isinstance(previous, str) else None
        if original is None:
            raise InputError('agy_tui_history_unverified')
        if (original.scope != scope or original.revision != revision
                or value['api_token_id'] != original.api_token_id
                or value['credential_snapshot'] != original.value['credential_snapshot']):
            raise InputError('tool_continuation_identity')
        if value['credential_snapshot']['expires_at'] <= time.time() * 1000:
            # 原快照已过期时，原作业必须已启用受管刷新且本次携带未过期的同账号新代次。
            if not original.relay_enabled or relayed is None:
                raise InputError('invalid_access_snapshot')
        if original.following:
            raise InputError('agy_tui_session_busy')
        if relayed is not None:
            self._record_refresh(relayed)
        if original.park_requested:
            # tools_finished 仅确认暂存。接续到达时可能已经开始关进程，交由网关核对原轮的停放证明。
            raise InputError('agy_tui_tool_parking')
        if getattr(original, 'closing', False) or original.cancelled.is_set() or time.monotonic() >= original.until:
            raise InputError('agy_tui_history_cancelled')
        if any(value[key] != original.value[key] for key in ('model', 'native_model')):
            raise InputError('agy_tui_session_model_changed')
        if not original.calls or not original.receipt:
            raise InputError('gemini_pending_results_mismatch')
        key = _history_key(value['body']['contents'])
        if original.receipt[0] != key:
            raise InputError('gemini_pending_history_mismatch')
        frozen_tools = original.value.get('frozen_tools') or original.value['tool_definitions']
        if 'tools' in value['body'] or 'toolConfig' in value['body']:
            attach_delta = tui_caller_tools.monotonic_tool_delta(
                original.value['tool_definitions'], value['tool_definitions'],
            )
            if (attach_delta is None
                    or (attach_delta and (
                        not original.can_add_tools
                        or not value['messages_history']
                        or not ({item['name'] for item in attach_delta} <= tui_caller_tools.tool_reference_names(original.receipt[1]))
                        or (original.page_reader and any(item['name'] == original.page_reader for item in attach_delta))))):
                raise InputError('gemini_pending_results_mismatch')
            if (original.pending_tools is not None
                    and not tui_caller_tools.same_tool_definitions(value['tool_definitions'], original.pending_tools)):
                raise InputError('gemini_pending_results_mismatch')
            # 始终按「原活跃顺序 + 新增增量」规范化 tool_definitions，确保与 actor.tools 及落盘 active_tool_names 一致。
            value['tool_definitions'] = ([*original.value['tool_definitions'], *attach_delta]
                                         if attach_delta else original.value['tool_definitions'])
        else:
            value['tool_definitions'] = original.pending_tools or original.value['tool_definitions']
        self._project_system(value, original.value['effective_progress_prompt'],
                             original.value['effective_subagent_prompt'])
        if (any(value[key] != original.value[key] for key in ('agent_system_sha256', 'reminder_sha256'))
                or value['system_prompt_policy'].get('user_reminder_index')
                != original.value['system_prompt_policy'].get('user_reminder_index')):
            # 结果仍归属原已提交的模型轮，不能用不同指令领取原进程的结果。
            raise InputError('agy_tui_tool_system_prompt_changed')
        if frozen_tools:
            value['frozen_tools'] = frozen_tools
            frozen_set = {item['name'] for item in frozen_tools}
            extra_list = [item for item in value['tool_definitions'] if item['name'] not in frozen_set]
            if extra_list:
                value['extra_tools'] = extra_list
        value['input_prefix'] = (len(value['body']['contents']), key)
        if not value['messages_history']:
            value['gemini_input_prefix'] = _parked_prefix_key(value['body']['contents'], messages=False)
            # 沿监督器实际交付的 original.is_bare_call 递推真实裸调用下标，防止中转剥离正文后误将有正文轮记成裸调用。
            inherited_bare = list(original.value.get('gemini_bare_call_turns') or ())
            if getattr(original, 'is_bare_call', False):
                inherited_bare.append(original.value['input_prefix'][0])
            value['gemini_bare_call_turns'] = inherited_bare
        following = TurnJob(original.api_token_id, original.cancelled, value, until, scope, revision,
                            checkpoint_scope=original.checkpoint_scope, has_prior_history=True)
        self.jobs[value['request_id']] = following
        original.following = following
        self.condition.notify_all()

    def finish_tools(self, value, done):
        """核对原等待工具的回填并暂存到同一作业。@param value 认证控制输入。@param done 私有完成通知。@return 无。"""
        request_id = value['request_id']
        previous = value['previous_request_id']
        try:
            body = value['body']
            if body == {'tuiPark': True} and body['tuiPark'] is True:
                with self.condition:
                    job = self.jobs.get(previous)
                    if (not job or job.api_token_id != value['api_token_id'] or not job.parkable
                            or job.following or job.cancelled.is_set()
                            or time.monotonic() >= job.until):
                        raise InputError('tool_completion_failed')
                    # 回填可能已暂存。只有未登记跟随轮时，原生工具信箱才仍未消费它。
                    job.park_requested = True
                    self.condition.notify_all()
                self.emit('tools_finished', request_id, previous_request_id=previous)
                return
            key = _history_key(body['contents'])
            pending_media = None
            pending_tools = None
            job_until = None
            job_cancelled = None
            with self.condition:
                job = self.jobs.get(previous)
                if job is None:
                    saved = self.receipts.get(previous)
                    if not saved:
                        # 本监督器从未登记该作业，原进程已随上一次监督器退出，网关可按持久历史接续。
                        raise InputError('previous_tool_turn_missing')
                    if saved[0] != value['api_token_id']:
                        raise InputError('tool_completion_failed')
                    if saved[1] != key or time.monotonic() >= saved[2]:
                        raise InputError('agy_tui_history_unverified')
                elif job.api_token_id != value['api_token_id']:
                    raise InputError('tool_completion_failed')
                elif job.following is not None:
                    # 已登记的跟随轮独占交付权。同文控制请求可重读已有回执。
                    if not job.receipt or job.receipt[0] != key:
                        raise InputError('agy_tui_session_busy')
                elif job.park_requested:
                    # 返回已有的暂不可用信号，网关在原请求内等候 history_closed。
                    raise InputError('tool_completion_pending')
                elif getattr(job, 'closing', False) or job.cancelled.is_set() or time.monotonic() >= job.until:
                    raise InputError('agy_tui_history_cancelled')
                elif not job.calls:
                    raise InputError('agy_tui_history_unverified')
                elif value.get('gif_frames') and tui_history.has_gif(body, messages=job.value['messages_history']):
                    raise InputError('gemini_pending_history_mismatch')
                elif job.receipt:
                    if job.receipt[0] != key:
                        raise InputError('gemini_pending_results_mismatch')
                    if (('tools' in body or 'toolConfig' in body) and job.pending_tools is not None
                            and not tui_caller_tools.same_tool_definitions(interactive.tool_definitions(body), job.pending_tools)):
                        raise InputError('gemini_pending_results_mismatch')
                else:
                    count, prefix_key = job.value['input_prefix']
                    prefix = body['contents'][:count]
                    # 首轮已经核对过纯文本。续轮允许换分片和行尾，仍将原始模型及工具结果交给既有校验。
                    if prefix_key != _history_key(prefix):
                        raise InputError('gemini_pending_history_mismatch')
                    results, followup = _tool_results(
                        body, prefix, job.calls, job.model_key,
                        text_followup=job.text_followup,
                        call_arg_schemas=getattr(job, 'call_arg_schemas', None),
                        messages_history=bool(job.value.get('messages_history', True)),
                    )
                    if 'tools' in body or 'toolConfig' in body:
                        incoming_tools = interactive.tool_definitions(body)
                        delta = tui_caller_tools.monotonic_tool_delta(job.value['tool_definitions'], incoming_tools)
                        if (delta is None
                                or (delta and (
                                    not job.can_add_tools
                                    or not job.value.get('messages_history')
                                    or not ({item['name'] for item in delta} <= tui_caller_tools.tool_reference_names(results))
                                    or (job.page_reader and any(item['name'] == job.page_reader for item in delta))))):
                            raise InputError('gemini_pending_results_mismatch')
                        pending_tools = ([*job.value['tool_definitions'], *delta]
                                         if delta else job.value['tool_definitions'])
                    else:
                        pending_tools = job.value['tool_definitions']
                    ordered = [{'id': call['id'], 'name': call['name'], 'response': result}
                               for call, result in zip(job.calls, results, strict=True)]
                    if followup:
                        # 用户文字只在实际 MCP 交付时附加。原结果与完整入站历史各自保留原身份。
                        ordered[-1]['user_followup'] = followup
                    if job.value.get('messages_history') and tui_messages_history.has_tool_result_media(ordered):
                        # 含图片或 PDF 的工具回包移至条件锁外抽取渲染，失败时绝不污染原等待轮状态。
                        pending_media = ordered
                        job_until = job.until
                        job_cancelled = job.cancelled
                    else:
                        job.receipt = (key, ordered)
                        job.pending_tools = pending_tools
            if pending_media is not None:
                extracted = tui_messages_history.extract_tool_result_media(
                    pending_media,
                    until=job_until,
                    cancelled=job_cancelled,
                    contents_index=max(0, len(body['contents']) - 1),
                )
                with self.condition:
                    job = self.jobs.get(previous)
                    if job is None:
                        saved = self.receipts.get(previous)
                        if not saved:
                            raise InputError('previous_tool_turn_missing')
                        if saved[0] != value['api_token_id']:
                            raise InputError('tool_completion_failed')
                        if saved[1] != key or time.monotonic() >= saved[2]:
                            raise InputError('agy_tui_history_unverified')
                    elif job.api_token_id != value['api_token_id']:
                        raise InputError('tool_completion_failed')
                    elif job.following is not None:
                        if not job.receipt or job.receipt[0] != key:
                            raise InputError('agy_tui_session_busy')
                    elif job.park_requested:
                        raise InputError('tool_completion_pending')
                    elif getattr(job, 'closing', False) or job.cancelled.is_set() or time.monotonic() >= job.until:
                        raise InputError('agy_tui_history_cancelled')
                    elif not job.calls:
                        raise InputError('agy_tui_history_unverified')
                    elif job.receipt:
                        if job.receipt[0] != key:
                            raise InputError('gemini_pending_results_mismatch')
                    else:
                        job.receipt = (key, extracted)
                        job.pending_tools = pending_tools
            self.emit('tools_finished', request_id, previous_request_id=previous)
        except Exception as error:
            code = 'tool_completion_failed'
            if isinstance(error, InputError):
                code = str(error)
                if (':' not in code and isinstance(error.field, str)
                        and tui_rejections.STANDARD_FIELD.fullmatch(error.field)):
                    code = f'{code}:{error.field}'
            self.emit('control_error', request_id, code=code)
        finally:
            done.set()
            with self.condition:
                self.controls.pop(request_id, None)
                self.condition.notify_all()

    def _select_rollback_candidate(self, folder, public_scope, checkpoint_scope, no_tools_scope, value, history, chosen,
                                   initial_prompt_sha256, initial_history_prompt_key):
        """在 submit() 持条件锁期间只读校验单槽回滚候选，不修改磁盘；若命中防重回执则原样抛错。
        @param folder 目标检查点目录。@param public_scope 公开会话作用域。
        @param checkpoint_scope 检查点作用域。@param no_tools_scope 隔离无工具作用域。@param value 当前提交参数。
        @param history 入站前文历史。@param chosen 当前 _choose() 返回元组。
        @param initial_prompt_sha256 _choose() 前原始提示摘要。@param initial_history_prompt_key 原始历史键标记。
        @return 命中的回滚清单字典，或不满足条件时返回 None。
        """
        manifest_path = folder / 'rollback' / 'restore.json'
        if not manifest_path.exists() or manifest_path.is_symlink():
            return None
        try:
            saved = read_private(manifest_path)
            _rollback_paths_valid(folder, saved, require_backup=True)
        except (OSError, ValueError):
            return None
        cand = saved['checkpoint']
        if (cand.get('phase') != 'ready'
                or not cand.get('history_key') or cand.get('model') != value['model']):
            return None
        if (not value['tool_definitions'] and checkpoint_scope != no_tools_scope
                and self._ready_mcp_capability(checkpoint_scope, cand) is True):
            # 无工具侧路严禁借回滚覆写带工具主工作区（尤其避免破坏等待回填的有效停放检查点）。
            return None
        if cand.get('kernel', BUILTIN) != chosen[1]:
            return None
        point = cand.get('restart')
        if not isinstance(point, dict):
            return None
        origin = point.get('origin')
        if origin not in (public_scope, checkpoint_scope):
            return None
        if not _valid_restart(point, origin, chosen[2], value['environment_generation']):
            return None
        if point.get('source_sha256') != interactive.SOURCE_SHA:
            return None
        if not _matches_history(cand, value, _history_key(history), history=history):
            return None
        # 严格沿用 _choose() 规范化防重键校验，保留 cancelled/、unresolved/ 及 recovery- 拦截。
        full_key = _history_key(value['body']['contents'])
        if cand.get('history_prompt_key') is True:
            canonical_key, keys = _canonical_history_guard_keys(cand, value, history, full_key)
            value['prompt_sha256'] = canonical_key
            value['history_prompt_key'] = True
        else:
            value['prompt_sha256'] = initial_prompt_sha256
            value['history_prompt_key'] = initial_history_prompt_key
            keys = [initial_prompt_sha256, full_key]
        if value.get('plain_input_key') is not None:
            keys.append('recovery-' + value['plain_input_key'])
        _guard_prompt_receipts(folder, keys)
        return saved

    def _choose(self, scope, value, history, *, verified_history=False, side_candidate=False):
        previous = None
        required_actor = None
        skip_pinned_kernel = False
        value.pop('rollback_pending', None)
        model = value['model']
        prompt_sha256 = value.get('prompt_sha256')
        if scope:
            folder = self.sessions / scope
            applying_marker = folder / 'rollback' / 'applying.json'
            try:
                if applying_marker.exists() or applying_marker.is_symlink():
                    # 上次回滚在换库后中断：此处在条件锁内只做只读校验与检查点读取，
                    # 真正磁盘补完推迟至 _execute() 取得 attached 独占且影子/回收退出后执行。
                    pending_rollback = read_private(applying_marker)
                    _rollback_paths_valid(folder, pending_rollback, require_backup=False)
                    value['rollback_pending'] = pending_rollback
                    previous = copy.deepcopy(pending_rollback['checkpoint'])
                else:
                    if scope not in getattr(self, 'shadow_attached', ()):
                        _recover_shadow_backup(folder)
                    previous = read_private(folder / 'session.json')
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                raise InputError('agy_tui_session_uncertain') from None
            legacy_pending = previous == {'phase': 'active', 'model': model}
            if previous is not None and not legacy_pending:
                workspace = previous.get('workspace')
                if workspace is not None and (
                        not isinstance(workspace, str) or not WORKSPACE_KEY.fullmatch(workspace)):
                    raise InputError('agy_tui_session_uncertain')
                if previous.get('phase') == 'active':
                    required_actor = self.idle.get(scope)
                    if (not required_actor or not required_actor.interruption
                            or required_actor.interruption.active != previous or not required_actor.actor.alive()):
                        old_prompt = previous.get('prompt_sha256')
                        if (not verified_history or (required_actor and required_actor.actor.alive())
                                or not isinstance(old_prompt, str) or not SESSION_KEY.fullmatch(old_prompt)
                                or old_prompt == prompt_sha256 or not isinstance(previous.get('request_id'), str)):
                            prior_input = previous.get('plain_input_key')
                            has_prior_input = isinstance(prior_input, str) and SESSION_KEY.fullmatch(prior_input)
                            # 旧活动档案保存提示摘要时，沿用同一种摘要比较纯文本。
                            distinct = (prior_input != value['plain_input_key'] if has_prior_input else
                                        not previous.get('history_prompt_key') and isinstance(old_prompt, str)
                                        and SESSION_KEY.fullmatch(old_prompt) and old_prompt != prompt_sha256)
                            if value['can_fork_plain_input'] and isinstance(previous.get('request_id'), str) and distinct:
                                _guard_prompt_receipts(folder, (prompt_sha256, _history_key(value['body']['contents']),
                                                               'recovery-' + value['plain_input_key']))
                                raise InputError('agy_tui_session_uncertain',
                                                 diagnostic_code='agy_tui_distinct_text_history')
                            raise InputError('agy_tui_session_uncertain')
                        # 原作业的写入状态仍待核对，新问题只能使用独立的工作区。
                        previous = {'phase': 'empty', 'model': previous.get('model'),
                                    'kernel': previous.get('kernel', BUILTIN), 'uncertain_attempt': previous}
                        required_actor = None
                    else:
                        previous = required_actor.interruption.checkpoint
                workspace = previous.get('workspace')
                if (previous.get('phase') not in ('ready', 'empty')
                        or workspace is not None and (not isinstance(workspace, str) or not WORKSPACE_KEY.fullmatch(workspace))):
                    raise InputError('agy_tui_session_uncertain')
                parked_new_dialogue = (
                    not history and required_actor is None and 'parked_tool' in previous
                    and not previous.keys() & {'uncertain_attempt', 'timed_out_input'}
                )
                skip_pinned_kernel = parked_new_dialogue
                if previous.get('model') != model:
                    if (value['messages_history'] and not history and required_actor is None
                            and not previous.keys() & {'uncertain_attempt', 'parked_tool', 'timed_out_input'}):
                        _guard_prompt_receipts(folder, (prompt_sha256, _history_key(value['body']['contents'])))
                        if (not side_candidate or previous.get('phase') != 'ready'
                                or not self._project_pinned_system(value, previous)):
                            raise InputError('agy_tui_session_model_changed', diagnostic_code='agy_tui_new_dialogue_model')
                    elif not parked_new_dialogue:
                        raise InputError('agy_tui_session_model_changed')
            keys = [prompt_sha256]
            if previous and 'timed_out_input' in previous:
                if not value['messages_history']:
                    raise InputError('agy_tui_session_uncertain')
                # 待恢复轮先核对完整前文，再区分原样重发和字面相同的独立消息。
                keys = []
                value['history_prompt_key'] = True
            elif not verified_history and previous and previous.get('history_prompt_key') is True:
                full_key = _history_key(value['body']['contents'])
                known_history = previous.get('history_key') or previous.get('stop_history_key')
                if history and known_history and _matches_history(previous, value, _history_key(history), history=history):
                    # 仅对含新增尾轮的等价前缀锚定至检查点主历史摘要，防止剥离变体绕过取消防重；
                    # 冷回填（len(history) == len(contents)）保持原 full_key，避免破坏 tool_recovery_key 核对。
                    canonical_key, keys = _canonical_history_guard_keys(previous, value, history, full_key)
                    value['prompt_sha256'] = canonical_key
                else:
                    # 缺少当前前缀的请求仍受旧版短指令回执保护。
                    keys.append(full_key)
                    replay_key = _history_key(value['body']['contents'][-1:])
                    replay = folder / 'unresolved' / ('recovery-' + replay_key + '.json')
                    if replay.exists() or replay.is_symlink():
                        raise InputError('agy_tui_history_mismatch', field='/body/contents')
                value['history_prompt_key'] = True
            _guard_prompt_receipts(folder, keys)
            if legacy_pending:
                if scope in self.idle or scope in self._reaping_scopes():
                    raise InputError('agy_tui_session_uncertain')
                previous = self._restore_legacy(folder, model, prompt_sha256)
        try:
            kernel = self.catalog.selection()['active'] if self.catalog else BUILTIN
            if previous and not skip_pinned_kernel:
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

    def _prune_receipts(self, now):
        for request_id, (_, _, until) in list(self.receipts.items()):
            if until <= now:
                del self.receipts[request_id]
        while len(self.receipts) > TOOL_RECEIPT_LIMIT:
            self.receipts.popitem(last=False)

    def _reap(self):
        while True:
            with self.condition:
                if self.closed:
                    return
                now = time.monotonic()
                self._prune_receipts(now)
                now_ms = time.time_ns() // 1_000_000
                for scope, item in list(self.idle.items()):
                    # 正由 _execute() 接管的同作用域空闲进程跳过后台抢收，交由执行线程自行退役并隔离凭据清理。
                    if scope in self.attached:
                        continue
                    if (item.generation != self.credential_generation or not item.actor.alive()
                            or item.expires_at <= now_ms
                            or now - item.idle_since >= EXTRA_WORKER_IDLE_SECONDS):
                        self.idle.pop(scope)
                        self._begin_reap_locked(scope, item.actor, closing=False)
                # 退出实际完成前仍占物理名额和同作用域保护；仅认领尚未处于关闭中的条目，避免重复 close()。
                closing = []
                for entry in self.reaping:
                    if not getattr(entry, 'closing', False):
                        entry.closing = True
                        closing.append(entry)
            if closing:
                self._close_reaping_batch(closing)
                closing.clear()
            with self.condition:
                if not self.closed:
                    self.condition.wait(1)

    def _turn(self, folder, scoped, image, value, prompt, until, cancelled, chosen, actor, project, project_tool,
              follow, delivered, retire, projected, accept_policy, progress, diagnostic):
        previous, kernel, _, module, required_actor = chosen
        mcp_upgrade = value.get('mcp_upgrade', False)
        # 会话沿用的旧登记内核不认识阈值参数，此时按原厂默认启动。
        compact = value.get('auto_compact_override', '') if getattr(module, 'AUTO_COMPACT', False) else ''
        recovered = value.pop('recovered_ready', None)
        ready = recovered or (previous if not mcp_upgrade and previous and previous['phase'] == 'ready' else None)
        current_images = value.pop('current_images')
        has_images = bool(current_images)
        if ready and has_images and ready.get('history_key'):
            # 中断图轮可能只在原厂档案中留下相同图注。仍以此前确认的公共前缀校验接续。
            ready = {**ready, 'structured_history': True}
        native_history = value.pop('native_history', None)
        # 原检查点保留在旧目录。新建的原厂历史只写本次空白工作区。
        workspace = (recovered['workspace'] if recovered else UUID(value['request_id']).hex if mcp_upgrade or native_history is not None
                     else (previous or {}).get('workspace'))
        native_root = private_dir(private_dir(folder / 'workspaces') / workspace) if workspace else folder
        state = folder / 'session.json'
        legacy_history = value.get('client_history') is not None or bool(ready and ready.get('client_history'))
        imported = native_history is not None or legacy_history
        keep_actor = (scoped or imported or bool(ready) or bool(value['tool_definitions']) or has_images) and hasattr(module, 'Conversation')
        tracks_submission = keep_actor and getattr(module, 'TRACKS_SUBMISSION', False) is True
        may_have_submitted = not tracks_submission
        restore = (previous if recovered else ready or previous) or {
                            'phase': 'empty', 'model': value['model'], 'kernel': kernel,
                            'workspace': UUID(value['request_id']).hex}
        if required_actor:
            restore = required_actor.interruption.active
        current = value
        def restart_point(session, step):
            # 仅保存恢复坐标和契约摘要，凭据始终由新进程按当前准入重新创建；
            # 使用工具循环最新轮 current 与冻结首轮表，保证重启/停放/影子克隆均能精确还原首轮 tools/list。
            active_tools = current['tool_definitions']
            actor_frozen = getattr(actor, 'frozen_tools', None)
            frozen_tools = (actor_frozen if isinstance(actor_frozen, list) and actor_frozen
                            else current.get('frozen_tools') or active_tools)
            point = {'session': session, 'step': step, 'workspace': workspace,
                     'origin': value.get('history_origin', folder.name), 'revision': chosen[2],
                     'source_sha256': interactive.SOURCE_SHA,
                     'generation': value['environment_generation'], 'tools': _digest(frozen_tools)}
            if frozen_tools:
                point['frozen_tool_names'] = [item['name'] for item in frozen_tools]
                point['frozen_has_lazy'] = tui_caller_tools.has_lazy_tools(frozen_tools)
            if len(active_tools) > len(frozen_tools):
                point['active_tools'] = _digest(active_tools)
                point['active_tool_names'] = [item['name'] for item in active_tools]
            return point

        waiting_tools = False
        files = ExitStack()
        saved_input = recovery_input = None
        last_input_key = None

        def input_stream():
            # 检查点需要完整原文。小轮次留在有界缓冲，大轮次用随作业关闭的私有临时文件。
            return files.enter_context(tempfile.SpooledTemporaryFile(
                max_size=TURN_HISTORY_BUFFER, mode='w+', encoding='utf-8', dir=folder))

        def stage_input(turn):
            nonlocal saved_input
            contents = turn['body']['contents']
            if turn['tool_definitions'] and 'input_prefix' not in turn:
                turn['input_prefix'] = (len(contents), _history_key(contents))
            if turn['tool_definitions'] and not turn['messages_history'] and 'gemini_input_prefix' not in turn:
                turn['gemini_input_prefix'] = _parked_prefix_key(contents, messages=False)
                if 'gemini_bare_call_turns' not in turn:
                    turn['gemini_bare_call_turns'] = _bare_model_call_indices(contents)
            if scoped:
                if saved_input is None:
                    saved_input = input_stream()
                saved_input.seek(0)
                saved_input.truncate()
                saved_input.writelines(tui_history.json_parts(contents))
            del turn['body']

        def read_input(turn):
            if 'body' in turn:
                return turn['body']['contents']
            saved_input.seek(0)
            return json.load(saved_input)

        def before_write():
            nonlocal may_have_submitted
            if diagnostic is not None and recovered:
                diagnostic.facts['checkpoint_resume'] = recovered['source']
            if diagnostic is not None and 'history_seed_ms' in diagnostic.facts and value.get('history_seed_reason'):
                diagnostic.facts['history_seed_reason'] = value['history_seed_reason']
            current_images.clear()
            if last_input_key is not None:
                # 无前文的同字重发须等客户端提供新确认点，避免重复投递恢复轮。
                directory = private_dir(folder / 'unresolved')
                atomic_json(directory / ('recovery-' + last_input_key + '.json'), {'request_id': value['request_id']})
            may_have_submitted = True
            progress('prompt_write')
            accept_policy()

        if scoped:
            if (ready and ready.get('phase') == 'ready'
                    and ready.get('history_key') and not imported and not value.get('mcp_upgrade')
                    and not required_actor):
                point = ready.get('restart')
                if (isinstance(point, dict)
                        and _valid_restart(point, point.get('origin'), chosen[2], value['environment_generation'])
                        and point.get('source_sha256') == interactive.SOURCE_SHA):
                    # 在将 session.json 置为 active 与向原厂写入之前拍摄 1 槽滚动快照（失败 fail-open 降级）。
                    _save_rollback_checkpoint(folder, ready)
            if pending := value.get('uncertain_attempt'):
                marker = private_dir(folder / 'unresolved') / (pending['prompt_sha256'] + '.json')
                # 先保留原防重依据。任一步中断时，原问题都无法再从磁盘状态重新提交。
                try:
                    atomic_text(marker, json.dumps(pending), replace=False)
                except FileExistsError:
                    pass
            # 未确认的原轮进入对账状态，防止崩溃后把同一用户轮再次投给模型。
            checkpoint = {'session': ready['session'], 'step': ready['step']} if ready else {}
            active_state = {'phase': 'active', 'model': value['model'], 'kernel': kernel, **checkpoint,
                'workspace': workspace, 'request_id': value['request_id'], 'prompt_sha256': value['prompt_sha256']}
            if value['history_prompt_key']:
                active_state['history_prompt_key'] = True
            if value['plain_input_key'] is not None:
                active_state['plain_input_key'] = value['plain_input_key']
            atomic_json(state, active_state)
        def tool_projection(current):
            # 停止词可能压住正文及后续工具。只有能按原序立即展示时才开始工具块。
            if (current['tui_projection'] and current['messages_history'] and getattr(module, 'TOOL_PROJECTION', False)
                    and not current['generation_config'].get('stopSequences')):
                return {'project_tool': project_tool}
            return {}

        try:
            prior = previous or {}
            history = value.pop('prior_history')
            if scoped:
                history_prefix = prior.get('history_key')
                if history_prefix is None:
                    history_prefix = prior.get('stop_history_key')
                if history_prefix is None:
                    history_prefix = _history_key(history)
                if prior.get('parked_tool') or value.get('cold_tool_receipt'):
                    recovery_input = input_stream()
                    recovery_input.writelines(tui_history.json_parts(history))
            del history
            submitted_count = len(value['body']['contents'])
            if (not value['messages_history'] and not imported and ready
                    and submitted_count > 1 and 'gemini_bare_call_turns' not in value):
                bare_prior = recovered or prior
                if (isinstance(bare_prior.get('gemini_bare_call_turns'), list)
                        and bare_prior.get('gemini_turn_count') == submitted_count - 1):
                    # 完整历史续用已核验 ready/升级检查点时沿用权威裸调用下标，防止中转剥离前导文本后误覆写。
                    value['gemini_bare_call_turns'] = list(bare_prior['gemini_bare_call_turns'])
            plain_input = all(interactive.plain_text(part) is not None
                              for part in value['body']['contents'][-1]['parts'])
            if 'timed_out_input' in prior:
                last_input_key = _history_key(value['body']['contents'][-1:])
            value.pop('optional_hint_rollbacks', None)
            stage_input(value)
            options = {'project': project} if value['tui_projection'] and getattr(module, 'TEXT_PROJECTION', False) else {}
            if diagnostic is not None:
                options['diagnostic'] = diagnostic
            agent_system = value.pop('agent_system')
            agent_options = {'system': agent_system} if value['policy_report'] is not None else {}
            has_lazy_hint = bool(
                not agent_system.strip() and value['tool_definitions']
                and tui_caller_tools.has_lazy_tools(value['tool_definitions']))
            del agent_system
            has_reminder = bool(value['applied_reminder'] or value.get('client_extension'))
            tool_reminder = _checkpoint_reminder(value) if value['tool_definitions'] else None
            value.pop('reminder', None)
            value.pop('client_extension', None)
            tool_system_reminder = getattr(module, 'TOOL_SYSTEM_REMINDER', False) is True
            tool_output_steer = getattr(module, 'TOOL_OUTPUT_STEER', False) is True
            if keep_actor:
                if actor is None:
                    if native_history is not None:
                        agent_options['native_history'] = native_history
                    elif legacy_history:
                        agent_options['history'] = value.pop('client_history', None)
                    init_source = recovered or ready or {}
                    init_frozen = init_source.get('frozen_tools') or value.get('frozen_tools') or value['tool_definitions']
                    init_extra = init_source.get('extra_tools') or value.get('extra_tools') or ()
                    try:
                        actor = module.Conversation(image, native_root, value['credential_snapshot'], self.config['proxy_url'],
                            value['model'], ready, **agent_options,
                            **({'tools': init_frozen} if init_frozen else {}),
                            **({'extra_tools': init_extra} if init_extra else {}),
                            **({'compact': compact} if compact else {}), **self._relay_options(module))
                    except Exception:
                        if diagnostic is not None and 'pre_write_stage' not in diagnostic.facts:
                            diagnostic.facts['pre_write_stage'] = 'spawn_worker'
                        raise
                if actor is not None:
                    actor_frozen = getattr(actor, 'frozen_tools', None)
                    if isinstance(actor_frozen, list) and actor_frozen:
                        value['frozen_tools'] = list(actor_frozen)
                native_history = None
                agent_options.clear()
                if diagnostic is not None and getattr(module, 'AUTO_COMPACT', False):
                    # 复用的进程沿用启动时的阈值，待回填工具批次可能仍是改值前的进程。
                    diagnostic.facts['auto_compact_override'] = getattr(actor, 'compact', '')
                if tracks_submission:
                    options['before_write'] = before_write
                if has_images:
                    options['images'] = current_images
                if getattr(module, 'ATTACHMENT_RECOVERY', False):
                    # 热进程创建时使用的描述符已随上一轮释放，恢复只能使用本次作业的映像。
                    options['restart_image'] = image
                if value['allow_empty_suggestion'] and getattr(module, 'EMPTY_SUGGESTION', False):
                    options['allow_empty_suggestion'] = True
                answer = actor.ask(prompt, until, cancelled, **options, **tool_projection(value))
            else:
                if agent_options or value.get('disable_safety_filtering') or (value['generation_config'] and getattr(module, 'TRACKS_SUBMISSION', False)):
                    options['before_write'] = before_write
                if diagnostic is not None and getattr(module, 'AUTO_COMPACT', False):
                    diagnostic.facts['auto_compact_override'] = compact
                answer = module.run_turn(image, native_root, value['credential_snapshot'], self.config['proxy_url'],
                    value['model'], prompt, until, cancelled, ready, **agent_options, **options,
                    **({'compact': compact} if compact else {}), **self._relay_options(module))
            current_images.clear()
            step_prior = recovered or prior
            reminder_step = None
            if has_reminder:
                reminder_step = (answer.get('user_step', answer['step']) if value.get('reminder_injected')
                                 else None if imported else step_prior.get('reminder_step'))
            if value.get('lazy_hint_injected'):
                lazy_hint_step = answer.get('user_step', answer['step'])
            elif not imported and type(step_prior.get('lazy_hint_step')) is int:
                lazy_hint_step = step_prior['lazy_hint_step']
            else:
                lazy_hint_step = None
            if value.get('cwd_hint_injected'):
                cwd_hint_step = answer.get('user_step', answer['step'])
                cwd_hint_cwd = value['client_cwd']
            elif not imported and type(step_prior.get('cwd_hint_step')) is int:
                cwd_hint_step = step_prior['cwd_hint_step']
                cwd_hint_cwd = step_prior.get('cwd_hint_cwd')
            else:
                cwd_hint_step = None
                cwd_hint_cwd = None
            latest_checkpoint_step = None if imported else step_prior.get('checkpoint_step')
            if type(latest_checkpoint_step) is not int:
                latest_checkpoint_step = None

            def observe_checkpoint(step_answer):
                nonlocal latest_checkpoint_step
                compacted = step_answer.get('checkpoint_step')
                if type(compacted) is int and (latest_checkpoint_step is None or compacted > latest_checkpoint_step):
                    latest_checkpoint_step = compacted
                    if diagnostic is not None:
                        diagnostic.facts['checkpoint_step'] = compacted

            observe_checkpoint(answer)
            # 工具循环中途若退回普通 MCP 且长 tool_reminder 可能被 10KB 截断，本轮内只靠局部变量去重，
            # 不推进持久化 reminder_step，待回到 192KB 用户轮（或停放/升级恢复）自动无损补回一次。
            loop_reminder_checkpoint = None
            while answer.get('calls'):
                stops = current['generation_config'].get('stopSequences', [])
                stopped_text = ''.join(projected) + answer['text'] if stops else ''
                if any(word in stopped_text for word in stops):
                    # 原厂已经提出动作，公开停止词先于动作。关闭信箱和 PTY，绝不产生外部工具回执。
                    actor.close()
                    actor = None
                    break
                del stopped_text
                call_step = answer['step']
                effective_reminder_step = reminder_step
                if type(loop_reminder_checkpoint) is int and (
                        type(effective_reminder_step) is not int or loop_reminder_checkpoint > effective_reminder_step):
                    effective_reminder_step = loop_reminder_checkpoint
                reinject_reminder = bool(
                    tool_system_reminder and tool_reminder and has_reminder
                    and type(latest_checkpoint_step) is int
                    and (type(effective_reminder_step) is not int or latest_checkpoint_step > effective_reminder_step))
                reinject_lazy = bool(
                    tool_system_reminder and has_lazy_hint and type(latest_checkpoint_step) is int
                    and (type(lazy_hint_step) is not int or latest_checkpoint_step > lazy_hint_step))
                waiting_tools = True
                current, until, results, diagnostic = follow(answer, actor)
                waiting_tools = False
                # 仅在跟随轮独占接管原活进程后热增单调扩展的工具白名单，再展开 ToolSearch tool_reference，
                # 既避免 finish_tools 取消/停放前脏写白名单，又让展开后超 10KB 的 Schema 自动走 plan_steer 无损送达。
                hot_delta = tui_caller_tools.monotonic_tool_delta(
                    getattr(actor, 'tools', None) or [], current['tool_definitions'],
                )
                if hot_delta:
                    actor.add_tools(hot_delta)
                if current.get('messages_history') and results:
                    results = tui_caller_tools.expand_tool_references(results, getattr(actor, 'caller', None))
                # 必须读取本轮回填 `current` 带来的最新目录，缺省时沿用当前会话已生效目录或首轮目录。
                active_cwd = current.get('client_cwd') or cwd_hint_cwd or value.get('client_cwd')
                reinject_cwd = bool(
                    tool_system_reminder and active_cwd
                    and _cwd_hint_needed(active_cwd, cwd_hint_step, cwd_hint_cwd, latest_checkpoint_step))
                reminder_delivery_target = None
                if results and (reinject_reminder or reinject_lazy or reinject_cwd):
                    compact_blocks = []
                    # 将紧凑的目录/file:// 纠偏与懒加载指引放入 system_reminder，长规则单独放入 tool_reminder，
                    # 由 CallerTools 优先经 steer 无损送达；写前降级回普通 MCP 时保证紧凑提示与用户插话稳居头部安全窗。
                    if reinject_cwd:
                        compact_blocks.append(f'<system-reminder>\n{interactive.client_cwd_hint(active_cwd)}\n</system-reminder>')
                    if reinject_lazy:
                        compact_blocks.append(f'<system-reminder>\n{interactive.LAZY_TOOL_HINT.strip()}\n</system-reminder>')
                    extra = {}
                    merged_followup = False
                    if tool_output_steer:
                        if compact_blocks:
                            extra['system_reminder'] = '\n\n'.join(compact_blocks)
                        if reinject_reminder:
                            extra['tool_reminder'] = tool_reminder
                    else:
                        # 兼容仅支持 TOOL_SYSTEM_REMINDER 的旧版钉选内核：同时存在 user_followup 与长规则时，
                        # 按 紧凑提示 → 带来源用户插话 → 长规则 合入 system_reminder 并移除原 user_followup，防被 10KB 截断。
                        followup_text = results[-1].get('user_followup') if reinject_reminder else None
                        if followup_text:
                            compact_blocks.append('[工具结果之后的用户消息]\n' + followup_text)
                            merged_followup = True
                        if reinject_reminder:
                            compact_blocks.append(tool_reminder)
                        if compact_blocks:
                            extra['system_reminder'] = '\n\n'.join(compact_blocks)
                    # 工具循环中途触发原厂远程压缩或目录变更时，借紧随其后的工具回包补注一次，
                    # 避免剩余工具步缺失或使用旧目录，同时不改写公开历史与前缀缓存。
                    updated_last = {k: v for k, v in results[-1].items()
                                    if not (merged_followup and k == 'user_followup')}
                    updated_last.update(extra)
                    reminder_delivery_target = updated_last
                    results = [*results[:-1], updated_last]

                def delivered_with_reminders():
                    nonlocal reminder_step, loop_reminder_checkpoint, lazy_hint_step, cwd_hint_step, cwd_hint_cwd
                    delivered()
                    if reinject_reminder and reminder_delivery_target is not None:
                        # 仅当长规则本身经 steer 无损送达或普通 MCP 回包内未被 10KB 截断时才推进持久化 reminder_step；
                        # 部分 steer 场景下若长规则被隔离留在 MCP 且遭截断，仍仅更新轮内去重位点，下轮 192KB 补回。
                        reminder_steered = (
                            actor.last_delivery_reminder_steered
                            if hasattr(actor, 'last_delivery_reminder_steered')
                            else getattr(actor, 'last_delivery_steered', False)
                        )
                        if (reminder_steered
                                or tui_caller_tools.reminder_fits_mcp_without_truncation(reminder_delivery_target)):
                            reminder_step = max(call_step, latest_checkpoint_step)
                            loop_reminder_checkpoint = None
                        else:
                            loop_reminder_checkpoint = latest_checkpoint_step
                    if reinject_lazy:
                        lazy_hint_step = max(call_step, latest_checkpoint_step)
                    if reinject_cwd:
                        cwd_hint_step = (max(call_step, latest_checkpoint_step)
                                         if type(latest_checkpoint_step) is int else call_step)
                        cwd_hint_cwd = active_cwd

                try:
                    stage_input(current)
                    current.pop('agent_system', None)
                    current.pop('reminder', None)
                    current.pop('client_extension', None)
                    options = tool_projection(current)
                    if diagnostic is not None:
                        options['diagnostic'] = diagnostic
                    answer = actor.resume_tools(results, until, cancelled,
                                                project=project if current['tui_projection'] else None,
                                                on_delivered=delivered_with_reminders, **options)
                    del results
                    observe_checkpoint(answer)
                except Exception:
                    retire('cancelled' if cancelled.is_set() else 'error')
                    raise
            text = ''.join(projected) + answer['text']
            stops = current['generation_config'].get('stopSequences', [])
            hits = [(start + len(word), index, start) for index, word in enumerate(stops) if (start := text.find(word)) >= 0]
            if not cancelled.is_set() and not hits and not text.strip() and not answer.get('empty_suggestion'):
                if current.get('allow_empty_suggestion'):
                    answer['empty_suggestion'] = True
                else:
                    # 原厂若仅输出空白正文且无合法空建议终态，网关会判为响应提前结束 502；
                    # 在写 ready 检查点前按 unverified_empty_output 失败收口并关闭进程，
                    # 使热续与冷恢复工具轮统一签发 tool_history_ready 恢复证明，避免回执锁死在 failed(409)。
                    raise InputError('agy_tui_unverified_answer', diagnostic_code='unverified_empty_output')
            if scoped and not cancelled.is_set():
                contents = read_input(current)
                last = {'role':'model', 'parts':[{'text':text[:min(hits)[2]] if hits else text}]}
                # 热续轮已按相同摘要核对原前缀，首轮只需保留原长度来定位增量。
                # 历史段先落盘。小检查点原子引用完整数据，磁盘 I/O 不占据其他会话的调度锁。
                public = _save_visible_history(folder, previous, contents[:submitted_count], contents, last)
                checkpoint = {'model':value['model'], 'kernel':kernel, 'visible_history':public,
                              'agent_system_sha256':value['agent_system_sha256'], 'reminder_sha256':value['applied_reminder'],
                              'effective_progress_prompt': value['effective_progress_prompt'],
                              'effective_subagent_prompt': value['effective_subagent_prompt']}
                if value['history_prompt_key']:
                    checkpoint['history_prompt_key'] = True
                if hits:
                    if actor:
                        actor.close()
                        actor = None
                    checkpoint.update(phase='empty', workspace=uuid4().hex, stop_history_key=public['key'])
                else:
                    checkpoint.update(phase='ready', session=answer['session'], step=answer['step'], workspace=workspace,
                        structured_history=bool(imported or interactive.editor_prompt(prompt) != prompt or has_images
                                                or current is not value or has_reminder or mcp_upgrade
                                                or value.get('lazy_hint_injected') or value.get('cwd_hint_injected')
                                                or ready and ready.get('structured_history')), history_key=public['key'])
                    if not current['messages_history']:
                        # 与 _save_visible_history 共用增量/全量边界：增量 [Q] 延续前序归一化前缀与真实裸调用下标；
                        # 优先采用热续/停放继承的权威裸调用索引，缺少前序轮次偏移证据时 fail-closed 不写宽松键。
                        prior = previous or {}
                        full_segment = [*contents, last]
                        segment_bare = (
                            list(current['gemini_bare_call_turns'])
                            if isinstance(current.get('gemini_bare_call_turns'), list)
                            else _bare_model_call_indices(full_segment)
                        )
                        if submitted_count == 1:
                            prior_norm = (prior.get('gemini_history_key')
                                          or prior.get('history_key')
                                          or prior.get('stop_history_key')
                                          or '')
                            gemini_key = _parked_prefix_key(full_segment, messages=False, seed=prior_norm)
                            prior_count = prior.get('gemini_turn_count')
                            prior_bare = prior.get('gemini_bare_call_turns')
                            if type(prior_count) is int and prior_count >= 0 and isinstance(prior_bare, list):
                                bare_turns = [
                                    *prior_bare,
                                    *(prior_count + i for i in segment_bare),
                                ]
                                turn_count = prior_count + len(full_segment)
                            elif not prior_norm:
                                bare_turns = segment_bare
                                turn_count = len(full_segment)
                            else:
                                bare_turns = None
                                turn_count = None
                        else:
                            gemini_key = _parked_prefix_key(full_segment, messages=False)
                            bare_turns = segment_bare
                            turn_count = len(full_segment)
                        if type(turn_count) is int:
                            checkpoint['gemini_turn_count'] = turn_count
                        if bare_turns is not None:
                            # 空列表 [] 显式表示“已核验无裸调用”，与旧检查点缺失字段（None）严格区分；
                            # 即使本轮提交本身已归一化（gemini_key == public['key']），仍须写入
                            # gemini_history_key，保证后续恢复非裸工具轮正文或带回 ID 时继续复用检查点。
                            checkpoint['gemini_bare_call_turns'] = bare_turns
                            checkpoint['gemini_history_key'] = gemini_key
                        if alternate := _astrbot_history_key(contents, last):
                            checkpoint.update(astrbot_history_key=alternate, structured_history=True)
                    if not legacy_history:
                        checkpoint['restart'] = restart_point(answer['session'], answer['step'])
                    if has_reminder and type(reminder_step) is int:
                        checkpoint['reminder_step'] = reminder_step
                    if type(lazy_hint_step) is int:
                        checkpoint['lazy_hint_step'] = lazy_hint_step
                    if type(cwd_hint_step) is int and isinstance(cwd_hint_cwd, str):
                        checkpoint['cwd_hint_step'] = cwd_hint_step
                        checkpoint['cwd_hint_cwd'] = cwd_hint_cwd
                    if type(latest_checkpoint_step) is int:
                        checkpoint['checkpoint_step'] = latest_checkpoint_step
                    capability = value['previous_inherit_mcp'] if ready else None
                    if capability is None:
                        capability = getattr(actor, 'inherit_mcp', None)
                    if capability is None and not ready and hasattr(actor, 'caller'):
                        # 旧版适配器在新会话创建时也由固定 caller 决定 Agent 继承选项。
                        capability = actor.caller is not None
                    if type(capability) is bool:
                        checkpoint['inherit_mcp'] = capability
                    if legacy_history:
                        checkpoint['client_history'] = actor.history.digest()
            with self.condition:
                if scoped:
                    if cancelled.is_set():
                        if current is not value:
                            raise InputError('request_cancelled')
                        self._record_cancelled(folder, value, ready)
                        atomic_json(state, restore)
                    else:
                        atomic_json(state, checkpoint)
                        if ready is None or checkpoint.get('workspace') != ready.get('workspace'):
                            # 切换至新工作区并确认 ready 后，清理指向旧工作区的过期回滚快照。
                            _clear_rollback_backup(folder)
                        self._remember_history_workspace(value, folder.name, public['key'])
                        if 'astrbot_history_key' in checkpoint:
                            self._remember_history_workspace(value, folder.name, checkpoint['astrbot_history_key'])
                        if ('gemini_history_key' in checkpoint
                                and checkpoint['gemini_history_key'] != public['key']):
                            self._remember_history_workspace(value, folder.name, checkpoint['gemini_history_key'])
                        self._clear_dialogue_guard(value)
                        self._clear_recovered_dialogue_guard(value, previous, folder.name)
                self.jobs[current['request_id']].cancellable = False
        except ParkToolTurn as parked:
            batch = getattr(getattr(actor, 'caller', None), 'batch', None)
            actor.close()
            resume = {}
            if (not legacy_history and getattr(actor, 'after_planner', None) == call_step
                    and getattr(actor, 'resume', None) and isinstance(batch, dict)
                    and batch.get('session') == actor.resume and batch.get('step') == call_step
                    and batch.get('results') is None and batch.get('planner_sha256')
                    and batch.get('calls') == parked.args[0]['calls']):
                resume['restart'] = {**restart_point(actor.resume, call_step), 'planner_sha256': batch['planner_sha256']}
            # 只有进程和信箱真正退出后才确认停放。入站前缀和调用身份足以验证日后的原批次。
            parked_state = {'phase': 'empty', 'model': value['model'], 'kernel': kernel,
                'workspace': workspace if resume else uuid4().hex, 'parked_tool': parked.args[0], **resume,
                'agent_system_sha256': value['agent_system_sha256'], 'reminder_sha256': value['applied_reminder'],
                'effective_progress_prompt': value['effective_progress_prompt'],
                'effective_subagent_prompt': value['effective_subagent_prompt'],
                **({'history_prompt_key': True} if value['history_prompt_key'] else {})}
            if has_reminder and type(reminder_step) is int:
                parked_state['reminder_step'] = reminder_step
            if type(lazy_hint_step) is int:
                parked_state['lazy_hint_step'] = lazy_hint_step
            if type(cwd_hint_step) is int and isinstance(cwd_hint_cwd, str):
                parked_state['cwd_hint_step'] = cwd_hint_step
                parked_state['cwd_hint_cwd'] = cwd_hint_cwd
            if type(latest_checkpoint_step) is int:
                parked_state['checkpoint_step'] = latest_checkpoint_step
            atomic_json(state, parked_state)
            for route_key in parked.args[1:]:
                if route_key:
                    self._remember_history_workspace(value, folder.name, route_key)
            with self.condition:
                self._clear_dialogue_guard(value)
                self._clear_recovered_dialogue_guard(value, previous, folder.name)
            raise
        except Exception as error:
            if (scoped and ready and current is value and not waiting_tools and may_have_submitted and cancelled.is_set()
                    and isinstance(error, InputError) and str(error) == 'request_cancelled'
                    and getattr(actor, 'interrupted_step', None) is not None and actor.resume == ready['session']):
                try:
                    self._record_cancelled(folder, value, ready)
                except Exception:
                    actor.close()
                    raise
                return None, actor, InterruptedConversation(active_state, ready)
            if actor:
                try:
                    actor.close()
                except OSError:
                    # 影子抛错时外层拿不到 actor。把仍可能写库的进程交给原回收线程重试。
                    if not scoped and ready:
                        with self.condition:
                            self._begin_reap_locked(folder.name, actor, closing=False)
                            self.condition.notify_all()
                    raise
            deadline_exceeded = isinstance(error, InputError) and str(error) == 'request_deadline_exceeded'
            timeout_cancelled = (value.get('first_output_timeout') is True and cancelled.is_set()
                                 and isinstance(error, InputError) and str(error) == 'request_cancelled')
            text_timeout = (scoped and ready and actor and not waiting_tools and current is value
                            and (deadline_exceeded or timeout_cancelled)
                            and value['messages_history'] and 'history_key' in ready
                            and diagnostic is not None and 'prompt_written_ms' in diagnostic.facts
                            and not diagnostic.facts.keys() & {'cli_input_ms', 'native_model_step_ms', 'native_output_ms',
                                                               'provider_http_status', 'error_code'}
                            and plain_input
                            and interactive.checkpoint_unchanged(actor.home, ready['session'], ready['step'], value['model']))
            empty_timeout = (scoped and not ready and not imported and actor and not waiting_tools and current is value
                             and (deadline_exceeded or timeout_cancelled)
                             and diagnostic is not None and 'prompt_written_ms' in diagnostic.facts
                             and not diagnostic.facts.keys() & {'cli_input_ms', 'native_model_step_ms', 'native_output_ms',
                                                                'provider_http_status', 'error_code'}
                             and interactive.session_unstarted(actor.home))
            parked_timeout = (scoped and previous and previous.get('parked_tool') and actor
                              and not actor.alive() and not waiting_tools and current is value
                              and (deadline_exceeded or timeout_cancelled))
            closed_tool_cancel = (actor and not actor.alive() and current is value and value['tool_definitions']
                                  and cancelled.is_set() and not timeout_cancelled
                                  and isinstance(error, InputError) and str(error) == 'request_cancelled')
            recoverable_tool = (actor and not actor.alive() and not waiting_tools
                                and (current.get('tool_results_delivered')
                                     or current['messages_history'] and current is value and value.get('cold_tool_receipt'))
                                and not isinstance(error, interactive.ModelInputError))
            # 1.5.20 写下本轮取消错误后，冷启动仍可能重投原轮。输入可能已写入时保留 active 待核对。
            if not may_have_submitted:
                if scoped:
                    with self.condition:
                        if not self.closed:
                            # 网关首输出超时的取消不是用户放弃，本轮也从未写入原厂，同文重试应正常执行。
                            if cancelled.is_set() and not timeout_cancelled:
                                self._record_cancelled(folder, value, ready)
                            else:
                                self._clear_dialogue_guard(value)
                            atomic_json(state, restore)
                if required_actor and isinstance(error, InputError) and str(error) == 'agy_tui_process_ended':
                    raise BeforeSendRejected(InputError('agy_tui_session_uncertain')) from None
                raise BeforeSendRejected(error) from error
            elif empty_timeout:
                # 首轮空会话虽已写入 PTY，但原厂未摄入输入且磁盘无任何对话/库文件；
                # 进程已关闭，安全恢复为空会话避免残留 phase=active 导致后续重试永久 409。
                with self.condition:
                    if not self.closed:
                        atomic_json(state, restore)
                        self._clear_dialogue_guard(value)
            elif (current is not value and not waiting_tools
                    and not current.get('tool_results_delivered')
                    and isinstance(error, tui_history.AttachmentTooLarge)):
                # 热工具轮忙态挂图在工具结果交付前因原厂拒挂超限媒体而终止，原进程已物理关闭；
                # 检查点回落至本批前的已确认前缀（不写入超限工具结果与 unresolved），
                # 并签发 BeforeSendRejected 交网关退役旧源并归还回执资格，允许客户端缩小附件后沿历史接续重提。
                if scoped:
                    prior = previous or {}
                    has_pinned_prior = bool(
                        previous
                        and (previous.get('phase') == 'ready'
                             or 'stop_history_key' in previous
                             or previous.get('parked_tool'))
                    )
                    prompt_state = value if mcp_upgrade or not has_pinned_prior else prior
                    checkpoint = {'phase': 'empty', 'model': value['model'], 'kernel': kernel,
                        'workspace': UUID(value['request_id']).hex, 'stop_history_key': history_prefix,
                        'visible_history': prior.get('visible_history'),
                        'agent_system_sha256': prompt_state.get('agent_system_sha256'),
                        'effective_progress_prompt': prompt_state.get('effective_progress_prompt'),
                        'effective_subagent_prompt': prompt_state.get('effective_subagent_prompt'),
                        'reminder_sha256': prior.get('reminder_sha256')}
                    if value['history_prompt_key']:
                        checkpoint['history_prompt_key'] = True
                    with self.condition:
                        if not self.closed:
                            self._clear_dialogue_guard(value)
                            atomic_json(state, checkpoint)
                raise BeforeSendRejected(error) from error
            elif (scoped and (closed_tool_cancel or recoverable_tool
                    or not waiting_tools and (not ready or 'history_key' in ready)
                    and (text_timeout or parked_timeout or current is not value or not cancelled.is_set()))):
                # 原进程已经停止。先封存可能提交的原问题，再从此前确认的公开前文为新问题另建工作区。
                prior = previous or {}
                prefix = history_prefix
                visible = prior.get('visible_history')
                if current is not value:
                    # 跟随轮已核对原工具和结果。首输出超时后，这段仍可供下一条独立问题只读导入。
                    contents = read_input(current)
                    visible = _save_visible_history(folder, previous, contents[:submitted_count], contents, None)
                    prefix = visible['key']
                elif parked_timeout or recoverable_tool:
                    # 冷导入已在进入作业前核对了工具及结果，关闭后可以保存这段已知历史。
                    recovery_input.seek(0)
                    history = json.load(recovery_input)
                    visible = _save_visible_history(folder, None, history, history, None)
                    prefix = visible['key']
                if closed_tool_cancel:
                    self._record_cancelled(folder, value, ready)
                unresolved = private_dir(folder / 'unresolved') / (value['prompt_sha256'] + '.json')
                atomic_json(unresolved, {'request_id': value['request_id']})
                # 只有已冻结的先前检查点（ready / stop_history_key / parked_tool）才携带系统词身份；
                # 首轮写前取消或空超时写回的裸 phase='empty' restore 不含系统词摘要，此时必须沿用本轮 value。
                has_pinned_prior = bool(
                    previous
                    and (previous.get('phase') == 'ready'
                         or 'stop_history_key' in previous
                         or previous.get('parked_tool'))
                )
                prompt_state = value if mcp_upgrade or not has_pinned_prior else prior
                checkpoint = {'phase': 'empty', 'model': value['model'], 'kernel': kernel,
                    'workspace': UUID(value['request_id']).hex, 'stop_history_key': prefix,
                    'visible_history': visible,
                    'agent_system_sha256': prompt_state.get('agent_system_sha256'),
                    'effective_progress_prompt': prompt_state.get('effective_progress_prompt'),
                    'effective_subagent_prompt': prompt_state.get('effective_subagent_prompt'),
                    'reminder_sha256': prior.get('reminder_sha256')}
                if value['history_prompt_key']:
                    checkpoint['history_prompt_key'] = True
                if text_timeout:
                    original_input = read_input(value)[-1:]
                    checkpoint['timed_out_input'] = _save_visible_history(folder, None, original_input, original_input, None)
                    checkpoint['history_prompt_key'] = True
                    # 旧适配器以已确认前缀拼接正文查防重，保留对应的完整身份。
                    full_key = _history_key(original_input, prefix)
                    if full_key != value['prompt_sha256']:
                        atomic_json(unresolved.with_name(full_key + '.json'), {'request_id': value['request_id']})
                if recoverable_tool:
                    checkpoint['tool_recovery_key'] = prefix
                    guard_key = (
                        value['dialogue_guard_path'].stem
                        if value.get('dialogue_guard_path') is not None
                        else prior.get('dialogue_guard_key')
                    )
                    if isinstance(guard_key, str) and SESSION_KEY.fullmatch(guard_key):
                        # 记住原隔离单轮防重键，待后续冷续精准恢复收口后解除公开指针，避免永久 409。
                        checkpoint['dialogue_guard_key'] = guard_key
                atomic_json(state, checkpoint)
                if parked_timeout or recoverable_tool:
                    self._remember_history_workspace(value, folder.name, prefix)
                if recoverable_tool:
                    current['tool_history_ready'] = True
            raise
        finally:
            current_images.clear()
            native_history = None
            files.close()
        return answer, actor, None

    def _record_cancelled(self, folder, value, ready):
        receipt = private_dir(folder / 'cancelled') / (value['prompt_sha256'] + '.json')
        checkpoint = {'session': ready['session'], 'after_step': ready['step']} if ready else {}
        atomic_json(receipt, {'request_id': value['request_id'], **checkpoint})

    def _response(self, value, revision, session, worker_id, text, usage=None, *, output_tokens=None, calls=(),
                  empty_suggestion=False):
        parts = ([{'text': text}] if text else []) + [{'functionCall': call} for call in calls]
        frame = {}
        if parts or empty_suggestion:
            candidate = {'index': 0, 'content': {'role': 'model', 'parts': parts}}
            if empty_suggestion:
                # 没有正文时，仍交付已核对的模型结束原因和实际用量。
                candidate['finishReason'] = 'STOP'
            frame['candidates'] = [candidate]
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

    def _execute(self, value, prompt, until, scope, cancelled, chosen):
        request_id = value['request_id']
        initial_value = value
        revision = chosen[2]
        generation = value['credential_snapshot']['credential_generation']
        expires_at = value['credential_snapshot']['expires_at']
        active = False
        entered_turn = False
        actor = None
        status = 'error'
        local_rejection = None
        failure_event = None
        interruption = None
        required_actor = chosen[4]
        observed = {}
        projected = []
        original = self.jobs[request_id]
        retiring = None
        diagnostic = interactive.AttemptDiagnostics() if getattr(chosen[3], 'ATTEMPT_DIAGNOSTICS', False) else None
        retiring_diagnostic = None
        parked_proof = None
        mcp_upgrade = value.get('mcp_upgrade', False)
        shadow = value.pop('shadow_fork', None)
        shadow_scope = shadow['scope'] if shadow else None
        shadow_folder = None

        def accept_policy(*, continuation=False):
            applied = {}
            if value['policy_report'] is not None:
                applied['system_prompt_policy'] = value['policy_report']
            if value.get('disable_safety_filtering'):
                # 此账号开关源自 V1。交互 CLI 使用原厂过滤，保留实际处理方式供网关诊断。
                applied['parameter_policy'] = [{'field': 'disable_safety_filtering', 'policy': 'native_default'}]
                if value['requested_safety_settings']:
                    applied['parameter_policy'].append(tui_rejections.safety_policy(value['requested_safety_settings']))
            config = value['generation_config']
            if config.get('stopSequences'):
                applied.setdefault('parameter_policy', []).append({'field':'generationConfig.stopSequences','policy':'gateway_visible_text'})
            for key in ('temperature', 'topP', 'topK', 'maxOutputTokens'):
                if key in config:
                    applied.setdefault('parameter_policy', []).append({'field':'generationConfig.' + key, 'policy':'native_default'})
            if value.get('tool_compatibility_notes'):
                applied.setdefault('parameter_policy', []).extend(value['tool_compatibility_notes'])
            if applied or continuation:
                self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                          event={'type': 'request_accepted', **observed, **applied})

        def report_capture():
            # 网关已有脱敏入口旁路。独立确认其保存目录，避免出站能力影响入站记录。
            self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                      event={'type': 'capture_status', 'capture_status': self._capture_status(value['capture_enabled'])})

        def progress(stage):
            self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                      event={'type': stage})

        def terminal_event(kind, target, **fields):
            try:
                self.emit(kind, target, adapter_revision=revision, **fields)
            except (OSError, RuntimeError) as error:
                # 回执暂存失败时仍须完成本地账本和物理名额交接。
                logging.getLogger(__name__).warning('AGY 作业终态输出失败：%s %s', kind, type(error).__name__)

        def job_finalized(target, result, evidence, **proof):
            if evidence is not None and evidence.facts:
                proof.update(credential_generation=generation, tui_diagnostic=evidence.facts)
            terminal_event('job_finalized', target, status=result, **proof)

        def retire(result):
            nonlocal retiring, retiring_diagnostic
            if retiring is None:
                return
            with self.condition:
                old_id = retiring.value['request_id']
                self.jobs.pop(old_id)
                self.finished.append(old_id)
                if result == 'completed':
                    self.receipts[old_id] = (retiring.api_token_id, retiring.receipt[0], retiring.until)
                    self._prune_receipts(time.monotonic())
                retiring.receipt = None
                retiring.calls = None
                retiring.following = None
                retiring = None
                self.condition.notify_all()
                terminal_event('native_event', old_id, credential_generation=generation,
                               event={'type': 'tool_turn_finalized', 'status': result, **observed})
                job_finalized(old_id, result, retiring_diagnostic)
                retiring_diagnostic = None

        def follow(answer, actor):
            nonlocal original, retiring, request_id, value, diagnostic, retiring_diagnostic
            self._record_safety_policy(value)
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
                model_parts = ([{'text': full_text}] if full_text else []) + [{'functionCall': c} for c in calls]
                model_turn = [{'role': 'model', 'parts': model_parts}]
                original.model_key = _history_key(model_turn)
                original.is_bare_call = not full_text.strip()
                original.calls = calls
                original.call_arg_schemas = _extract_call_arg_schemas(value['tool_definitions'], calls)
                original.can_add_tools = getattr(actor, 'can_add_tools', False) is True
                reader = getattr(actor, 'page_reader', None)
                original.page_reader = reader if isinstance(reader, str) else None
                names = {call['name'] for call in calls}
                park_when_offered = bool(scope and value['messages_history'] and (
                    names == {'SubagentHandback'} or ({'Agent', 'WebFetch'} & names) and 'WebSearch' not in names
                    and self.running >= self.config['max_workers']))
                # 客户端工具已交付后，网关可以按需停放原生作业（Gemini 与 Messages 同等生效）。原生搜索仍需留在原进程。
                original.parkable = bool(scope and 'WebSearch' not in names)
                prefix_count, prefix_key = value['input_prefix']
                park_key = _history_key(model_turn, prefix_key) if original.parkable else None
                gemini_park_key = (
                    _parked_prefix_key(model_turn, messages=False, seed=value['gemini_input_prefix'])
                    if original.parkable and not value['messages_history'] and value.get('gemini_input_prefix')
                    else None
                )
                park_id_prefix = (
                    value['gemini_input_prefix']
                    if not value['messages_history'] and value.get('gemini_input_prefix')
                    else prefix_key
                )
                park_id_key = _parked_id_route_key(park_id_prefix, calls) if original.parkable else None
                del model_parts, model_turn, full_text
                original.text_followup = getattr(chosen[3], 'TOOL_TEXT_FOLLOWUP', False) is True
                # 有会话作用域的轮次（含不可停放的 WebSearch）在受管刷新启用时跟随网关最新快照延续热等截止与热续轮，
                # 避免长会话跨启动代次到期点后发出 WebSearch 导致 tool_wait_expires_at_ms 退回已过期原快照；
                # 匿名无会话轮仍受原快照到期约束，不可停放轮次的热等槽位仍受 MCP_HOT_WAIT_SECONDS 上限保护。
                original.relay_enabled = bool(scope and self._relay_options(chosen[3]))
                refresh = self.refresh_snapshot if original.relay_enabled else None
                valid_until = max(expires_at, refresh['expires_at']) if refresh else expires_at
                now_ms = time.time_ns() // 1_000_000
                cap_ms = now_ms + TOOL_WAIT_SECONDS * 1000
                expires = min(valid_until, cap_ms)
                now_mono = time.monotonic()
                original.wait_cap = now_mono + TOOL_WAIT_SECONDS
                original.until = now_mono + max(0, (expires - now_ms) / 1000)
                # 热等待上界独立受 MCP_HOT_WAIT_SECONDS 约束；纯 StructuredOutput 且可停放时缩为 30s 提前释放子代理进程。
                # original.until/wait_cap 与停放 TTL 保持原 1 小时口径，超 30s 后仍可按停放检查点冷恢复。
                hot_wait = (min(MCP_HOT_WAIT_SECONDS, STRUCTURED_OUTPUT_HOT_WAIT_SECONDS)
                            if original.parkable and names == {'StructuredOutput'}
                            else MCP_HOT_WAIT_SECONDS)
                hot_until = now_mono + hot_wait
                self._response(value, revision, session, worker, answer['text'], answer['usage'],
                               output_tokens=answer.get('output_tokens'), calls=calls)
                self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                    event={'type': 'completed', 'native_tool_pending': True, 'native_tui_tool_wait': True,
                           'native_tui_tool_parkable': park_when_offered,
                           'native_tui_tool_can_park': original.parkable,
                           'native_tui_tool_text_followup': original.text_followup,
                           'native_tui_tool_client_args': True,
                           'native_tui_tool_arg_schemas': original.call_arg_schemas,
                           'native_tui_tool_bash_cd_strip': True,
                           # 与 original.relay_enabled 保持同口径，仅向有会话作用域且启用受管刷新的工具轮声明该能力。
                           **({'native_tui_credential_relay': True} if original.relay_enabled else {}),
                           'tool_wait_expires_at_ms': expires, 'cli_model': value['model'], **observed})
                # 已交付的助手正文只通过摘要参与回填。原调用参数仍由搜索和停放证明使用。
                answer.clear()
                projected.clear()
                while ((original.following is None or original.search_cancelled is not None)
                       and not cancelled.is_set() and not original.park_requested):
                    # 每轮重算有效截止，兼顾受管刷新延长 original.until 与 150s 热等上限。
                    effective_until = min(original.until, hot_until)
                    remaining = effective_until - time.monotonic()
                    if remaining <= 0 or not actor.alive():
                        break
                    self.condition.wait(min(remaining, 1))
                if original.search_cancelled is not None:
                    # 原轮取消或物理退出时，先停止借用原许可的搜索，再释放原进程名额。
                    original.search_cancelled.set()
                    self.condition.wait_for(lambda: original.search_cancelled is None,
                        timeout=max(0, original.until - time.monotonic()) + SEARCH_STOP_SECONDS)
                if original.following is None or cancelled.is_set():
                    # 到达热等上限但原工具轮尚未到期时，对可停放轮次主动落盘停放，保留后续冷续轮路径。
                    auto_park = (original.parkable and hot_until < original.until
                                 and time.monotonic() >= hot_until)
                    if (original.park_requested or auto_park) and not cancelled.is_set():
                        if diagnostic is not None:
                            diagnostic.facts['tool_park_reason'] = 'requested' if original.park_requested else 'hot_wait'
                        # 与 finish_tools 和 _attach 共用条件锁。先关闭热接续入口，再在锁外关进程、写检查点。
                        original.park_requested = True
                        latest = self.refresh_snapshot if original.relay_enabled else None
                        park_expires = min(max(expires_at, latest['expires_at']) if latest else expires_at, cap_ms)
                        actor_frozen = getattr(actor, 'frozen_tools', None)
                        parked_frozen = (actor_frozen if isinstance(actor_frozen, list) and actor_frozen
                                         else value.get('frozen_tools') or value['tool_definitions'])
                        parked_payload = {'prefix_count': prefix_count, 'prefix_key': prefix_key,
                            'calls': calls, 'model_key': original.model_key,
                            'tool_definitions': value['tool_definitions'],
                            'call_arg_schemas': original.call_arg_schemas,
                            'expires_at_ms': park_expires,
                            'credential_generation': generation}
                        if parked_frozen:
                            parked_payload['frozen_tool_names'] = [item['name'] for item in parked_frozen]
                        if not value['messages_history'] and value.get('gemini_input_prefix'):
                            parked_payload['gemini_prefix_key'] = value['gemini_input_prefix']
                            if isinstance(value.get('gemini_bare_call_turns'), list):
                                parked_payload['gemini_bare_call_turns'] = value['gemini_bare_call_turns']
                        raise ParkToolTurn(parked_payload, park_key, gemini_park_key, park_id_key)
                    # 非停放异常退出（如进程提前退出或取消）同样先在条件锁内封口，防止锁外关进程期间误挂载跟随轮。
                    original.closing = True
                    raise InputError('request_cancelled' if cancelled.is_set() else 'tool_completion_failed')
                original.cancellable = False
                retiring, original = original, original.following
                results = retiring.receipt[1]
                value = original.value
                request_id = value['request_id']
                # 热续轮共用原厂进程。计时和错误从当前尝试重新记录。
                retiring_diagnostic = diagnostic
                if diagnostic is not None:
                    diagnostic = interactive.AttemptDiagnostics()
                    if getattr(chosen[3], 'AUTO_COMPACT', False):
                        diagnostic.facts['auto_compact_override'] = getattr(actor, 'compact', '')
                accept_policy(continuation=True)
                report_capture()
                return value, original.until, results, diagnostic

        def delivered():
            # 原 RPC 已取走整批结果。跟随轮可以按原生成截止运行，公开连接可独立超时。
            value['tool_results_delivered'] = True
            self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                      event={'type': 'tool_results_delivered', 'previous_request_id': retiring.value['request_id'],
                             **observed})
            retire('completed')

        def project(session, worker_id, text):
            if cancelled.is_set():
                raise InputError('request_cancelled')
            observed.update(native_cascade_id=session, worker_id=worker_id)
            projected.append(text)
            self._response(value, revision, session, worker_id, text)

        def project_tool(session, worker_id, call):
            if cancelled.is_set():
                raise InputError('request_cancelled')
            observed.update(native_cascade_id=session, worker_id=worker_id)
            self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation,
                      event={'type': 'tool_start', 'native_cascade_id': session, 'worker_id': worker_id,
                             'call': {'id': call['id'], 'name': call['name']}})

        try:
            history = value.pop('prior_history')
            stopped = chosen[0] or {}
            if scope and scope in getattr(self, 'shadow_attached', ()):
                # 主轮已取得 attached。只在执行线程等影子退出，监督器仍可接收其他请求和取消。
                with self.condition:
                    if borrowed := self.shadow_attached.get(scope):
                        borrowed.cancelled.set()
                        self.condition.notify_all()
                        if not self.condition.wait_for(lambda: scope not in self.shadow_attached or cancelled.is_set(),
                                                       timeout=max(0, until - time.monotonic())):
                            raise InputError('request_deadline_exceeded')
                        if cancelled.is_set():
                            raise InputError('request_cancelled')
                try:
                    _recover_shadow_backup(self.sessions / scope)
                except (OSError, ValueError):
                    raise InputError('agy_tui_session_uncertain') from None
            rollback_pending = value.pop('rollback_pending', None)
            rollback_from = value.pop('rollback_from', None)
            if scope and rollback_pending is not None:
                # 仅崩溃补偿入口（applying.json 已完成换库）须在读取转录前先补完收尾；
                # 首次回滚 rollback_from 延后至附件预检、工位等待、凭据代次核验与旧热进程退役完成后再原子提交。
                with self.condition:
                    idle = self.idle.pop(scope, None)
                    reaping_entry = self._begin_reap_locked(scope, idle.actor) if idle else None
                if reaping_entry is not None:
                    self._close_reaping_entry(reaping_entry)
                with self.condition:
                    if not self.condition.wait_for(
                        lambda: scope not in self._reaping_scopes() or cancelled.is_set() or self.closed,
                        timeout=max(0, until - time.monotonic()),
                    ):
                        raise InputError('request_deadline_exceeded')
                    if cancelled.is_set():
                        raise InputError('request_cancelled')
                    if self.closed:
                        raise InputError('agy_tui_session_uncertain')
                try:
                    _apply_rollback_backup(
                        self.sessions / scope,
                        rollback_pending,
                        resuming=True,
                    )
                    if diagnostic is not None:
                        diagnostic.facts['checkpoint_resume'] = 'rollback'
                except (OSError, ValueError, sqlite3.Error):
                    # 补偿遇故障保留 applying.json 供下轮重试；本次走独立冷路径隔离原工作区。
                    local_rejection = BeforeSendRejected(InputError('agy_tui_history_mismatch', field='/body/contents'))
                    return
            if shadow is not None:
                # 若主轮已抢先取消该影子，不再白白退役主会话的空闲热进程。
                if cancelled.is_set():
                    raise InputError('request_cancelled')
                # 先退役占用相同 HOME 的空闲 CLI。后台已领走的进程也须完成凭据清理才可借用。
                with self.condition:
                    idle = self.idle.pop(shadow_scope, None)
                    if idle:
                        entry = self._begin_reap_locked(shadow_scope, idle.actor)
                if idle:
                    self._close_reaping_entry(entry)
                with self.condition:
                    self._wait_for_worker_slot(until, cancelled, scope=shadow_scope)
                shadow_folder, fallback_reason = _clone_shadow_checkpoint(shadow)
                if shadow_folder is not None:
                    if diagnostic is not None:
                        diagnostic.facts['shadow_fork'] = shadow['match']
                        diagnostic.observe('shadow_clone_ms')
                else:
                    # 冷导入使用临时目录，立即归还主会话，避免主轮取消已经独立的辅助作业。
                    with self.condition:
                        self.shadow_attached.pop(shadow_scope)
                        shadow_scope = None
                        self.condition.notify_all()
                    if diagnostic is not None:
                        diagnostic.facts['shadow_fork_fallback'] = fallback_reason
                    try:
                        chosen, prompt = self._prepare_cold_auxiliary(value, shadow['raw_prompt'], history)
                    except InputError as error:
                        local_rejection = error
                        return
                    revision = chosen[2]
                    with self.condition:
                        original.revision = revision
                    stopped = {}
                    value['history_seed_reason'] = 'auxiliary'
                    if not getattr(chosen[3], 'ATTEMPT_DIAGNOSTICS', False):
                        diagnostic = None
                    elif diagnostic is None:
                        diagnostic = interactive.AttemptDiagnostics()
                        diagnostic.facts['shadow_fork_fallback'] = fallback_reason
            if 'timed_out_input' in stopped:
                try:
                    history = _text_timeout_history(self.sessions / scope, stopped, history, value)
                except InputError as error:
                    local_rejection = error
                    return
            elif 'stop_history_key' in stopped:
                if not history and stopped['stop_history_key']:
                    try:
                        history = _restore_visible_history(self.sessions / scope, stopped.get('visible_history'), stopped['stop_history_key'])
                    except InputError as error:
                        local_rejection = error
                        return
                if _history_key(history) != stopped['stop_history_key']:
                    local_rejection = InputError('agy_tui_history_mismatch', field='/body/contents')
                    return
            if mcp_upgrade and not history:
                try:
                    expected = stopped.get('history_key')
                    if expected is None:
                        # 已确认的旧会话至少有一轮。旧检查点只有原生坐标时由调用方补回公开前缀。
                        raise InputError('agy_tui_visible_history_required', field='/body/contents')
                    history = _restore_visible_history(self.sessions / scope, stopped.get('visible_history'), expected)
                except InputError as error:
                    local_rejection = error
                    return
            # 统一在工作线程、进入停放换库与 _turn 写 active_state 之前展开当前轮 PDF，优先保障当前轮页额；
            # 名称标签保留相对区间，待历史或停放尾批图片数确定后再统一加偏移拼装，消除混排编号冲突。
            pdf_budget = pdf_render.PdfBudget()
            current_label_spans = []
            current_pdf_notes = []
            pdf_suffix_applied = False
            if any(item.get('type') == 'pdf' for item in value['current_images']):
                try:
                    expanded, current_label_spans, current_pdf_notes = pdf_render.expand_current_media(
                        value['current_images'], pdf_budget, until=until, cancelled=cancelled,
                    )
                    value['current_images'] = expanded
                except InputError as error:
                    if cancelled.is_set():
                        raise
                    local_rejection = BeforeSendRejected(error)
                    return
            elif value['current_images']:
                # 当前轮仅含普通具名图片时同样延后按历史/停放前置数量统一加偏移生成名称标签。
                current_label_spans = [
                    (index, index, item['displayName'])
                    for index, item in enumerate(value['current_images'], 1)
                    if 'displayName' in item
                ]
            restart = value.pop('restart_from', None)
            restart_raw_prompt = value.pop('restart_raw_prompt', None)
            if restart and history and not mcp_upgrade and getattr(chosen[3], 'NATIVE_HISTORY', False):
                source, saved = restart
                parked_budget = pdf_budget.clone()
                try:
                    recovered = _resume_checkpoint(
                        self.sessions / scope, source, saved, value, history,
                        pdf_budget=parked_budget, until=until, cancelled=cancelled,
                    )
                except InputError as error:
                    if cancelled.is_set():
                        raise
                    local_rejection = BeforeSendRejected(error)
                    return
                if recovered:
                    tail_images = recovered.pop('tail_images', None) or []
                    candidate_prompt = prompt if restart_raw_prompt is None else restart_raw_prompt
                    saved_checkpoint = saved.get('checkpoint_step')
                    reinject_reminder = False
                    reinject_lazy = False
                    reinject_cwd = False
                    usable = not (tail_images and not getattr(chosen[3], 'CURRENT_IMAGES', False))
                    if usable:
                        try:
                            parked_pdf_suffix = _format_pdf_suffix(
                                current_label_spans, current_pdf_notes, offset=len(tail_images),
                            )
                            if parked_pdf_suffix:
                                candidate_prompt = interactive.native_text(candidate_prompt + parked_pdf_suffix)
                            if value.get('reminder') is not None or value.get('client_extension'):
                                saved_reminder = saved.get('reminder_step')
                                reinject_reminder = (
                                    type(saved_checkpoint) is int
                                    and (type(saved_reminder) is not int or saved_checkpoint > saved_reminder)
                                )
                                if reinject_reminder:
                                    candidate_prompt, _ = interactive.text_turn(
                                        {'contents': [{'role': 'user', 'parts': [{'text': candidate_prompt + '\n\n' + _checkpoint_reminder(value)}]}]},
                                        contents_offset=len(value['body']['contents']) - 1,
                                    )
                            tail_note = _image_order_note(
                                len(tail_images),
                                len(value['current_images']),
                                has_video=any(item.get('type') == 'video' for item in (*tail_images, *value['current_images'])),
                            )
                            if (not value['agent_system'].strip() and value['tool_definitions']
                                    and tui_caller_tools.has_lazy_tools(value['tool_definitions'])):
                                saved_lazy = saved.get('lazy_hint_step')
                                if (type(saved_lazy) is not int
                                        or (type(saved_checkpoint) is int and saved_checkpoint > saved_lazy)):
                                    candidate_prompt, reinject_lazy = _try_append_optional_hint(
                                        candidate_prompt, interactive.LAZY_TOOL_HINT,
                                        len(value['body']['contents']) - 1, tail_note=tail_note,
                                    )
                            if (value.get('client_cwd')
                                    and _cwd_hint_needed(
                                        value['client_cwd'], saved.get('cwd_hint_step'),
                                        saved.get('cwd_hint_cwd'), saved_checkpoint)):
                                candidate_prompt, reinject_cwd = _try_append_optional_hint(
                                    candidate_prompt, interactive.client_cwd_hint(value['client_cwd']),
                                    len(value['body']['contents']) - 1, tail_note=tail_note,
                                )
                            if tail_note:
                                candidate_prompt += tail_note
                            if (tail_note or parked_pdf_suffix) and len(
                                    ('<USER_REQUEST>\n' + interactive.editor_prompt(candidate_prompt)
                                     + '\n</USER_REQUEST>\n').encode()) > tui_history.NATIVE_USER_BYTES:
                                usable = False
                        except InputError:
                            usable = False
                    staged = recovered.pop('staged_db', None)
                    if staged:
                        # 提醒与附件也能完整交付才替换原库。放弃时只能清理暂存副本。
                        try:
                            if usable:
                                _replace_database(staged, source)
                        except OSError:
                            usable = False
                        if not usable:
                            with suppress(OSError):
                                staged.unlink(missing_ok=True)
                    if usable:
                        prompt = candidate_prompt
                        pdf_suffix_applied = True
                        if tail_images:
                            value['current_images'] = [*tail_images, *value['current_images']]
                        value['history_reminder'] = ''
                        value.pop('history_seed_reason', None)
                        if reinject_reminder:
                            value['reminder_injected'] = True
                        else:
                            value.pop('reminder_injected', None)
                        if reinject_lazy:
                            value['lazy_hint_injected'] = True
                        else:
                            value.pop('lazy_hint_injected', None)
                        if reinject_cwd:
                            value['cwd_hint_injected'] = True
                        else:
                            value.pop('cwd_hint_injected', None)
                        recovered['source'] = (
                            'upgrade_tool' if source.name == 'upgrade.db' and saved.get('parked_tool')
                            else 'upgrade' if source.name == 'upgrade.db' else 'parked_tool')
                        if recovered.get('frozen_tools'):
                            value['tool_definitions'] = [*recovered['frozen_tools'], *(recovered.get('extra_tools') or [])]
                        if not saved.get('parked_tool'):
                            if isinstance(saved.get('gemini_bare_call_turns'), list):
                                recovered['gemini_bare_call_turns'] = list(saved['gemini_bare_call_turns'])
                            if type(saved.get('gemini_turn_count')) is int:
                                recovered['gemini_turn_count'] = saved['gemini_turn_count']
                        value['recovered_ready'] = recovered
                    elif not staged:
                        bad_workspace = self.sessions / scope / 'workspaces' / recovered['workspace']
                        if bad_workspace.resolve() == bad_workspace:
                            shutil.rmtree(bad_workspace, ignore_errors=True)
            if history and shadow_folder is None and not value.get('recovered_ready'):
                # 同一作用域已占位，扫描旧档案时仍允许其他会话处理取消和新轮。
                try:
                    previous_key = (chosen[0] or {}).get('history_key')
                    if mcp_upgrade or stopped.get('phase') != 'ready':
                        if mcp_upgrade and not getattr(chosen[3], 'CLIENT_HISTORY', False):
                            raise InputError('agy_tui_external_history_unsupported')
                        if getattr(chosen[3], 'NATIVE_HISTORY', False):
                            reminder = (value['reminder_index'], value['reminder']) if value['history_reminder'] else None
                            native_turns = (
                                _expand_history_tool_references(
                                    history, value['tool_definitions'], value.get('frozen_tools'),
                                )
                                if value['messages_history'] and value['tool_definitions']
                                else history
                            )
                            value['native_history'] = tui_history.native_history(
                                native_turns,
                                messages=value['messages_history'],
                                reminder=reminder,
                                pdf_budget=pdf_budget,
                                until=until,
                                cancelled=cancelled,
                            )
                            # 历史媒体会在 Conversation.ask 中前置并追加附件说明；先按历史偏移拼装当前 PDF 名称标签，再执行 192KB 预算守卫。
                            history_images = value['native_history'][1]
                            tail_note = _image_order_note(
                                len(history_images),
                                len(value['current_images']),
                                has_video=any(item.get('type') == 'video' for item in (*history_images, *value['current_images'])),
                            )
                            if current_label_spans or current_pdf_notes:
                                prompt = _append_pdf_suffix(
                                    prompt, current_label_spans, current_pdf_notes, value,
                                    offset=len(history_images), tail_note=tail_note,
                                )
                                pdf_suffix_applied = True
                            rollbacks = value.pop('optional_hint_rollbacks', None)
                            if rollbacks and history_images:
                                while rollbacks:
                                    framed = ('<USER_REQUEST>\n' + interactive.editor_prompt(prompt)
                                              + tail_note + '\n</USER_REQUEST>\n')
                                    if len(framed.encode()) <= tui_history.NATIVE_USER_BYTES:
                                        break
                                    prompt, flag = rollbacks.pop()
                                    value.pop(flag, None)
                        else:
                            archive = tui_history.client_history(
                                history,
                                messages=value['messages_history'],
                                pdf_budget=pdf_budget,
                                until=until,
                                cancelled=cancelled,
                            )
                            if current_label_spans or current_pdf_notes:
                                prompt = _append_pdf_suffix(
                                    prompt, current_label_spans, current_pdf_notes, value,
                                    offset=len(archive.images), check_limit=False,
                                )
                                pdf_suffix_applied = True
                            archive.reminder = value['history_reminder']
                            policy = value['body'].get('toolConfig', {}).get('functionCallingConfig', {})
                            reader_allowed = policy.get('mode') != 'NONE' and 'allowedFunctionNames' not in policy
                            # 旧适配器只能在编辑器中交付纯提示或通过读页工具读取。
                            prefer_pages = reader_allowed and not (
                                value['tui_projection'] and getattr(chosen[3], 'TEXT_PROJECTION', False))
                            if archive.needs_reader(prompt, prefer_pages=prefer_pages,
                                                    current_image_count=len(value['current_images'])):
                                if not reader_allowed:
                                    raise InputError('agy_tui_input_unsupported', field='/body/toolConfig/functionCallingConfig',
                                                     diagnostic_code='agy_tui_history_reader_required')
                                archive.reader = archive.tool_name(value['tool_definitions'])
                            archive.prompt(prompt, archive.reader, current_image_count=len(value['current_images']))
                            value['client_history'] = archive
                            del archive
                    elif previous_key is not None and (chosen[0].get('structured_history') or rollback_from is not None):
                        if not _matches_history(chosen[0], value, _history_key(history), history=history):
                            raise InputError('agy_tui_history_mismatch')
                    else:
                        _, texts = interactive.text_turn({'contents': [*history, {'parts': [{'text': '核对历史前缀'}]}]})
                        interactive.verify_history(self.sessions / scope, chosen[0], texts)
                        del texts
                except InputError as error:
                    if cancelled.is_set():
                        raise
                    if str(error).partition(':')[0] in ('pdf_conversion_limit', 'agy_pdf_renderer_unavailable', 'invalid_gemini_media', 'media_too_large'):
                        local_rejection = BeforeSendRejected(error)
                    else:
                        local_rejection = error
                    return
            if not pdf_suffix_applied and (current_label_spans or current_pdf_notes):
                try:
                    prompt = _append_pdf_suffix(prompt, current_label_spans, current_pdf_notes, value, offset=0)
                except InputError as error:
                    if cancelled.is_set():
                        raise
                    local_rejection = BeforeSendRejected(error)
                    return
            value.pop('history_reminder', None)
            value['prior_history'] = history
            del history
            while True:
                to_close = []
                with self.condition:
                    self._wait_for_worker_slot(until, cancelled, scope=scope)
                    if generation != self.credential_generation:
                        # 排队期间发生换代，工作进程和模型输入均未开始，可以按同账号最新代次修正。
                        local_rejection = InputError('stale_credential_generation')
                        return
                    retained = self.idle.get(scope)
                    # 空闲复用仅接受与活进程当前活跃工具集合等价的声明（含首轮冻结与经 ToolSearch 已解锁工具，容忍顺序变化）；
                    # 若新用户轮引入未经 tool_reference 发现的新增工具，安全退出复用并重新发现 tools/list，避免模型不可见。
                    idle_tools_ok = bool(retained and tui_caller_tools.same_tool_definitions(
                        getattr(retained.actor, 'tools', None) or [], value['tool_definitions'],
                    ))
                    reusable = (retained and not mcp_upgrade and rollback_from is None
                                and retained.revision == revision and retained.generation == generation
                                and not value.get('recovered_ready')
                                and value.get('native_history') is None
                                and not value.get('cold_followup')
                                and retained.expires_at > time.time_ns() // 1_000_000 and retained.actor.alive()
                                and idle_tools_ok)
                    if required_actor and (retained is not required_actor or not reusable):
                        local_rejection = InputError('agy_tui_session_uncertain')
                        return
                    compact = value.get('auto_compact_override', '') if getattr(chosen[3], 'AUTO_COMPACT', False) else ''
                    if reusable and not required_actor and getattr(retained.actor, 'compact', '') != compact:
                        # 阈值只在原厂进程启动时读取。改值后关闭旧进程，由新进程 --resume 原会话；
                        # 待回填的工具批次只能由原进程接收，留到该批结束后的下一轮再换。
                        reusable = False
                        if diagnostic is not None:
                            diagnostic.facts['compact_restart'] = True
                    if retained:
                        self.idle.pop(scope)
                        if reusable:
                            actor = retained.actor
                        else:
                            to_close.append(self._begin_reap_locked(scope, retained.actor))
                    if (not actor and not to_close
                            and self.running + len(self.reaping) + len(self.idle) >= self.config['max_workers']
                            and self.idle):
                        victim_scope, victim = self._pop_eviction_victim()
                        to_close.append(self._begin_reap_locked(victim_scope, victim.actor))
                    if not to_close:
                        if not actor and self.running + len(self.reaping) >= self.config['max_workers']:
                            continue
                        self.running += 1
                        active = True
                        break
                # 释放条件锁后再关闭退役或被驱逐的进程，保证同作用域凭据清理完成后再创建新进程。
                self._close_reaping_batch(to_close)
            image = self.pool.acquire()
            try:
                if scope and rollback_from is not None:
                    # 映像 FD 就绪且所有写前预检（PDF/历史/工位/热进程退役/映像加载）通过后再核对取消与代次并提交回滚。
                    if cancelled.is_set():
                        raise InputError('request_cancelled')
                    with self.condition:
                        if generation != self.credential_generation:
                            local_rejection = InputError('stale_credential_generation')
                            return
                    try:
                        _apply_rollback_backup(
                            self.sessions / scope,
                            rollback_from,
                            resuming=False,
                        )
                        if diagnostic is not None:
                            diagnostic.facts['checkpoint_resume'] = 'rollback'
                    except (OSError, ValueError, sqlite3.Error):
                        local_rejection = BeforeSendRejected(InputError('agy_tui_history_mismatch', field='/body/contents'))
                        return
                progress('worker_acquired')
                report_capture()
                if scope or shadow_folder is not None:
                    folder = private_dir(self.sessions / scope) if scope else shadow_folder
                    entered_turn = True
                    answer, actor, interruption = self._turn(folder, bool(scope), image, value, prompt,
                        until, cancelled, chosen, actor, project, project_tool, follow, delivered, retire, projected,
                        accept_policy, progress, diagnostic)
                else:
                    with tempfile.TemporaryDirectory(prefix='agy-tui-', dir=self.root) as directory:
                        entered_turn = True
                        answer, actor, interruption = self._turn(Path(directory), False, image, value, prompt,
                            until, cancelled, chosen, None, project, project_tool, follow, delivered, retire, projected,
                            accept_policy, progress, diagnostic)
                        # 让原进程先停止写档，再回收其临时目录。
                        if actor:
                            actor.close()
                            actor = None
            finally:
                os.close(image)
            if cancelled.is_set():
                raise InputError('request_cancelled')
            self._record_safety_policy(value)
            self._response(value, revision, answer['session'], answer.get('worker_id'), answer['text'], answer['usage'],
                           output_tokens=answer.get('output_tokens'), empty_suggestion=answer.get('empty_suggestion', False))
            self.emit('native_event', request_id, adapter_revision=revision, credential_generation=generation, event={'type': 'completed',
                'native_cascade_id': answer['session'], 'cli_model': value['model'], 'worker_id': answer.get('worker_id'),
                'native_tool_pending': False})
            status = 'completed'
        except ParkToolTurn:
            actor = None
            status = 'completed'
            parked_proof = {'history_closed': {'request_id': request_id, **observed},
                            'credential_generation': generation}
        except Exception as error:
            if diagnostic is not None:
                diagnostic.failure(error)
            status = 'cancelled' if cancelled.is_set() else 'error'
            code = str(error) if isinstance(error, InputError) else 'agy_tui_execution_failed'
            if (not entered_turn and value.get('first_output_timeout') is True and cancelled.is_set()
                    and isinstance(error, InputError) and str(error) == 'request_cancelled'):
                # 网关写前断连或首输出超时触发的取消在尚未进入 _turn()（含排队、影子等待、PDF/历史准备与回滚等待阶段）时，
                # 100% 未越过原厂写入边界，统一签发写前拒绝，防止落盘 failed 409；保留直连 cancel() 的 job_finalized 既有契约。
                error = BeforeSendRejected(error)
            if isinstance(error, BeforeSendRejected) or code in ('agy_tui_session_uncertain', 'media_too_large'):
                local_rejection = error
            else:
                upstream = None
                if status == 'error' and isinstance(error, interactive.ModelInputError):
                    upstream = {'code': 400, 'status': error.canonical}
                    if error.public_field:
                        upstream['message'] = 'Invalid value at ' + error.public_field
                elif status == 'error' and diagnostic is not None:
                    upstream = diagnostic.upstream_error()
                failure_event = {'type': status, 'code': code, **observed}
                if upstream:
                    failure_event['upstream_error'] = upstream
        finally:
            try:
                while True:
                    closing_entry = None
                    if shadow_folder is not None and actor is None:
                        # 关闭失败时原回收线程仍持有写者。停机中断则保留回执供下次启动恢复。
                        with self.condition:
                            self.condition.wait_for(lambda: self.closed or shadow_scope not in self._reaping_scopes())
                            released = shadow_scope not in self._reaping_scopes()
                        try:
                            if released:
                                _recover_shadow_backup(shadow_folder)
                        except (OSError, ValueError) as error:
                            logging.getLogger(__name__).warning('AGY 影子备份待恢复：%s', type(error).__name__)
                    with self.condition:
                        if actor:
                            if (scope and (status == 'completed' or interruption) and not self.closed
                                    and generation == self.credential_generation):
                                self.idle[scope] = IdleConversation(actor, revision, generation, expires_at,
                                                                   time.monotonic(), interruption)
                                actor = None
                            else:
                                # 先在锁内把物理名额从 running 原子移交至 reaping 并登记作用域，再在锁外关闭进程。
                                closing_entry = self._begin_reap_locked(scope or shadow_scope, actor)
                                actor = None
                                self.running -= int(active)
                                active = False
                                self.condition.notify_all()
                        if closing_entry is None:
                            self.running -= int(active)
                            active = False
                            retire(status)
                            abandoned = None
                            if original.following:
                                abandoned_value = original.following.value
                                abandoned_id = abandoned_value['request_id']
                                abandoned_gen = abandoned_value.get('credential_snapshot', {}).get('credential_generation', generation)
                                abandoned_capture = self._capture_status(abandoned_value.get('capture_enabled'))
                                abandoned = (abandoned_id, abandoned_gen, abandoned_capture)
                                abandoned_value.clear()
                                original.following = None
                                self.jobs.pop(abandoned_id, None)
                                self.finished.append(abandoned_id)
                            if not entered_turn:
                                # 尚未进入 _turn() 即发生写前拒绝或取消时，目标目录未落防重回执，统一清理孤立指针。
                                self._clear_dialogue_guard(initial_value)
                            self.attached.discard(scope)
                            if shadow_scope:
                                self.shadow_attached.pop(shadow_scope)
                            self.jobs.pop(request_id)
                            self.finished.append(request_id)
                            self.condition.notify_all()
                            if failure_event:
                                if diagnostic is not None and diagnostic.facts:
                                    failure_event['tui_diagnostic'] = diagnostic.facts
                                terminal_event('native_event', request_id, credential_generation=generation, event=failure_event)
                            if original.calls and original.cancellable:
                                terminal_event('native_event', request_id, credential_generation=generation,
                                               event={'type': 'tool_turn_finalized', 'status': status, **observed})
                            if abandoned:
                                # 未进入交付边界的遗弃跟随轮必须发出写前拒绝而非裸 job_finalized，避免网关将其锁死成永久 409。
                                abandoned_id, abandoned_gen, abandoned_capture = abandoned
                                abandoned_code = 'agy_tui_tool_parking' if parked_proof else 'agy_tui_history_cancelled'
                                terminal_event('rejected', abandoned_id, code=abandoned_code, before_send=True,
                                               credential_generation=abandoned_gen, capture_status=abandoned_capture)
                            if local_rejection:
                                proof = ({'before_send': True, 'credential_generation': generation}
                                         if isinstance(local_rejection, BeforeSendRejected) else {})
                                if isinstance(local_rejection, BeforeSendRejected) and diagnostic is not None and diagnostic.facts:
                                    proof['tui_diagnostic'] = diagnostic.facts
                                terminal_event('rejected', request_id, code=str(local_rejection),
                                               capture_status=self._capture_status(value['capture_enabled']),
                                               **proof,
                                               **tui_rejections.public_fields(local_rejection))
                            else:
                                proof = parked_proof or {}
                                if status in ('cancelled', 'error') and value.get('tool_history_ready'):
                                    proof = {'tool_history_ready': True, 'credential_generation': generation}
                                job_finalized(request_id, status, diagnostic, **proof)
                            break
                    self._close_reaping_entry(closing_entry)
                if local_rejection:
                    self._record_rejection(value, local_rejection)
            finally:
                # 先发布终态和恢复证明，再断开等待链及残余提交数据。
                original.receipt = original.calls = None
                projected.clear()
                initial_value.clear()
                value.clear()

    def cancel(self, request_id, api_token_id, *, first_output_timeout=False):
        """取消同一调用方的原会话作业。@param request_id 原作业。@param api_token_id 原调用方。
        @param first_output_timeout 是否由网关的首输出截止触发。@return 是否已登记。
        """
        with self.condition:
            job = self.jobs.get(request_id)
            if job is None or job.api_token_id != api_token_id or not job.cancellable:
                return False
            if first_output_timeout and not job.cancelled.is_set():
                job.value['first_output_timeout'] = True
            job.cancelled.set()
            self.condition.notify_all()
            return True

    def status(self):
        """读取实际活动和执行体身份。@return 账号私有状态。"""
        process = memory(os.getpid()) or {}
        rss = process.get('Rss')
        with self.condition:
            residents = len(self.idle)
            allocated = self.running + residents + len(self.reaping)
            waiting = sum(bool(job.calls) and job.cancellable for job in self.jobs.values())
            now = time.monotonic()
            return {'state': 'busy' if self.running else 'ready', 'capacity_protocol': 1,
                'active': self.running, 'workers': allocated, 'idle_workers': residents, 'tool_waiting': waiting,
                'jobs': len(self.jobs), 'controls': len(self.controls),
                'retirable': not (self.closed or allocated or self.jobs or self.controls
                                  or any(receipt[2] > now for receipt in self.receipts.values())),
                'supervisor_rss_bytes': rss * 1024 if rss is not None else None,
                'allocated_workers': allocated, 'max_workers': self.config['max_workers'],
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
            remaining = [*(item.actor for item in self.idle.values()), *(item.actor for item in self.reaping)]
            self.idle.clear()
            self.reaping.clear()
            self._reaping_scopes().clear()
            self._close_actors_concurrently(remaining)
            self.pool.close()
            if self.relay is not None:
                self.relay.close()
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
    # 向发送器声明本监督器已就绪的受管刷新能力，否则发送器会按旧内核兼容路径剥离 credential_relay。
    owner.emit('supervisor_ready', tui_tool_handoff=True, tui_tool_history_recovery=True,
               tui_text_timeout_recovery=True, tui_history_fork=True, tui_shadow_session=True,
               tui_credential_relay=owner.relay is not None,
               tui_client_cwd_hint=True, tui_client_extensions=True,
               agy_subagent_prompt_protocol=SUBAGENT_PROMPT_PROTOCOL)
    try:
        while line := sys.stdin.buffer.readline(SUPERVISOR_COMMAND_LIMIT + 1):
            value = {}
            try:
                if len(line) > SUPERVISOR_COMMAND_LIMIT or not line.endswith(b'\n'):
                    raise InputError('supervisor_input_limit')
                value = json.loads(line)
                del line
                if not isinstance(value, dict) or value.get('schema_version') != 1:
                    raise InputError('invalid_supervisor_input')
                kind, request_id = value.get('type'), value.get('request_id')
                if kind == 'submit':
                    owner.submit(value)
                elif kind == 'search':
                    owner.search(value)
                elif kind == 'finish_tools':
                    Supervisor.finish_tools_command(owner, value)
                elif kind == 'cancel':
                    timeout = value.get('first_output_timeout', False)
                    if type(timeout) is not bool:
                        raise InputError('invalid_supervisor_input')
                    owner.emit('cancel_ack', request_id, accepted=owner.cancel(
                        request_id, value['api_token_id'], first_output_timeout=timeout))
                elif kind == 'status':
                    owner.emit('status', request_id, status=owner.status())
                elif kind == 'shutdown':
                    break
                else:
                    raise InputError('agy_tui_operation_unsupported')
            except Exception as error:
                code = str(error) if isinstance(error, InputError) else 'invalid_supervisor_input'
                fields = tui_rejections.public_fields(error)
                if isinstance(value, dict) and owner._owns_submission(value):
                    # 登记前拒绝等不到运行线程的采集回执，授权状态随本次拒绝一起交付。
                    fields['capture_status'] = owner._capture_status(value.get('capture_enabled'))
                    snapshot = value.get('credential_snapshot')
                    if (isinstance(error, InputError) and code != 'request_already_registered'
                            and isinstance(snapshot, dict) and type(snapshot.get('credential_generation')) is int):
                        # submit 的输入错误均先于作业登记，线程启动失败也已撤销登记。
                        fields.update(before_send=True, credential_generation=snapshot['credential_generation'])
                owner.emit('rejected', value.get('request_id') if isinstance(value, dict) else None,
                    code=code, **fields)
                if isinstance(value, dict):
                    owner._record_rejection(value, error)
            finally:
                value = None
                line = None
    finally:
        owner.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
