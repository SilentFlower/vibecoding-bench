"""供账号内核验包与系统更新合同共用的严格有界 JSON 解码工具。"""
from __future__ import annotations

import json

MANIFEST_LIMIT = 131072


def strict_json(raw: bytes, limit: int = MANIFEST_LIMIT) -> dict:
    """解码完整、有界且字段唯一的 JSON 对象。

    :param raw: 完整原字节。
    :param limit: 原字节上限。
    :return: 对象；重复字段、非法数值或类型抛出 ValueError。
    """
    def unique(items):
        value = dict(items)
        if len(value) != len(items):
            raise ValueError('更新合同包含重复字段')
        return value

    def invalid_number(value):
        raise ValueError('更新合同包含非法数值')

    if not isinstance(raw, bytes) or len(raw) > limit:
        raise ValueError('更新合同超过大小限制')
    try:
        value = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number)
    except (UnicodeError, RecursionError, json.JSONDecodeError) as error:
        raise ValueError('更新合同不是完整 JSON') from error
    if not isinstance(value, dict):
        raise ValueError('更新合同必须为对象')
    return value
