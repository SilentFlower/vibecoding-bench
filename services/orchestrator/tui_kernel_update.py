"""用已核验账号镜像自带制品切换本节点的 V2 内核。"""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from uuid import UUID

from runtime_files import atomic_json, directory_fd, private_directory
from system_update_contract import strict_json
import tui_kernel_catalog as catalog
from tui_kernel_delivery import MAX_PACKAGE_BYTES, _archive_files, _install_verified

KERNEL_LABEL = 'vibebench.tui-release-kernel'
KERNEL_ROLLOUT_LABEL = 'vibebench.tui-kernel-rollout'
KERNEL_PATH = Path('/opt/flower/tui-release-kernel.zip')
KERNEL_UPDATE_SCRIPT = '/opt/flower/tui/tui_kernel_update.py'
KERNEL_TIMEOUT = 120
_HOOK = 'tui-direct-mod/hooks/engine.js'


def validate_kernel_identity(value: dict) -> dict:
    """核对镜像配置与签名构建清单共用的制品身份。@param value 制品记录。@return 核对后的记录。"""
    if (not isinstance(value, dict) or set(value) != {'abi', 'manifest_sha256', 'sha256', 'size'}
            or value['abi'] != catalog.ABI
            or any(not isinstance(value[key], str) or not catalog.IDENTIFIER.fullmatch(value[key])
                   for key in ('manifest_sha256', 'sha256'))
            or type(value['size']) is not int or not 0 < value['size'] <= MAX_PACKAGE_BYTES):
        raise ValueError('账号镜像的 V2 内核制品声明无效')
    return value


def image_kernel_identity(image: dict) -> dict | None:
    """读取已核对镜像的配套内核身份。@param image 实际 Docker 镜像观察。@return 配套制品，历史镜像为空。"""
    labels = image.get('Config', {}).get('Labels') or {}
    raw = labels.get(KERNEL_LABEL)
    if raw is None:
        return None
    if labels.get('vibebench.tui-kernel-abi') != catalog.ABI:
        raise ValueError('账号镜像的 V2 内核 ABI 无效')
    return validate_kernel_identity(strict_json(raw.encode()))


def rollout_request(original: dict, target: dict, operation: str) -> dict | None:
    """冻结节点换版所用镜像和制品。@param original 原账号镜像。@param target 目标账号镜像。@param operation 系统更新操作。@return 维护容器来源和输入。"""
    before, after = image_kernel_identity(original), image_kernel_identity(target)
    if original['Id'] == target['Id'] or (before is None and after is None):
        return None
    return {'image': target['Id'] if after else original['Id'], 'request': {
        'operation': UUID(operation).hex,
        'original_image': original['Id'],
        'target_image': target['Id'],
        'kernel': after,
    }}


def kernel_command(image: str, action: str, root: Path | None = None) -> list[str]:
    """构造节点内核维护的隔离 Docker 命令。@param image 已验证的镜像 ID。@param action 维护动作。@param root 节点制品库。@return Docker 参数。"""
    _image_key(image)
    if action not in ('verify', 'stage', 'apply', 'restore') or (action == 'verify') != (root is None):
        raise ValueError('节点内核维护参数无效')
    result = ['docker', 'run', '--rm', '-i', '--pull', 'never', '--network', 'none', '--read-only',
              '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--user', '0:0']
    if root is not None:
        if not root.is_absolute() or ':' in str(root):
            raise ValueError('节点内核目录路径无效')
        result += ['--volume', str(root) + ':' + catalog.SENDER_MOUNT + ':rw']
    return [*result, '--entrypoint', 'python3', image, '-B', KERNEL_UPDATE_SCRIPT, action]


def kernel_receipt(action: str, request: dict, raw: bytes) -> dict:
    """验证一次维护回执。@param action 维护动作。@param request 原输入。@param raw Docker 原响应。@return 已验证的节点回执。"""
    value = strict_json(raw)
    if action == 'verify' and value == {'verified': True}:
        return value
    if action != 'verify' and set(value) == {'selection'}:
        state = value['selection']
        if state is not None and (not isinstance(state, dict) or set(state) != {'active', 'previous', 'revision'}
                or not isinstance(state['active'], str) or not catalog.IDENTIFIER.fullmatch(state['active'])
                or type(state['revision']) is not int or state['revision'] < 0):
            raise ValueError('节点 V2 内核选择回执无效')
        if action != 'apply' or request['kernel'] is None or (state is not None
                and state['active'] == request['kernel']['manifest_sha256']):
            return value
    raise ValueError('节点 V2 内核维护回执无效')


def _package_files(identity: dict, source: Path) -> dict:
    validate_kernel_identity(identity)
    with source.open('rb') as stream:
        package = stream.read(identity['size'] + 1)
    if len(package) != identity['size'] or sha256(package).hexdigest() != identity['sha256']:
        raise ValueError('配套 V2 内核包与镜像声明不符')
    return _archive_files(package, identity['manifest_sha256'])


def _verify_image_kernel(identity: dict) -> None:
    _package_files(identity, KERNEL_PATH)
    _, files = catalog.verify_bundle(catalog.RELEASE_KERNEL, identity['manifest_sha256'])
    if files.get(_HOOK) != sha256((Path(KERNEL_UPDATE_SCRIPT).parent / _HOOK).read_bytes()).hexdigest():
        raise ValueError('配套 V2 内核与账号镜像直发插件不符')


