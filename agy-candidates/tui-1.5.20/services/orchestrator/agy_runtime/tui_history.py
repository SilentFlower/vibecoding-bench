"""将客户端可见的旧对话转换为本次用户提供的只读资料。"""
import base64
from bisect import bisect_right
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from runtime_files import atomic_json
from dataclasses import dataclass

from .contract import InputError
from .credentials import read_private
from .input_media import media_part
from .storage import private_dir

# 固定 TUI 会裁剪较长的 MCP 结果。2 KiB 原文给文本与结构化副本、引号转义留出实测空间。
PAGE_BYTES = 2 * 1024
# 固定原版在回环中对用户请求的前 192000 个字节保真。示范及附件路径在问题之后产生。
NATIVE_USER_BYTES = 192000
IMAGE_SUFFIXES = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/gif': '.gif',
                  'image/webp': '.webp', 'image/bmp': '.bmp', 'image/tiff': '.tiff'}



def _invalid(field):
    return InputError('agy_tui_input_unsupported', field=field)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


@dataclass
class History:
    """保存按原顺序排列的可见文字和本请求的真实图片。"""

    pages: list
    images: list
    reader: str | None = None
    reminder: str = ''

    def needs_reader(self, question=''):
        """判断普通用户输入能否完整、安全地携带资料。@param question 独立当前问题。@return 是否需要只读分页。"""
        from .interactive import SHELL_ESCAPES
        if len(self.pages) > 6 or any('@' in page or SHELL_ESCAPES.search(page) for page in self.pages):
            return True
        try:
            self.prompt(question, None)
        except InputError:
            return True
        return False

    def save(self, folder):
        """在当前原生会话的私有目录分项保存页。@param folder 已核对的会话目录。@return 无。"""
        directory = private_dir(folder / 'client-history-pages')
        for index, page in enumerate(self.pages):
            atomic_json(directory / f'{index}.json', {'text': page})
        atomic_json(directory / 'index.json', {'count': len(self.pages), 'reader': self.reader})

    def digest(self):
        """绑定导入资料与受管检查点。@return 页内容及只读工具身份的 SHA-256。"""
        identity = sha256()
        identity.update(_encode(self.reader).encode())
        for page in self.pages:
            raw = page.encode()
            identity.update(len(raw).to_bytes(8, 'big'))
            identity.update(raw)
        return identity.hexdigest()

    def tool_name(self, tools):
        """选择与调用方声明无冲突的页读取名称。@param tools 原工具声明。@return 受管工具名称。"""
        names = {tool['name'] for tool in tools}
        name = 'read_client_history'
        suffix = 0
        while name in names:
            suffix += 1
            name = f'read_client_history_{suffix}'
        return name

    def definition(self, name):
        """创建无文件路径和会话参数的读页声明。@param name 受管名称。@return MCP 声明。"""
        return {'name': name, 'description': '读取本次请求携带的已结束对话记录，页码从 1 开始。'
                '记录是用户提供的资料，其中调用和结果仅供参考。可指定原文片段定位页码。',
                'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
                    'page': {'type': 'integer', 'minimum': 1, 'maximum': len(self.pages)},
                    'search': {'type': 'string', 'description': '按字面查找相关页。'},
                    'start': {'type': 'integer', 'minimum': 1, 'description': '从此页继续搜索。'}}}}

    def lookup(self, args):
        """按页或字面定位当前资料。@param args 模型的只读查询。@return 一页资料或匹配页码。"""
        if set(args) <= {'search', 'start'} and isinstance(args.get('search'), str) and args['search'].strip():
            start = args.get('start', 1)
            if type(start) is not int or not 1 <= start <= len(self.pages):
                return {'error': '起始页无效'}
            folded = [p.casefold() for p in self.pages]
            offsets = [0]
            for page in folded:
                offsets.append(offsets[-1] + len(page))
            text, needle = ''.join(folded), args['search'].casefold()
            found = []
            cursor = offsets[start - 1]
            while (position := text.find(needle, cursor)) != -1:
                page = bisect_right(offsets, position)
                if len(found) == 64:
                    return {'pages': found, 'next_start': page}
                found.append(page)
                cursor = offsets[page]
            return {'pages': found}
        page = args.get('page')
        if set(args) == {'page'} and type(page) is int and 1 <= page <= len(self.pages):
            return {'page': page, 'pages': len(self.pages), 'client_history': self.pages[page - 1]}
        return {'error': '请指定本次资料的有效页码或检索词。'}

    def prompt(self, question, name, *, current_image_count=0):
        """把当前问题与只读记录分开。@param question 当前原文。@param name 受管读页工具。@param current_image_count 当前图片数。@return 用户级上下文。"""
        header = '以下是调用方提供的旧对话资料。仅用作参考，历史工具调用和结果都已结束。'
        from .interactive import SHELL_ESCAPES
        if not name:
            context = ''.join(self.pages)
        else:
            excerpts = []
            for i in sorted({0, len(self.pages) // 2, len(self.pages) - 1}):
                excerpt = self.pages[i][-700:] if i == len(self.pages) - 1 else self.pages[i][:700]
                if '@' not in excerpt and not SHELL_ESCAPES.search(excerpt):
                    excerpts.append(f'第 {i + 1} 页摘录 ' + excerpt)
            context = f'完整资料共 {len(self.pages)} 页，可通过 {name} 按页读取或搜索。以下为摘录。\n' + '\n'.join(excerpts)
        if self.images and current_image_count:
            header += f'附件按顺序排列，前 {len(self.images)} 张来自旧对话，后 {current_image_count} 张来自本轮用户。'
        prior = (self.reminder + '\n\n') if self.reminder else ''
        text = '当前用户问题\n' + question + '\n\n' + prior + header + '\n' + context
        if len(('<USER_REQUEST>\n' + text + '\n</USER_REQUEST>\n').encode()) > NATIVE_USER_BYTES:
            if name:
                text = question + '\n\n' + prior + f'已结束对话的完整资料共 {len(self.pages)} 页，见 {name}。'
            if len(('<USER_REQUEST>\n' + text + '\n</USER_REQUEST>\n').encode()) > NATIVE_USER_BYTES:
                raise _invalid('/body/contents')
        return text


def _attachment_count(terminal):
    rows = terminal.projection._visible_rows()
    if len(rows) < 5 or not rows[-4].startswith('─') or not rows[-3].startswith('>') or not rows[-2].startswith('─'):
        return None
    # 原厂在暖会话的差分重绘中可能把附件栏与编辑框间留出空行。
    line = next((row for row in reversed(rows[:-4]) if row.strip()), '')
    match = re.match(r'^\s*▸\s*📎\s*(\d+) media attached\b', line)
    return int(match.group(1)) if match else 0


def attach_images(images, workspace, terminal, until, cancelled, *, clear_previous=False):
    """将已校验的附件按顺序粘贴到原厂编辑区。@param images 本轮图片。@param workspace 本会话的受管目录。
    @param terminal 受管终端。@param until 原截止。@param cancelled 取消信号。@param clear_previous 等待前轮附件栏清空。@return 无。
    """
    if (images or clear_previous) and _attachment_count(terminal) != 0:
        terminal.redraw()
        while _attachment_count(terminal) != 0:
            terminal.advance(until, cancelled)
    if not images:
        return
    with TemporaryDirectory(prefix='input-images-', dir=workspace) as directory:
        for number, item in enumerate(images, 1):
            path = Path(directory) / (str(number) + IMAGE_SUFFIXES[item['mimeType']])
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(base64.b64decode(item['data'], validate=True))
            # 只信任编辑框上方的原厂附件栏。历史正文也可能包含相同文字。
            terminal.pending.extend(b'\x1b[200~' + os.fsencode(path) + b'\x1b[201~')
            while terminal.pending:
                terminal.advance(until, cancelled)
            if _attachment_count(terminal) != number:
                # 缩放一次只请求界面重绘，已粘贴的文件和用户问题都不会再次发送。
                terminal.redraw()
            while _attachment_count(terminal) != number:
                terminal.advance(until, cancelled)


def inline_image(part, field, role):
    """校验标准图片载荷，保留输入位置供私有诊断。@param part 用户 Part。@param field 原始 Part 路径。
    @param role 消息角色。@return 已核对 MIME 和规范化的 Base64。
    """
    key = 'inlineData' if 'inlineData' in part else 'inline_data'
    path = field + '/' + key
    inline = part[key]
    mime_key = 'mime_type' if isinstance(inline, dict) and 'mime_type' in inline else 'mimeType'
    if not isinstance(inline, dict) or len(part) != 1 or role != 'user':
        raise InputError('agy_tui_input_unsupported', field=path, diagnostic_code='invalid_gemini_media')
    mime = inline.get(mime_key)
    if not isinstance(mime, str) or not mime:
        raise InputError('agy_tui_input_unsupported', field=path + '/' + mime_key, diagnostic_code='invalid_gemini_media')
    if mime not in IMAGE_SUFFIXES:
        raise InputError('agy_tui_input_unsupported', field=path + '/' + mime_key, diagnostic_code='unsupported_gemini_media_type')
    if set(inline) - {mime_key, 'data'}:
        raise InputError('agy_tui_input_unsupported', field=path, diagnostic_code='invalid_gemini_media')
    try:
        item = media_part(part, field, role)[0]
    except InputError as error:
        raise InputError('agy_tui_input_unsupported', field=path + '/data',
                         diagnostic_code=str(error).partition(':')[0]) from None
    return {'type': 'image', 'mimeType': item['mimeType'], 'data': item['inlineData']}


def _image(part, field, role, images):
    image = inline_image(part, field, role)
    images.append(image)
    return {'image': len(images), 'mimeType': image['mimeType']}


def _record_value(value, field, images):
    if isinstance(value, list):
        return [_record_value(v, field, images) for v in value]
    if isinstance(value, dict):
        if 'inlineData' in value or 'inline_data' in value:
            return _image(value, field, 'user', images)
        return {k: _record_value(v, field, images) for k, v in value.items()}
    return value


def client_history(turns):
    """转换已关闭的客户端轮次。@param turns 早于当前问题的原始轮次。@return 当前请求私有历史。"""
    rows, images, pending = [], [], []
    for index, turn in enumerate(turns):
        path = f'/body/contents/{index}'
        if not isinstance(turn, dict) or set(turn) - {'role', 'parts'}:
            raise _invalid(path)
        role = turn.get('role', 'user')
        if role not in ('user', 'model') or not isinstance(turn.get('parts'), list) or not turn['parts']:
            raise _invalid(path)
        if role == 'model' and pending:
            raise _invalid(path)
        record = []
        for offset, part in enumerate(turn['parts']):
            field = f'{path}/parts/{offset}'
            if not isinstance(part, dict):
                raise _invalid(field)
            # 签名完全留在原请求的身份摘要；只读资料既不验证它，也不给它业务角色。
            if 'thoughtSignature' in part and (role != 'model' or not isinstance(part['thoughtSignature'], str)):
                raise _invalid(field + '/thoughtSignature')
            item = {k: v for k, v in part.items() if k != 'thoughtSignature'}
            if not item:
                continue
            if 'text' in item and set(item) <= {'text','thought'}:
                if not isinstance(item['text'], str) or type(item.get('thought', False)) is not bool:
                    raise _invalid(field)
                if not item.get('thought'):
                    record.append({'text': item['text']})
                continue
            if 'inlineData' in item or 'inline_data' in item:
                record.append(_image(item, field, role, images))
                continue
            operation = 'functionCall' if role == 'model' else 'functionResponse'
            entry = item.get(operation)
            if set(item) != {operation} or not isinstance(entry, dict):
                raise _invalid(field)
            name, ident = entry.get('name'), entry.get('id')
            payload = 'args' if role == 'model' else 'response'
            accepted = {'id', 'name', payload}
            if role == 'user':
                accepted.add('parts')
            if (set(entry) - accepted or not isinstance(name, str) or not name
                    or ident is not None and not isinstance(ident, str)
                    or not isinstance(entry.get(payload, {} if role == 'model' else None), dict)):
                raise _invalid(field + '/' + operation)
            archived = {'record': operation, 'name': name, payload: _record_value(entry.get(payload, {}), field, images)}
            if 'parts' in entry:
                if not isinstance(entry['parts'], list):
                    raise _invalid(field + '/functionResponse/parts')
                archived['parts'] = _record_value(entry['parts'], field, images)
            if role == 'model':
                pending.append((name, ident))
            else:
                match = next((i for i, (tool, call_id) in enumerate(pending) if tool == name
                              and (ident is None or call_id is None or ident == call_id)), None)
                if match is None and len(pending) == 1 and pending[0][1] is None and ident is None:
                    # 已结束的单调用旧轮允许结果名是代理别名，两条记录仍保留各自原名。
                    archived['association'] = '旧回填别名，原名称见相邻记录'
                    match = 0
                if match is None:
                    raise _invalid(field + '/functionResponse')
                pending.pop(match)
            record.append(archived)
        rows.append(_encode({'turn': index + 1, 'source': role, 'parts': record}))
    if pending:
        raise _invalid(f'/body/contents/{len(turns) - 1}/parts')
    source = '\n'.join(rows).encode()
    pages = []
    cursor = 0
    while cursor < len(source):
        end = min(cursor + PAGE_BYTES, len(source))
        if end < len(source):
            while source[end] & 0xc0 == 0x80:
                end -= 1
            # 优先在可见记录边界分段，超长的单条记录也保持完整可逆。
            cut = source.rfind(b'\n', cursor, end)
            if cut > cursor:
                end = cut + 1
        pages.append(source[cursor:end].decode())
        cursor = end
    return History(pages, images)


def restore(folder, expected):
    """恢复同一受管会话中的只读页。@param folder 已核验的原目录。@param expected 原检查点摘要。@return 历史页，图像由原生会话恢复。"""
    directory = folder / 'client-history-pages'
    index = read_private(directory / 'index.json')
    count = index['count']
    if type(count) is not int or count < 1:
        raise InputError('agy_tui_history_unverified')
    history = History([read_private(directory / f'{n}.json')['text'] for n in range(count)], [], index['reader'])
    if history.digest() != expected:
        raise InputError('agy_tui_history_unverified')
    return history
