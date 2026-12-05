"""通过官方工具发现和原生会话步骤把调用方结果交给同一 MCP 调用。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from . import tui_caller_stdio
from .tool_schema import caller_arguments, mcp_declarations
from .contract import InputError
from .gemini_contract import checked_fields, definitions
from .headless_search import FRAME_LIMIT, _fields, _only
from .tui_caller_stdio import SERVER, publish


def tool_definitions(body):
    """生成当前轮唯一可见的 MCP 声明。@param body 调用方 Gemini 输入。@return 标准 MCP 列表。"""
    config = body.get('toolConfig', {})
    checked_fields(config, {'functionCallingConfig'}, '/body/toolConfig')
    policy = config.get('functionCallingConfig', {})
    checked_fields(policy, {'mode', 'allowedFunctionNames'}, '/body/toolConfig/functionCallingConfig')
    if policy.get('mode') == 'NONE':
        return []
    if policy.get('mode', 'AUTO') not in ('AUTO', 'MODE_UNSPECIFIED'):
        raise InputError('unsupported_gemini_tool_mode', field='/body/toolConfig/functionCallingConfig/mode')
    allowed = policy.get('allowedFunctionNames')
    if allowed is not None and (not isinstance(allowed, list) or not all(isinstance(name, str) for name in allowed)):
        raise InputError('unsupported_gemini_tool_mode', field='/body/toolConfig/functionCallingConfig/allowedFunctionNames')
    if allowed == []:
        return []
    names = set(allowed) if allowed is not None else None
    items = definitions(body, [], names)
    if names is not None and names != {item['name'] for item in items}:
        raise InputError('unsupported_gemini_tool_mode', field='/body/toolConfig/functionCallingConfig/allowedFunctionNames')
    # 普通 Gemini Schema 沿现有适配的类型映射。显式 JSON Schema 本身就是 MCP 输入格式。
    originals = {entry['name']: entry['parametersJsonSchema'] for group in body.get('tools', [])
                 for entry in group.get('functionDeclarations', []) if isinstance(entry, dict) and isinstance(entry.get('name'), str)
                 and (names is None or entry['name'] in names) and entry.get('parametersJsonSchema')}
    return [{'name': item['name'], 'description': item['description'],
             'inputSchema': (originals[item['name']] if item['name'] in originals and '$ref' not in originals[item['name']]
                             else item['input_schema'])}
            for item in items]


def _same_json(first, second):
    # Python 的布尔值和数值可以相等，调用参数与原生档案必须保持 JSON 类型。
    return json.dumps(first, sort_keys=True, allow_nan=False) == json.dumps(second, sort_keys=True, allow_nan=False)


def _public_call(native, names):
    name, args = native['name'], native['args']
    if not isinstance(args, dict):
        raise InputError('agy_tui_native_tool_mismatch')
    prefix = 'mcp_' + SERVER + '_'
    if name.startswith(prefix):
        tool = name[len(prefix):]
        args = {key: value for key, value in args.items() if key != 'toolSummary'}
    elif name == 'call_mcp_tool' and args.get('ServerName') == SERVER:
        tool, args = args.get('ToolName'), args.get('Arguments')
    else:
        raise InputError('agy_tui_native_tool_mismatch')
    if not isinstance(tool, str) or tool not in names or not isinstance(args, dict):
        raise InputError('agy_tui_native_tool_mismatch')
    original, arguments = caller_arguments(names, tool, args)
    return {'name': original, 'args': arguments}


def _native_call(raw):
    fields = _fields(raw)
    return {'id': _only(fields, 1).decode(), 'name': _only(fields, 2).decode(),
            'args': json.loads(_only(fields, 3))}


class CallerTools:
    """保管单个 PTY 的 stdio 信箱、模型调用批次及真实执行步。"""

    def __init__(self, folder, tools):
        """准备一次进程私有目录。@param folder 本会话根。@param tools 标准声明。@return 无。"""
        self.temp = TemporaryDirectory(dir=folder, prefix='caller-')
        self.folder = Path(self.temp.name)
        registered, self.names = mcp_declarations(tools)
        publish(self.folder / 'definitions.json', registered)
        self.handled = set()
        self.used_ids = set()
        self.batch = None

    def configure(self, home, settings):
        """安装固定 stdio 服务并仅放行列出的本地转发工具。@param home 原生 HOME。@param settings 原权限设置。@return 无。"""
        config = home / '.gemini/config'
        config.mkdir(parents=True, exist_ok=True)
        # 客户端声明只进入 MCP 列表。可执行文件、脚本、参数和权限规则均由适配包生成。
        server = {'command': sys.executable, 'args': ['-I', '-B', str(Path(tui_caller_stdio.__file__).resolve()), str(self.folder)],
                  'tools': {name: {'eager': True} for name in self.names}}
        publish(config / 'mcp_config.json', {'mcpServers': {SERVER: server}})
        settings['permissions'] = {'deny': [rule for rule in settings['permissions']['deny'] if rule != 'mcp(*)'],
                                   'allow': ['mcp(' + SERVER + '/' + name + ')' for name in sorted(self.names)]}

    def listed(self, home):
        """检查官方工具列表已落入本轮缓存。@param home 本轮 HOME。@return 是否已可提交输入。"""
        cached = home / '.gemini/antigravity-cli/mcp' / SERVER
        return (self.folder / 'listed').is_file() and all((cached / (name + '.json')).is_file() for name in self.names)

    def live_call(self, raw):
        """读取生成中已落库的首调用。@param raw 原生工具字段。@return 经本轮声明核对的完整调用或空。"""
        try:
            call = _native_call(raw)
            if not call['id'] or call['id'] in self.used_ids:
                return None
            return {'id': call['id'], **_public_call(call, self.names)}
        except (TypeError, ValueError):
            # 生成态尚可继续更新，等到完成档案后再判定不完整字段。
            return None

    def observe(self, home, answer):
        """交叉核对当前模型步骤、执行步骤与 stdio 调用。@param home 会话 HOME。
        @param answer 已匹配本轮的转录步骤。@return 已有真实执行的完整模型调用批次或空。
        """
        if self.batch is None:
            files = set(self.folder.glob('call-*')) - self.handled
            if not files:
                return None
            database = home / '.gemini/antigravity-cli/conversations' / (answer['session'] + '.db')
            if not database.is_file() or database.resolve() != database:
                return None
            self.batch = {'database': database, 'session': answer['session'], 'step': answer['step'],
                          'transcript': answer['native_calls'], 'calls': [], 'bound': {}, 'results': None}
        self._bind()
        return self.batch['calls'] if self.batch['bound'] else None

    def _bind(self):
        batch = self.batch
        with closing(sqlite3.connect(batch['database'].as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
            # 同一只读快照避免在原厂提交下一步的同时混用两个时间点的轨迹内容。
            db.execute('BEGIN')
            row = db.execute('SELECT step_payload FROM steps WHERE idx=? AND step_type=15 AND status=3 '
                             'AND step_format=0 AND length(step_payload)<=?', (batch['step'], FRAME_LIMIT)).fetchone()
            if not row:
                return
            planned = [_native_call(value) for value in _fields(_only(_fields(row[0]), 20)).get(7, [])]
            calls = [{'id': call['id'], **_public_call(call, self.names)} for call in planned]
            listed = [_public_call(item, self.names) for item in batch['transcript']]
            ids = {call['id'] for call in calls}
            if (not calls or len(ids) != len(planned) or '' in ids or ids & self.used_ids
                    or not _same_json(listed, [{k: c[k] for k in ('name', 'args')} for c in calls])
                    or batch['calls'] and not _same_json(batch['calls'], calls)):
                raise InputError('agy_tui_native_tool_mismatch')
            batch['calls'] = calls
            for path in set(self.folder.glob('call-*')) - self.handled - set(batch['bound'].values()):
                params = json.loads(path.read_bytes())
                meta = params.get('_meta', {})
                if (meta.get('antigravity.google/conversation_id') != batch['session']
                        or meta.get('antigravity.google/root_conversation_id') != batch['session']):
                    raise InputError('agy_tui_native_tool_mismatch')
                trajectory, sep, suffix = str(meta.get('progressToken', '')).rpartition(':')
                if not sep or not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 9:
                    raise InputError('agy_tui_native_tool_mismatch')
                step = int(suffix)
                if not batch['step'] < step <= batch['step'] + len(calls) or not db.execute(
                        'SELECT 1 FROM trajectory_meta WHERE cascade_id=? AND trajectory_id=?',
                        (batch['session'], trajectory)).fetchone():
                    raise InputError('agy_tui_native_tool_mismatch')
                receipt = db.execute('SELECT metadata FROM steps WHERE idx=? AND step_type=132 '
                                     'AND step_format=0 AND length(metadata)<=?', (step, FRAME_LIMIT)).fetchone()
                if not receipt:
                    continue
                actual = _native_call(_only(_fields(receipt[0]), 4))
                index = step - batch['step'] - 1
                wire_name, wire_args = params.get('name'), params.get('arguments', {})
                if wire_name not in self.names or not isinstance(wire_args, dict):
                    raise InputError('agy_tui_native_tool_mismatch')
                name, args = caller_arguments(self.names, wire_name, wire_args)
                if (not _same_json(actual, planned[index]) or index in batch['bound']
                        or name != calls[index]['name']
                        or not _same_json(args, calls[index]['args'])):
                    raise InputError('agy_tui_native_tool_mismatch')
                batch['bound'][index] = path

    def accept(self, results):
        """一次性接收原调用有序结果。@param results 原模型 ID/名称/结果列表。@return 无。"""
        batch = self.batch
        if (not batch or batch['results'] is not None or not isinstance(results, list)
                or len(results) != len(batch['calls'])):
            raise InputError('gemini_pending_results_mismatch')
        for result, call in zip(results, batch['calls']):
            if (not isinstance(result, dict) or result.get('id') != call['id'] or result.get('name') != call['name']
                    or not isinstance(result.get('response'), dict)):
                raise InputError('gemini_pending_results_mismatch')
        batch['results'] = results

    def deliver(self):
        """按匹配的 stdio 请求逐笔交付已签收结果。@return 本批是否已完全交付。"""
        batch = self.batch
        if len(batch['bound']) < len(batch['calls']):
            self._bind()
        for index, path in batch['bound'].items():
            if path in self.handled:
                continue
            response = batch['results'][index]['response']
            is_error = response.get('is_error') is True or 'error' in response
            text = (response['content'] if set(response) <= {'content', 'is_error'} and isinstance(response.get('content'), str)
                    else json.dumps(response, ensure_ascii=False, separators=(',', ':')))
            publish(self.folder / ('reply-' + path.name[5:]), {'content': [{'type': 'text', 'text': text}],
                                                              'structuredContent': response, 'isError': is_error})
            self.handled.add(path)
        # 信箱写入只代表入队。全部原 JSON-RPC 响应已经从 stdio 刷出时才通知宿主完成回填。
        if (len(batch['bound']) == len(batch['calls'])
                and all((self.folder / ('sent-' + path.name[5:])).is_file() for path in batch['bound'].values())):
            self.used_ids.update(call['id'] for call in batch['calls'])
            self.batch = None
            return True
        return False

    def close(self):
        """清除本进程的工具信箱和待交付结果。@return 无。"""
        self.temp.cleanup()
