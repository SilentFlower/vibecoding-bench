"""校验发送器实际加载的受管适配包身份。"""
import hashlib
import json
from pathlib import Path

from .storage import digest

OFFICIAL_GENERATE = 'agy_official_generate'
INTERACTIVE = 'agy_tui'
OFFICIAL_BACKENDS = {OFFICIAL_GENERATE: 1, INTERACTIVE: 2}


def manifest_digest(value):
    """用固定编码计算适配包修订。@param value 包清单。@return SHA256。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def installed_revision(expected, backend, module_paths):
    """核对实际导入模块及登记修订。@param expected 已选摘要。@param backend 启动后端。
    @param module_paths 实际导入的关键模块。@return 已核验摘要或空。
    """
    if expected is None:
        return None
    folder = Path(__file__).resolve().parent
    receipt = json.loads((folder.parent / 'kernel.json').read_bytes())
    if (receipt['backend'] != backend or receipt['protocol_version'] != OFFICIAL_BACKENDS[backend]
            or folder.parent.name != expected or manifest_digest(receipt) != expected):
        raise ValueError('AGY 实际适配包身份失配')
    for module in (__file__, *module_paths, folder / 'adapter.json'):
        path = Path(module).resolve()
        if path.parent != folder or digest(path) != receipt['files'].get(path.name):
            raise ValueError('AGY 实际加载模块与适配包不一致')
    return expected
