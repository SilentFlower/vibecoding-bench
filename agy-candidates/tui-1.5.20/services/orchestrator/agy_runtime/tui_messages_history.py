"""将 Messages 工具结果中的标准图像块投影为冷导入的真实附件。"""
from .contract import InputError


def archive_images(response, field, images, materialize):
    """仅复制有图像的结果，保持公共回执和会话前缀的原始表示。
    @param response Messages 投影后的工具结果。@param field 工具结果字段位置。
    @param images 本轮附件。@param materialize 已有的媒体校验与登记函数。@return 只读结果副本。
    """
    blocks = response.get('result')
    if not isinstance(blocks, list):
        return response
    archived = None
    for index, block in enumerate(blocks):
        if not isinstance(block, dict) or block.get('type') != 'image':
            continue
        source = block.get('source')
        if not isinstance(source, dict) or source.get('type') != 'base64':
            continue
        path = f'{field}/result/{index}/source'
        part = {'inlineData': {'mimeType': source.get('media_type'), 'data': source.get('data')}}
        try:
            reference = materialize(part, path, 'user', images)
        except InputError as error:
            leaf = {'mimeType': '/media_type', 'data': '/data'}.get((error.field or '').rsplit('/', 1)[-1], '')
            raise InputError('agy_tui_input_unsupported', field=path + leaf,
                             diagnostic_code=error.diagnostic_code) from None
        if archived is None:
            archived = list(blocks)
        # 原图只送一次，保留文字块位置、图像说明与其他业务属性。
        archived[index] = {**block, 'source': {**{key: value for key, value in source.items() if key != 'data'},
                                              'type': 'attachment', **reference}}
    return response if archived is None else {**response, 'result': archived}
