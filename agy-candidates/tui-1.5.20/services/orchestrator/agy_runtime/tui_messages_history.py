"""将 Messages 工具结果中的标准图像与 PDF 文档块投影为冷导入或热 steer 的真实附件。"""
import base64

from . import pdf_render
from .contract import InputError

_PASSTHROUGH_ERROR_CODES = frozenset((
    'invalid_gemini_media',
    'unsupported_gemini_media_type',
    'pdf_conversion_limit',
    'media_too_large',
    'agy_pdf_renderer_unavailable',
    'request_cancelled',
    'request_deadline_exceeded',
))


def _block_media_part(block, field):
    """识别 Messages tool_result 中的标准 base64 图片、视频或 PDF 文档块并构造成统一 inlineData。
    @param block 工具结果内容块。@param field 当前块字段路径。@return (part字典, source字典, source路径) 或 None。
    """
    if not isinstance(block, dict):
        return None
    kind = block.get('type')
    source = block.get('source')
    if not isinstance(source, dict) or source.get('type') != 'base64':
        return None
    if kind in ('image', 'video'):
        part = {'inlineData': {'mimeType': source.get('media_type'), 'data': source.get('data')}}
        return part, source, f'{field}/source'
    if kind == 'document':
        from . import tui_history

        media_type = source.get('media_type')
        if media_type == pdf_render.PDF_MIME or media_type in tui_history.MEDIA_SUFFIXES:
            inline = {'mimeType': media_type, 'data': source.get('data')}
            title = block.get('title')
            if isinstance(title, str) and title:
                inline['displayName'] = title
            return {'inlineData': inline}, source, f'{field}/source'
    return None


def iter_response_pdf_parts(response, field):
    """列举 Messages 工具结果中所有 base64 PDF 文档块的路径与构造后的 part，供历史预渲染配额使用。
    @param response Messages 投影后的工具结果。@param field 工具结果字段路径。@return (source路径, part字典) 迭代器。
    """
    blocks = response.get('result')
    if not isinstance(blocks, list):
        return
    for index, block in enumerate(blocks):
        matched = _block_media_part(block, f'{field}/result/{index}')
        if matched is None:
            continue
        part, _, path = matched
        if part['inlineData'].get('mimeType') == pdf_render.PDF_MIME:
            yield path, part


def archive_images(response, field, images, materialize):
    """仅复制含图像或 PDF 的结果，保持公共回执和会话前缀的原始表示。
    @param response Messages 投影后的工具结果。@param field 工具结果字段位置。
    @param images 本轮附件。@param materialize 已有的媒体校验与登记函数。@return 只读结果副本。
    """
    blocks = response.get('result')
    if not isinstance(blocks, list):
        return response
    archived = None
    for index, block in enumerate(blocks):
        matched = _block_media_part(block, f'{field}/result/{index}')
        if matched is None:
            continue
        part, source, path = matched
        try:
            reference = materialize(part, path, 'user', images)
        except InputError as error:
            code = str(error).partition(':')[0]
            leaf = {'mimeType': '/media_type', 'data': '/data'}.get((error.field or '').rsplit('/', 1)[-1], '')
            if code in _PASSTHROUGH_ERROR_CODES:
                target_field = None if code in ('agy_pdf_renderer_unavailable', 'request_cancelled', 'request_deadline_exceeded') else (path + leaf)
                raise InputError(code, field=target_field, diagnostic_code=error.diagnostic_code) from None
            raise InputError('agy_tui_input_unsupported', field=path + leaf,
                             diagnostic_code=error.diagnostic_code) from None
        if archived is None:
            archived = list(blocks)
        # 原附件只送一次，保留文字块位置、说明与其他业务属性。
        archived[index] = {**block, 'source': {**{key: value for key, value in source.items() if key != 'data'},
                                              'type': 'attachment', **reference}}
    return response if archived is None else {**response, 'result': archived}


