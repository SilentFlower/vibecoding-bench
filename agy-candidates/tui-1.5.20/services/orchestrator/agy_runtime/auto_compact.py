"""账号级 AGY 自动压缩阈值，与网关保存规则保持一致。"""
import re

from .contract import InputError

ENVIRONMENT = 'AGY_CLI_AUTO_COMPACT_OVERRIDE'
# 原厂 1.5.20 接受 token 数、K/M 简写和百分比。网关保存时已统一大写，这里只接收规范形式。
PATTERN = re.compile(r'[1-9][0-9]{0,7}|(?:0|[1-9][0-9]{0,4})(?:\.[0-9]{1,3})?[KM]|(?:[1-9][0-9]?|100)%')


def normalize(value):
    """核对私有信封携带的阈值。@param value 网关冻结的账号设置，省略时为 None。
    @return 规范阈值，空串表示沿用原厂默认。
    """
    if value is None:
        return ''
    # 简写的数值部分须为正，`0K`、`0.0M` 与关闭压缩无关，只会让原厂按无效值处理。
    if (not isinstance(value, str) or not PATTERN.fullmatch(value)
            or value[-1] in 'KM' and float(value[:-1]) <= 0):
        raise InputError('invalid_auto_compact_override')
    return value
