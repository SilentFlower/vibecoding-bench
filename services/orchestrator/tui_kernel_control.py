"""控制端与私有执行节点共用的 V2 内核目录操作。"""

from base64 import b64decode
import os

import tui_kernel_catalog as catalog

KERNEL_OPERATIONS = frozenset({'tui-kernel-releases', 'tui-kernel-install', 'tui-kernel-activate', 'tui-kernel-rollback'})


def node_input_limit(operation: str) -> int:
    """确定受信节点协议的请求上限。@param operation 固定操作名。@return 允许的字节数。"""
    if operation == 'tui-kernel-install':
        from tui_kernel_delivery import MAX_PACKAGE_BYTES
        return 4 * ((MAX_PACKAGE_BYTES + 2) // 3) + 1024
    return 2 * 1024 * 1024


def _prepare_root():
    root = catalog.ROOT
    try:
        root.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        # 节点控制进程的 umask 为 077；只有新建的制品专用目录需要向 sender 开放读取。
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o755)
        finally:
            os.close(fd)
    catalog._trusted(root, directory=True)
    if root.stat().st_mode & 0o005 != 0o005:
        raise ValueError('内核目录需要允许账号读取')


def kernel_operation(action: str, body: dict, package: bytes | None = None) -> dict:
    """操作本控制进程所属的目录。@param action 固定操作。@param body 摘要或 CAS 条件。@param package 上传原文。@return 实际结果。"""
    if action == 'releases' and not body:
        versions = catalog.available()['versions']
        return {**catalog.selection(), 'versions': versions, 'abi': catalog.ABI}
    if action == 'install' and set(body) == {'expected'} and package is not None:
        from tui_kernel_delivery import install_tui_kernel
        _prepare_root()
        installed = install_tui_kernel(package, body['expected'])
        return {'installed': installed.name, **catalog.selection()}
    if action in ('activate', 'rollback') and set(body) == {'expected', 'target'}:
        if any(not isinstance(v, str) or not catalog.IDENTIFIER.fullmatch(v) for v in body.values()):
            raise ValueError('内核版本摘要格式无效')
        return catalog.change(action, body['expected'], body['target'])
    raise ValueError('内核操作参数无效')


def node_kernel_operation(operation: str, payload: dict, node_key: str, deployment: str) -> dict:
    """核对原节点归属后执行。@param operation 私有固定动作。@param payload 受限字段。@param node_key 本节点。@param deployment 本部署。@return 节点回执。"""
    if (operation not in KERNEL_OPERATIONS or payload.pop('node_key', None) != node_key
            or payload.pop('deployment', None) != deployment):
        raise ValueError('内核操作的目标节点或部署已变化')
    package = None
    if operation == 'tui-kernel-install':
        encoded = payload.pop('package', None)
        if not isinstance(encoded, str):
            raise ValueError('内核包缺少传输内容')
        package = b64decode(encoded, validate=True)
    result = kernel_operation(operation.removeprefix('tui-kernel-'), payload, package)
    return {'protocol': 1, 'node_key': node_key, 'kernel': result}
