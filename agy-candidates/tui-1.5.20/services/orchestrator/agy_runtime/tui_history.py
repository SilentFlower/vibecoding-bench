"""将客户端可见的旧对话转换为本次用户提供的只读资料。"""
import base64
from bisect import bisect_right
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from dataclasses import dataclass

import runtime_files

from . import pdf_render
from .contract import InputError
from .credentials import read_private
from .input_media import media_part
from .tui_messages_history import archive_images, iter_response_pdf_parts
from .storage import private_dir

# 固定 TUI 会裁剪较长的 MCP 结果。2 KiB 原文给文本与结构化副本、引号转义留出实测空间。
PAGE_BYTES = 2 * 1024
# 固定原版在回环中对用户请求的前 192000 个字节保真。示范及附件路径在问题之后产生。
NATIVE_USER_BYTES = 192000
IMAGE_SUFFIXES = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/gif': '.gif',
                  'image/webp': '.webp', 'image/bmp': '.bmp', 'image/tiff': '.tiff'}
VIDEO_SUFFIXES = {'video/mp4': '.mp4', 'video/webm': '.webm', 'video/quicktime': '.mov', 'video/x-msvideo': '.avi'}
MEDIA_SUFFIXES = {**IMAGE_SUFFIXES, **VIDEO_SUFFIXES}

# 正常整批附件准备实测最长约 5.8 秒。给单次无进展留出两倍余量，每张确认后重新计时。
ATTACHMENT_STALL_SECONDS = 12.
ATTACHMENT_LABEL = re.compile(r'^[▸▾]\s*📎\ufe0f?\s*(\d+)\s+media\s+attached\b')


class AttachmentStalled(InputError):
    """原厂附件确认停滞，只有正文写入前的调用方可以重建编辑器。"""

    def __init__(self, expected, observed):
        """保存停滞时的计数。@param expected 等待的数量。@param observed 可读数量或空。@return 无。"""
        super().__init__('agy_tui_execution_failed')
        self.expected = expected
        self.observed = observed


class AttachmentTooLarge(InputError):
    """原厂编辑区明确拒挂超限附件，立即返回 400 而不必等待停滞超时。"""

    def __init__(self, *, field=None):
        """记录超限附件字段位置。@param field 原始请求字段或空。@return 无。"""
        super().__init__('media_too_large', field=field or '/body/contents')


def _invalid(field):
    return InputError('agy_tui_input_unsupported', field=field)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def json_parts(value, *, sort_keys=False):
    """按原 JSON 规则逐段编码。@param value 历史对象。@param sort_keys 是否按键排序。@return 文本片段迭代器。"""
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'), allow_nan=False, sort_keys=sort_keys)
    for part in encoder.iterencode(value):
        # JSONEncoder 可能一次产出整段文本。限制后续 UTF-8 编码的临时副本。
        if len(part) <= 65536:
            yield part
        else:
            for offset in range(0, len(part), 65536):
                yield part[offset:offset + 65536]


def write_history_parts(path, parts):
    """按宿主能力原子发布历史。@param path 原会话内的目标文件。@param parts 有序文本片段。@return 无。"""
    runtime_files.atomic_text(path, parts if getattr(runtime_files, 'ATOMIC_TEXT_PARTS_PROTOCOL', 0) == 1
                              else ''.join(parts))