def _image_key(identity: str) -> str:
    if not isinstance(identity, str) or not identity.startswith('sha256:') or not catalog.IDENTIFIER.fullmatch(identity[7:]):
        raise ValueError('节点账号镜像身份无效')
    return identity[7:]


def _selection(root: Path, directory: int, retained: Path) -> dict | None:
    try:
        return catalog.selection(root)
    except FileNotFoundError:
        if (root / 'catalog.json').exists():
            raise
        state = root / 'selection.json'
        if state.exists():
            # 旧版仅识别 catalog.json。目录已移走后中断时，收口原选择文件。
            if catalog._read(state)['active'] not in catalog._read(retained)['versions']:
                raise ValueError('节点内核目录移除记录与原选择不符')
            state.unlink()
            os.fsync(directory)
        return None


def _next_selection(current: dict | None, target: dict | None) -> dict | None:
    if target is None or current is None:
        return target
    if target['active'] == current['active']:
        return current
    return {'active': target['active'], 'previous': current['active'], 'revision': current['revision'] + 1}


def _change(root: Path, directory: int, retained: Path, current: dict | None, target: dict | None) -> dict | None:
    if current == target:
        return current
    if target is None:
        # 原先没有活动目录时按同样状态回退，制品及登记清单均保留。
        os.replace(root / 'catalog.json', retained)
        fsync_parent = directory_fd(retained.parent)
        try:
            os.fsync(fsync_parent)
        finally:
            os.close(fsync_parent)
        (root / 'selection.json').unlink(missing_ok=True)
        os.fsync(directory)
        return None
    if current is None:
        versions = catalog._read(retained)['versions']
        if target['active'] not in versions:
            raise ValueError('节点缺少待恢复的内核目录')
        catalog.verify_bundle(root / 'bundles' / target['active'], target['active'])
        atomic_json(root / 'selection.json', target, mode=0o644)
        os.replace(retained, root / 'catalog.json')
        os.fsync(directory)
        return target
    return catalog._activate(root, directory, current, target['active'])


def update_kernel(root: Path, action: str, request: dict, package_path: Path = KERNEL_PATH) -> dict:
    """在系统更新中登记、激活或恢复内核。@param root 节点制品库。@param action 维护动作。@param request 冻结的镜像与操作。@param package_path 镜像内 ZIP。@return 活动选择回执。"""
    if action not in ('stage', 'apply', 'restore'):
        raise ValueError('未知系统内核更新动作')
    key = UUID(request['operation']).hex
    original = _image_key(request['original_image'])
    target_image = _image_key(request['target_image'])
    identity = request['kernel']
    contents = _package_files(identity, package_path) if identity is not None and action != 'restore' else None
    with catalog._locked(root) as directory:
        if os.fstat(directory).st_mode & 0o005 != 0o005:
            raise ValueError('内核目录需要允许账号读取')
        records = root / 'system-updates'
        private_directory(records)
        retained = records / 'retired-catalog.json'
        journal = records / ('operation-' + key + '.json')
        saved = catalog._read(journal) if journal.exists() else None
        current = _selection(root, directory, retained)
        if saved is not None and saved['request'] != request:
            raise ValueError('内核更新原操作来源已变化')
        if action == 'restore':
            if saved is None:
                # 宿主超时后容器仍可能到达。冻结已恢复回执以拒绝迟到的激活。
                saved = {'request': request, 'before': current, 'after': current}
            restored = _next_selection(saved['after'], saved['before'])
            if current not in (saved['before'], restored):
                if current != saved['after']:
                    raise ValueError('内核活动选择已变化，原更新需要对账')
                current = _change(root, directory, retained, current, restored)
            atomic_json(journal, {**saved, 'restored': current})
            return {'selection': current}

        if saved is None:
            restore_source = records / ('image-' + target_image + '.json')
            if identity is not None:
                target = {'active': identity['manifest_sha256'], 'previous': None, 'revision': 0}
            elif restore_source.exists():
                target = catalog._read(restore_source)['selection']
            else:
                # 历史镜像缺少本功能记录时，沿用原节点已登记选择。
                target = current
            saved = {'request': request, 'before': current, 'after': _next_selection(current, target)}
            atomic_json(records / ('image-' + original + '.json'), {'selection': current})
            atomic_json(journal, saved)
        if current not in (saved['before'], saved['after']) or 'restored' in saved:
            raise ValueError('内核选择已发生其他变更，原更新需要对账')
        if contents is not None:
            # 先登记制品，新角色在节点切换前就能挂载目录，已有选择则延迟到排空后改变。
            previous_versions = catalog._read(retained)['versions'] if current is None and retained.exists() else ()
            _install_verified(root, directory, identity['manifest_sha256'], contents, previous_versions)
            current = catalog.selection(root)
        if action == 'apply':
            current = _change(root, directory, retained, current, saved['after'])
            if current != saved['after']:
                raise ValueError('V2 内核激活回执与原操作不一致')
        if current is not None:
            catalog.verify(current['active'], root=root)
        return {'selection': current}


if __name__ == '__main__':
    action = sys.argv[1]
    request = json.load(sys.stdin)
    if action == 'verify':
        _verify_image_kernel(request['kernel'])
        result = {'verified': True}
    else:
        result = update_kernel(Path(catalog.SENDER_MOUNT), action, request)
    print(json.dumps(result, ensure_ascii=False))