def has_tool_result_media(ordered):
    """快速判断热工具回填批次的 Messages 结果中是否包含图片或 PDF 文档块。
    @param ordered 已按原调用排序的工具回填列表。@return 存在可抽取媒体块时为真。
    """
    for item in ordered:
        response = item.get('response')
        if not isinstance(response, dict):
            continue
        blocks = response.get('result')
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if _block_media_part(block, '') is not None:
                return True
    return False


def extract_tool_result_media(ordered, *, until=None, cancelled=None, budget=None, contents_index=0):
    """在条件锁外抽取并渲染 Messages 热工具回填中的图片与 PDF，替换为附件编号引用并输出 steer 图像列表。
    @param ordered 有序工具回填列表。@param until 外层截止时间。@param cancelled 取消事件或空。
    @param budget 可选共享 PdfBudget。@param contents_index 本批工具结果所在消息下标。@return 新的有序工具回填列表（不原地改写输入）。
    """
    from . import tui_history

    active_budget = budget if budget is not None else pdf_render.PdfBudget()
    extracted = []
    global_count = 0
    for item_index, item in enumerate(ordered):
        response = item.get('response')
        blocks = response.get('result') if isinstance(response, dict) else None
        if not isinstance(blocks, list):
            extracted.append(item)
            continue
        archived = None
        item_images = []
        item_notes = []
        for block_index, block in enumerate(blocks):
            field = f'/body/contents/{contents_index}/parts/{item_index}/functionResponse/response/result/{block_index}'
            matched = _block_media_part(block, field)
            if matched is None:
                continue
            part, source, path = matched
            try:
                media = tui_history.inline_media(part, path, 'user', allow_pdf=True)
            except InputError as error:
                code = str(error).partition(':')[0]
                if code == 'agy_tui_input_unsupported' and error.diagnostic_code:
                    code = error.diagnostic_code
                leaf = {'mimeType': '/media_type', 'data': '/data'}.get((error.field or '').rsplit('/', 1)[-1], '')
                raise InputError(code, field=path + leaf, diagnostic_code=error.diagnostic_code) from None
            if media['type'] == 'pdf':
                raw_bytes = base64.b64decode(media['data'], validate=True)
                rendered = active_budget.render(
                    raw_bytes,
                    field=path + '/data',
                    display_name=media.get('displayName', ''),
                    until=until,
                    cancelled=cancelled,
                )
                start = global_count + 1
                item_images.extend(rendered.images)
                global_count += rendered.rendered_pages
                end = global_count
                reference = {
                    'images': list(range(start, end + 1)),
                    'mimeType': pdf_render.PDF_MIME,
                    'rendered_pages': rendered.rendered_pages,
                    'total_pages': rendered.total_pages,
                    **({'displayName': media['displayName']} if 'displayName' in media else {}),
                    **({'truncated': True} if rendered.truncation_note else {}),
                }
                if rendered.truncation_note:
                    item_notes.append(rendered.truncation_note)
            else:
                # 保留源字段路径供忙态 steer 挂图识别超限时精确投影回公开响应。
                item_images.append({**media, 'field': path + '/data'})
                global_count += 1
                ref_key = 'video' if media.get('type') == 'video' else 'image'
                reference = {
                    ref_key: global_count,
                    'mimeType': media['mimeType'],
                    **({'displayName': media['displayName']} if 'displayName' in media else {}),
                }
            if archived is None:
                archived = list(blocks)
            archived[block_index] = {
                **block,
                'source': {
                    **{key: value for key, value in source.items() if key != 'data'},
                    'type': 'attachment',
                    **reference,
                },
            }
        if archived is None:
            extracted.append(item)
        else:
            copied = {**item, 'response': {**response, 'result': archived}}
            if item_images:
                copied['_steer_images'] = item_images
            if item_notes:
                copied['_steer_notes'] = item_notes
            extracted.append(copied)
    return extracted