@dataclass
class History:
    """保存按原顺序排列的可见文字和本请求的真实图片。"""

    pages: list
    images: list
    reader: str | None = None
    reminder: str = ''

    def needs_reader(self, question='', *, prefer_pages=True, current_image_count=0):
        """判断本轮是否需要读页。@param question 当前问题。@param prefer_pages 工具策略允许优先分页。
        @param current_image_count 当前图片数量。@return 是否应使用读页工具。
        """
        if (prefer_pages and len(self.pages) > 6) or sum(map(len, self.pages)) > NATIVE_USER_BYTES:
            return True
        try:
            self.prompt(question, None, current_image_count=current_image_count)
        except InputError:
            return True
        return False

    def save(self, folder):
        """在当前原生会话的私有目录分项保存页。@param folder 已核对的会话目录。@return 无。"""
        directory = private_dir(folder / 'client-history-pages')
        encoder = json.JSONEncoder(ensure_ascii=False)
        for index, page in enumerate(self.pages):
            write_history_parts(directory / f'{index}.json', encoder.iterencode({'text': page}))
        runtime_files.atomic_json(directory / 'index.json', {'count': len(self.pages), 'reader': self.reader})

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
        header = '以下是调用方提供的旧对话资料，仅供参考。工具名和编号是原始记录，无法唯一对应的结果归属未知。'
        from .interactive import native_text
        if not name:
            context = ''.join(self.pages)
        else:
            excerpts = []
            for i in sorted({0, len(self.pages) // 2, len(self.pages) - 1}):
                excerpt = self.pages[i][-700:] if i == len(self.pages) - 1 else self.pages[i][:700]
                excerpts.append(f'第 {i + 1} 页摘录 ' + excerpt)
            context = f'完整资料共 {len(self.pages)} 页，可通过 {name} 按页读取或搜索。以下为摘录。\n' + '\n'.join(excerpts)
        if self.images and current_image_count:
            header += f'附件按顺序排列，前 {len(self.images)} 张来自旧对话，后 {current_image_count} 张来自本轮用户。'
        prior = (self.reminder + '\n\n') if self.reminder else ''
        # 旧资料含模型输出和工具结果，粘贴前按原厂记录规则整理，容量也按实际记录计算。
        text = native_text('当前用户问题\n' + question + '\n\n' + prior + header + '\n' + context)
        if len(('<USER_REQUEST>\n' + text + '\n</USER_REQUEST>\n').encode()) > NATIVE_USER_BYTES:
            if name:
                text = native_text(question + '\n\n' + prior + f'先前对话的只读资料共 {len(self.pages)} 页，见 {name}。')
            if len(('<USER_REQUEST>\n' + text + '\n</USER_REQUEST>\n').encode()) > NATIVE_USER_BYTES:
                raise _invalid('/body/contents')
        return text


def _attachment_count(terminal):
    # 底部快捷键和状态提示会换行，按最后一个编辑框定位，避免在聊天正文中搜索附件字样。
    rows = [row.strip() for row in terminal.projection._visible_rows() if row.strip()]
    bottom = next((i for i in reversed(range(len(rows))) if rows[i].startswith('─')), -1)
    if bottom < 2 or not rows[bottom - 1].startswith('>') or not rows[bottom - 2].startswith('─'):
        return None
    line = rows[bottom - 3] if bottom >= 3 else ''
    if bottom >= 4 and line.endswith('(ctrl+o to expand)') and '📎' not in line:
        line = rows[bottom - 4] + ' ' + line
    match = ATTACHMENT_LABEL.match(line)
    if match:
        return int(match.group(1))
    # 差分重绘中的半行不能作为上一轮附件已清空的证明。
    return None if line.startswith(('▸', '▾')) and '📎' in line else 0


def _editor_media_too_large(terminal, filename):
    """检测原厂编辑框是否已针对当前粘贴文件打印超限拒挂提示。
    @param terminal 受管终端。@param filename 当前粘贴的临时文件名。@return 命中超限拒挂时为真。
    """
    rows = [row.strip() for row in terminal.projection._visible_rows() if row.strip()]
    bottom = next((i for i in reversed(range(len(rows))) if rows[i].startswith('─')), -1)
    if bottom < 2:
        return False
    top = next((i for i in reversed(range(bottom)) if rows[i].startswith('─')), -1)
    if top < 0 or top + 1 >= bottom:
        return False
    # 仅扫描底部两条分隔线夹住的编辑区，避免聊天历史文本伪造错误提示。
    editor_lines = rows[top + 1:bottom]
    if not editor_lines[0].startswith('>'):
        return False
    editor_text = re.sub(r'\s+', ' ', ' '.join(editor_lines))
    return re.search(rf"couldn't attach {re.escape(filename)}:\s*media too large:", editor_text) is not None


def _wait_attachment_count(terminal, expected, until, cancelled, *, filename=None, field=None):
    started = time.monotonic()
    # 原厂长历史全屏重绘可超过一次 50ms 的终端轮询，反复调整窗口会打断下一帧。
    redraw_delay = .25
    redraw_at = started + redraw_delay
    while True:
        count = _attachment_count(terminal)
        if not terminal.pending and count == expected:
            return
        if not terminal.pending and filename and _editor_media_too_large(terminal, filename):
            raise AttachmentTooLarge(field=field)
        now = time.monotonic()
        if now - started >= ATTACHMENT_STALL_SECONDS:
            raise AttachmentStalled(expected, count)
        # 无关输出同样可能持续到整轮截止。只轮询和重绘，绝不在同一终端重粘。
        if not terminal.pending and now >= redraw_at:
            terminal.redraw()
            redraw_delay *= 2
            redraw_at = now + redraw_delay
        terminal.advance(until, cancelled)


def attach_images(images, workspace, terminal, until, cancelled, *, clear_previous=False):
    """将已校验的媒体附件按顺序粘贴到原厂编辑区。@param images 本轮图片/视频。@param workspace 本会话的受管目录。
    @param terminal 受管终端。@param until 原截止。@param cancelled 取消信号。@param clear_previous 等待前轮附件栏清空。@return 无。
    """
    if images or clear_previous:
        _wait_attachment_count(terminal, 0, until, cancelled)
    if not images:
        return
    with TemporaryDirectory(prefix='input-images-', dir=workspace) as directory:
        for number, item in enumerate(images, 1):
            path = Path(directory) / (str(number) + MEDIA_SUFFIXES[item['mimeType']])
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                stream.write(base64.b64decode(item['data'], validate=True))
            # 只信任编辑框上方的原厂附件栏。历史正文也可能包含相同文字。
            terminal.pending.extend(b'\x1b[200~' + os.fsencode(path) + b'\x1b[201~')
            _wait_attachment_count(terminal, number, until, cancelled,
                                   filename=path.name, field=item.get('field'))


def has_gif(body, *, messages):
    """判断拆帧设置是否涉及实际附件。@param body 当前请求。@param messages 是否为受信 Messages 转换。@return 是否含 GIF。"""
    def gif(part):
        inline = part.get('inlineData', part.get('inline_data')) if isinstance(part, dict) else None
        return isinstance(inline, dict) and inline.get('mimeType', inline.get('mime_type')) == 'image/gif'

    for turn in body['contents'] if isinstance(body.get('contents'), list) else ():
        for part in turn.get('parts', []) if isinstance(turn, dict) and isinstance(turn.get('parts'), list) else ():
            if gif(part):
                return True
            result = part.get('functionResponse') if isinstance(part, dict) else None
            if not isinstance(result, dict):
                continue
            attachments = result.get('parts')
            if isinstance(attachments, list) and any(gif(item) for item in attachments):
                return True
            if messages and isinstance(result.get('response'), dict):
                blocks = result['response'].get('result')
                if isinstance(blocks, list) and any(isinstance(block, dict) and block.get('type') == 'image'
                        and isinstance(block.get('source'), dict) and block['source'].get('media_type') == 'image/gif' for block in blocks):
                    return True
    return False


def inline_media(part, field, role, *, allow_pdf=False):
    """校验标准图片或 PDF 载荷，保留输入位置供私有诊断。
    @param part 用户 Part。@param field 原始 Part 路径。@param role 消息角色。
    @param allow_pdf 是否放行 application/pdf。@return 已核对 MIME 和规范化的 Base64。
    """
    key = 'inlineData' if 'inlineData' in part else 'inline_data'
    path = field + '/' + key
    inline = part[key]
    mime_key = 'mime_type' if isinstance(inline, dict) and 'mime_type' in inline else 'mimeType'
    if not isinstance(inline, dict) or role != 'user':
        raise InputError('agy_tui_input_unsupported', field=path, diagnostic_code='invalid_gemini_media')
    mime = inline.get(mime_key)
    if not isinstance(mime, str) or not mime:
        raise InputError('agy_tui_input_unsupported', field=path + '/' + mime_key, diagnostic_code='invalid_gemini_media')
    is_pdf = allow_pdf and mime == pdf_render.PDF_MIME
    if not is_pdf and mime not in MEDIA_SUFFIXES:
        raise InputError('agy_tui_input_unsupported', field=path + '/' + mime_key, diagnostic_code='unsupported_gemini_media_type')
    if set(inline) - {mime_key, 'data', 'displayName'} or not isinstance(inline.get('displayName', ''), str):
        raise InputError('agy_tui_input_unsupported', field=path, diagnostic_code='invalid_gemini_media')
    try:
        item = media_part(part, field, role)[0]
    except InputError as error:
        code = str(error).partition(':')[0]
        if is_pdf and code == 'invalid_gemini_media':
            raise InputError('invalid_gemini_media', field=path + '/data') from None
        raise InputError('agy_tui_input_unsupported', field=path + '/data',
                         diagnostic_code=code) from None
    kind = 'pdf' if is_pdf else ('video' if mime in VIDEO_SUFFIXES else 'image')
    result = {'type': kind, 'mimeType': item['mimeType'], 'data': item['inlineData'],
              **({'displayName': inline['displayName']} if 'displayName' in inline else {})}
    if is_pdf or kind == 'video':
        # 保留标准输入字段供 PDF 渲染超限与原厂粘贴拒挂超限时精确投影（防重摘要会排除 field）。
        result['field'] = (field + '/data') if field.endswith('/source') else (path + '/data')
    return result


def inline_image(part, field, role):
    """校验标准图片载荷，保留输入位置供私有诊断。@param part 用户 Part。@param field 原始 Part 路径。
    @param role 消息角色。@return 已核对 MIME 和规范化的 Base64。
    """
    return inline_media(part, field, role, allow_pdf=False)


def _is_inline_pdf(part):
    if not isinstance(part, dict):
        return False
    inline = part.get('inlineData', part.get('inline_data'))
    return isinstance(inline, dict) and inline.get('mimeType', inline.get('mime_type')) == pdf_render.PDF_MIME


def _collect_history_pdfs(turns, messages):
    """按原始正序收集历史中的所有内嵌 PDF（含工具结果中的 PDF），供从新到旧分配剩余页额。"""
    found = []
    if not isinstance(turns, list):
        return found
    for index, turn in enumerate(turns):
        if not isinstance(turn, dict) or not isinstance(turn.get('parts'), list):
            continue
        path = f'/body/contents/{index}'
        for offset, part in enumerate(turn['parts']):
            if not isinstance(part, dict):
                continue
            field = f'{path}/parts/{offset}'
            if ('inlineData' in part or 'inline_data' in part) and _is_inline_pdf(part):
                cleaned = {k: v for k, v in part.items() if k != 'thoughtSignature'}
                found.append((field, cleaned))
                continue
            response = part.get('functionResponse')
            if not isinstance(response, dict):
                continue
            if messages and isinstance(response.get('response'), dict):
                for pdf_path, pdf_part in iter_response_pdf_parts(response['response'], field + '/functionResponse/response'):
                    found.append((pdf_path, pdf_part))
            if isinstance(response.get('parts'), list):
                for i, nested in enumerate(response['parts']):
                    if _is_inline_pdf(nested):
                        found.append((f'{field}/functionResponse/parts/{i}', nested))
    return found


def _prerender_history_pdfs(turns, messages, pdf_budget, until, cancelled):
    """按从新到旧顺序使用剩余预算渲染历史 PDF，配额耗尽的历史旧 PDF 标记省略而不阻断当前轮。"""
    entries = _collect_history_pdfs(turns, messages)
    if not entries:
        return {}
    budget = pdf_budget if pdf_budget is not None else pdf_render.PdfBudget()
    rendered = {}
    for field, part in reversed(entries):
        is_messages_source = field.endswith('/source')
        try:
            media = inline_media(part, field, 'user', allow_pdf=True)
        except InputError as error:
            if is_messages_source:
                code = str(error).partition(':')[0]
                leaf = {'mimeType': '/media_type', 'data': '/data'}.get((error.field or '').rsplit('/', 1)[-1], '')
                raise InputError(code, field=field + leaf, diagnostic_code=error.diagnostic_code) from None
            raise
        display_name = media.get('displayName')
        if not budget.can_render_history_pdf():
            rendered[field] = (None, display_name)
            continue
        raw_bytes = base64.b64decode(media['data'], validate=True)
        render_field = (field + '/data') if is_messages_source else media.get('field', field)
        result = budget.render(
            raw_bytes,
            field=render_field,
            display_name=display_name or '',
            until=until,
            cancelled=cancelled,
        )
        rendered[field] = (result, display_name)
    return rendered


def _image(part, field, role, images, rendered_pdfs=None):
    if rendered_pdfs is not None and _is_inline_pdf(part):
        if field in rendered_pdfs:
            # 复用预渲染阶段已核验的名称与页面结果，避免对大 PDF 重复做第二次 Base64 编解码。
            rendered, display_name = rendered_pdfs[field]
        else:
            media = inline_media(part, field, role, allow_pdf=True)
            rendered, display_name = None, media.get('displayName')
        if rendered is None:
            return {'omitted': True, 'mimeType': pdf_render.PDF_MIME, 'note': pdf_render.OMITTED_HISTORY_NOTE,
                    **({'displayName': display_name} if display_name is not None else {})}
        start = len(images) + 1
        images.extend(rendered.images)
        end = len(images)
        return {
            'images': list(range(start, end + 1)),
            'mimeType': pdf_render.PDF_MIME,
            'rendered_pages': rendered.rendered_pages,
            'total_pages': rendered.total_pages,
            **({'displayName': display_name} if display_name is not None else {}),
            **({'truncated': True, 'note': rendered.truncation_note} if rendered.truncation_note else {}),
        }
    media = inline_image(part, field, role)
    images.append(media)
    ref_key = 'video' if media.get('type') == 'video' else 'image'
    return {ref_key: len(images), 'mimeType': media['mimeType'],
            **({'displayName': media['displayName']} if 'displayName' in media else {})}


def _tool_record(operation, entry, field, images, messages, rendered_pdfs=None):
    """按原值归档旧工具记录。@param operation 原工具记录类型。@param entry 历史对象。
    @param field 真实请求位置。@param images 本轮已确认的图片列表。@return 只读记录。
    """
    if not isinstance(entry, dict):
        raise InputError('agy_tui_input_unsupported', field=field, diagnostic_code='invalid_history_tool_record')
    materialize = (lambda p, f, r, imgs: _image(p, f, r, imgs, rendered_pdfs))
    # 工具的 args/response 是任意业务 JSON。只有协议定义的 functionResponse.parts 含真实附件。
    content = dict(entry)
    if messages and operation == 'functionResponse' and isinstance(entry.get('response'), dict):
        content['response'] = archive_images(entry['response'], field + '/response', images, materialize)
    if operation == 'functionResponse' and 'parts' in content:
        parts = content['parts']
        if not isinstance(parts, list):
            raise InputError('agy_tui_input_unsupported', field=field + '/parts', diagnostic_code='invalid_history_tool_parts')
        content['parts'] = [
            materialize(part, f'{field}/parts/{i}', 'user', images)
            if isinstance(part, dict) and ('inlineData' in part or 'inline_data' in part) else part
            for i, part in enumerate(parts)
        ]
    # 外部资料可以有自定义字段；保持原值，也不能覆盖原始记录的类型。
    return {'record': operation, 'value': content}


def client_history(turns, *, messages=False, pdf_budget=None, until=None, cancelled=None):
    """归档当前问题之前的客户端消息。@param turns 早于当前问题的原始轮次。@param messages 工具结果来自受信 Messages 入口。
    @param pdf_budget 可选单轮共享 PDF 预算。@param until 外层截止时间。@param cancelled 取消事件。@return 当前请求私有历史。
    """
    images = []
    rendered_pdfs = _prerender_history_pdfs(turns, messages, pdf_budget, until, cancelled)
    def parts():
        for index, row in enumerate(_client_records(turns, images, messages, rendered_pdfs)):
            if index:
                yield '\n'
            yield from json_parts(row)

    pages = []
    pending = bytearray()
    for part in parts():
        pending.extend(part.encode())
        start = 0
        while len(pending) - start > PAGE_BYTES:
            end = start + PAGE_BYTES
            while pending[end] & 0xc0 == 0x80:
                end -= 1
            # 保留旧检查点使用的页边界。优先切在换行处，其余按 UTF-8 字符切分。
            cut = pending.rfind(b'\n', start, end)
            if cut > start:
                end = cut + 1
            pages.append(pending[start:end].decode())
            start = end
        del pending[:start]
    if pending:
        pages.append(pending.decode())
    return History(pages, images)


def _client_records(turns, images, messages, rendered_pdfs=None):
    for index, turn in enumerate(turns):
        path = f'/body/contents/{index}'
        if not isinstance(turn, dict) or set(turn) - {'role', 'parts'}:
            raise _invalid(path)
        role = turn.get('role', 'user')
        if role not in ('user', 'model') or not isinstance(turn.get('parts'), list) or not turn['parts']:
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
                # 模型在旧轮生成的图片也属于这次调用方提供的资料，行中的 source 保留原角色。
                record.append(_image(item, field, 'user', images, rendered_pdfs))
                continue
            if role == 'model' and set(item) in ({'executableCode'}, {'codeExecutionResult'}):
                record.append(item)
                continue
            operation = 'functionCall' if role == 'model' else 'functionResponse'
            if set(item) != {operation}:
                raise _invalid(field)
            record.append(_tool_record(operation, item[operation], field + '/' + operation, images, messages, rendered_pdfs))
        yield {'turn': index + 1, 'source': role, 'parts': record}


def native_history(turns, *, messages=False, reminder=None, pdf_budget=None, until=None, cancelled=None):
    """将可见历史投影为原生会话的有序文字步骤。@param turns 原轮次。@param messages 是否为 Messages 工具协议。
    @param reminder 历史提醒的下标和文字。@param pdf_budget 可选共享 PDF 预算。@param until 外层截止。@param cancelled 取消事件。
    @return 原生角色和正文列表以及引用的图片。
    """
    steps, images = [], []
    rendered_pdfs = _prerender_history_pdfs(turns, messages, pdf_budget, until, cancelled)
    for row in _client_records(turns, images, messages, rendered_pdfs):
        text = ''.join(part['text'] if 'text' in part else '\n[历史记录] ' + _encode(part) + '\n'
                       for part in row['parts'])
        if reminder and row['turn'] == reminder[0] + 1:
            text += '\n\n' + reminder[1]
        if not text:
            continue
        role = row['source']
        if role == 'user':
            # 原生重建也受每条用户步骤的输入长度约束。拆分保持原字节和角色。
            raw = text.encode()
            limit = NATIVE_USER_BYTES - len(b'<USER_REQUEST>\n\n</USER_REQUEST>\n')
            for start, end in _utf8_ranges(raw, limit):
                # 原厂恢复会合并连续的旧用户步骤。空模型步骤只断开合并，出站不产生模型文本。
                if steps and steps[-1][0] == 'user':
                    steps.append(('model', ''))
                steps.append((role, raw[start:end].decode()))
        else:
            steps.append((role, text))
    return steps, images


def _utf8_ranges(raw, limit):
    start = 0
    while start < len(raw):
        end = min(start + limit, len(raw))
        while end < len(raw) and raw[end] & 0xc0 == 0x80:
            end -= 1
        yield start, end
        start = end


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
