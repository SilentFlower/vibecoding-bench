"""AGY TUI 单环境的原厂固定制品目录与原子版本选择。"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from runtime_files import atomic_json, directory_fd

from . import interactive

BUILTIN = 'builtin'
ABI = 'agy-tui/1'
IDENTIFIER = re.compile('[0-9a-f]{64}')
BINDING = ('account_id', 'environment_id', 'environment_generation')


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _trusted(path, directory=False):
    info = path.lstat()
    ordinary = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not ordinary or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('AGY TUI 目录需要受信宿主所有权')


def _read(path):
    _trusted(path)
    return path.read_bytes()


class Catalog:
    """从同一账号环境的只读目录选择可核验的适配包。"""

    def __init__(self, root, binding):
        """冻结目录及原账号归属。@param root 环境制品目录。@param binding 已鉴权的环境信息。@return 无。"""
        self.root = Path(root)
        self.binding = {name: binding[name] for name in BINDING}
        if (any(type(self.binding[name]) is not int or self.binding[name] < 1
                for name in ('account_id', 'environment_generation'))
                or not isinstance(self.binding['environment_id'], str)
                or not re.fullmatch('[0-9a-f]{32}', self.binding['environment_id'])):
            raise ValueError('AGY TUI 制品目录环境绑定无效')

    def _check(self):
        _trusted(self.root, True)
        if json.loads(_read(self.root / 'binding.json')) != self.binding:
            raise ValueError('AGY TUI 制品目录不属于当前环境')

    @contextmanager
    def _lock(self):
        _trusted(self.root, True)
        fd = directory_fd(self.root)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        finally:
            os.close(fd)

    def selection(self):
        """读当前新会话选择。@return 活动、前项与 CAS 修订。"""
        self._check()
        try:
            value = json.loads(_read(self.root / 'selection.json'))
        except FileNotFoundError:
            return {'active': BUILTIN, 'previous': None, 'revision': 0}
        if (set(value) != {'active', 'previous', 'revision'} or type(value['revision']) is not int
                or value['revision'] < 1 or not self._valid(value['active'])
                or not self._valid(value['previous'])):
            raise ValueError('AGY TUI 内核选择无效')
        return value

    @staticmethod
    def _valid(version):
        return isinstance(version, str) and (version == BUILTIN or IDENTIFIER.fullmatch(version) is not None)

    def _package(self, version):
        if not isinstance(version, str) or not IDENTIFIER.fullmatch(version):
            raise ValueError('AGY TUI 内核摘要无效')
        parent = self.root / 'bundles'
        folder = parent / version
        _trusted(parent, True)
        _trusted(folder, True)
        manifest = json.loads(_read(folder / 'manifest.json'))
        if (not isinstance(manifest, dict) or set(manifest) != {'abi', 'source_sha256', 'files'} or manifest['abi'] != ABI
                or manifest['source_sha256'] != interactive.SOURCE_SHA
                or _hash(_canonical(manifest)) != version or not isinstance(manifest['files'], dict)
                or manifest['files'].keys() != {'interactive.py'}
                or {entry.name for entry in folder.iterdir()} != {'manifest.json', 'interactive.py'}):
            raise ValueError('AGY TUI 候选清单不符')
        source = folder / 'interactive.py'
        raw = _read(source)
        if _hash(raw) != manifest['files']['interactive.py']:
            raise ValueError('AGY TUI 候选文件摘要不符')
        return source, raw

    def load(self, version):
        """加载固定代码并检查原执行体身份。@param version 归属摘要或内置标记。@return 实际模块。"""
        self._check()
        if version == BUILTIN:
            return interactive
        source, raw = self._package(version)
        module = ModuleType('agy_runtime.tui_release_' + version)
        module.__file__ = str(source)
        module.__package__ = 'agy_runtime'
        exec(compile(raw, str(source), 'exec'), vars(module))
        if (module.SOURCE_SHA != interactive.SOURCE_SHA or module.SOURCE_BYTES != interactive.SOURCE_BYTES
                or not callable(module.run_turn)):
            raise ValueError('AGY TUI 候选执行合同不符')
        return module

    def stage(self, source):
        """由宿主原子登记候选字节。@param source 候选适配模块。@return 制品摘要。"""
        if os.geteuid() != 0:
            raise ValueError('AGY TUI 版本写入需要宿主所有权')
        source = Path(source)
        raw = source.read_bytes()
        compile(raw, str(source), 'exec')
        manifest = {'abi': ABI, 'source_sha256': interactive.SOURCE_SHA,
            'files': {'interactive.py': _hash(raw)}}
        version = _hash(_canonical(manifest))
        self.root.mkdir(mode=0o755, exist_ok=True)
        with self._lock() as directory:
            descriptor = self.root / 'binding.json'
            if descriptor.exists() or descriptor.is_symlink():
                self._check()
            else:
                if any(self.root.iterdir()):
                    raise ValueError('AGY TUI 仓缺少原环境身份')
                atomic_json(descriptor, self.binding, 0o444)
            parent = self.root / 'bundles'
            parent.mkdir(mode=0o755, exist_ok=True)
            _trusted(parent, True)
            target = parent / version
            if target.exists() or target.is_symlink():
                self._package(version)
                return version
            with tempfile.TemporaryDirectory(prefix='.stage-', dir=parent) as temporary:
                folder = Path(temporary) / version
                folder.mkdir(mode=0o755)
                code = folder / 'interactive.py'
                with code.open('xb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o444)
                    os.fsync(stream.fileno())
                atomic_json(folder / 'manifest.json', manifest, 0o444)
                folder.rename(target)
            parent_fd = directory_fd(parent)
            try:
                os.fsync(parent_fd)
                os.fsync(directory)
            finally:
                os.close(parent_fd)
        return version

    def change(self, action, expected_revision, expected, target):
        """以账号归属和当前修订进行 CAS。@param action 激活或回退。@param expected_revision 当前修订。
        @param expected 当前摘要。@param target 目标摘要。@return 已确认选择。
        """
        if os.geteuid() != 0:
            raise ValueError('AGY TUI 版本写入需要宿主所有权')
        with self._lock() as directory:
            before = self.selection()
            if (before['revision'] != expected_revision or before['active'] != expected
                    or action not in ('activate', 'rollback')
                    or action == 'rollback' and before['previous'] != target):
                raise ValueError('AGY TUI 选择已变化')
            self.load(target)
            if before['active'] == target:
                return before
            after = {'active': target, 'previous': before['active'], 'revision': before['revision'] + 1}
            atomic_json(self.root / 'selection.json', after, 0o444)
            os.fsync(directory)
            return after


def main():
    """在受管宿主登记、激活或回退指定环境。@return 由参数解析报告错误。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--account', required=True, type=int)
    parser.add_argument('--environment', required=True)
    parser.add_argument('--generation', required=True, type=int)
    subparsers = parser.add_subparsers(dest='action', required=True)
    stage = subparsers.add_parser('stage')
    stage.add_argument('source', type=Path)
    subparsers.add_parser('status')
    for action in ('activate', 'rollback'):
        change = subparsers.add_parser(action)
        change.add_argument('--expected', required=True)
        change.add_argument('--revision', required=True, type=int)
        change.add_argument('target')
    args = parser.parse_args()
    catalog = Catalog(args.root, dict(zip(BINDING, (args.account, args.environment, args.generation))))
    if args.action == 'stage':
        result = {'candidate': catalog.stage(args.source)}
    elif args.action == 'status':
        result = catalog.selection()
    else:
        result = catalog.change(args.action, args.revision, args.expected, args.target)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
