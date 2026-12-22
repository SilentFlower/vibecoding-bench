"""节点级 CLI 预下载、完整性校验、账号侧安全硬链复用与受控错误模型。"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path

from tui_direct_version import DIRECT_CLI_VERSIONS

# 单版本安装容器内超时（秒）与优雅清理后强制终止宽限（秒）。
CLI_INSTALL_TIMEOUT_SECONDS = 150
CLI_INSTALL_KILL_AFTER_SECONDS = 10
CLI_LOCK_TIMEOUT_SECONDS = 30
# 节点 UDS 客户端与外层 SSH / 宿主 HTTP 准备超时阶梯（严格外层 > 内层）。
NODE_AGENT_PREPARE_TIMEOUT_SECONDS = 360
NODE_SSH_PREPARE_TIMEOUT_SECONDS = 380
HOST_ENVIRONMENT_TIMEOUT_SECONDS = 380

CLI_PRELOAD_DIRNAME = 'cli-preload'
CLI_PRELOAD_LOCK_DIRNAME = 'cli-preload-lock'
CLI_VERSION_PATTERN = re.compile(r'^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9._-]+)?$')
CLI_SHA256_PATTERN = re.compile(r'^[0-9a-f]{64}$')
CLI_FAILURE_CODES = frozenset({
    'timeout', 'lock_busy', 'version_mismatch', 'npm_failed',
    'receipt_failed', 'sha256_mismatch', 'invalid_version', 'unsafe_path', 'failed',
})
CLI_FAILURE_LABELS = {
    'timeout': '安装超时',
    'lock_busy': '安装锁被占用超时',
    'version_mismatch': '安装后版本核验不匹配',
    'npm_failed': 'npm 下载或安装失败',
    'receipt_failed': '安装回执或程序完整性核验失败',
    'sha256_mismatch': '预下载程序摘要与受管清单不匹配',
    'invalid_version': 'CLI 版本格式不合法',
    'unsafe_path': 'CLI 目录安全检查失败',
    'failed': '安装失败',
}


def valid_cli_version(version: object) -> str | None:
    """校验并返回合法 CLI 版本号。

    :param version: 待校验版本值。
    :return: 合法版本号字符串，不合法返回 None。
    """
    if isinstance(version, str) and CLI_VERSION_PATTERN.fullmatch(version):
        return version
    return None


class CliVersionPrepareError(ValueError):
    """固定环境 CLI 版本准备的受控结构化异常，严禁携带原始日志、代理凭据或私有路径。

    :param code: 白名单失败枚举码。
    :param version: 经校验的目标 CLI 版本号（可为空字符串）。
    :param detail: 可选固定补充说明（不含敏感内容）。
    """

    def __init__(self, code: str, version: str = '', *, detail: str | None = None) -> None:
        self.code = code if code in CLI_FAILURE_CODES else 'failed'
        self.version = valid_cli_version(version) or ''
        self.detail = detail
        super().__init__(self.public_message())

    def public_message(self) -> str:
        """生成面向日志与前端展示的脱敏中文失败说明。

        :return: 固定模板中文说明。
        """
        label = CLI_FAILURE_LABELS.get(self.code, CLI_FAILURE_LABELS['failed'])
        prefix = f'固定环境 CLI 版本 {self.version} 准备失败（{label}）' if self.version else f'固定环境 CLI 版本准备失败（{label}）'
        return f'{prefix}：{self.detail}' if self.detail else prefix

    def to_wire(self) -> dict[str, str]:
        """生成跨节点控制通道透传的白名单错误载荷。

        :return: 仅含受控 code 与 version 的字典。
        """
        return {'code': self.code, 'version': self.version}

    @classmethod
    def from_wire(cls, payload: object) -> CliVersionPrepareError | None:
        """校验并还原节点控制通道返回的受控 CLI 错误载荷。

        :param payload: 节点 JSON 中的 ``cli_failure`` 字段。
        :return: 合法时返回 ``CliVersionPrepareError``，否则返回 None。
        """
        if not isinstance(payload, dict):
            return None
        code = payload.get('code')
        version = payload.get('version', '')
        if code not in CLI_FAILURE_CODES:
            return None
        if version != '' and valid_cli_version(version) is None:
            return None
        return cls(code, version)


def classify_cli_exit_code(exit_code: int, version: str) -> CliVersionPrepareError:
    """将 ``v3-cli-version`` 与 ``timeout`` 退出码映射为受控结构化异常。

    :param exit_code: 容器命令非零退出码。
    :param version: 目标 CLI 版本号。
    :return: 对应的 ``CliVersionPrepareError``。
    """
    mapping = {
        2: 'invalid_version',
        3: 'version_mismatch',
        4: 'unsafe_path',
        5: 'lock_busy',
        6: 'npm_failed',
        7: 'receipt_failed',
        124: 'timeout',
        137: 'timeout',
        143: 'timeout',
    }
    return CliVersionPrepareError(mapping.get(exit_code, 'failed'), version)


def verify_cli_installation(install_dir: Path, version: str, *,
                            expected_program_sha256: str | None = None) -> dict:
    """复用 ``storage_assets.cli_recovery_recipe`` 核验已就绪 CLI 版本目录完整性与固定摘要。

    :param install_dir: 目标版本目录（例如 ``<root>/cli/2.1.354`` 或 ``<data>/cli-preload/2.1.354``）。
    :param version: 预期 CLI 版本号。
    :param expected_program_sha256: 可选受管直发程序 SHA-256（缺省时若命中 ``DIRECT_CLI_VERSIONS`` 自动核验）。
    :return: 通过校验的 ``cli_recovery_recipe`` 字典。
    """
    checked_version = valid_cli_version(version)
    if checked_version is None:
        raise CliVersionPrepareError('invalid_version', '')
    if install_dir.name != checked_version:
        raise CliVersionPrepareError('version_mismatch', checked_version)
    if install_dir.is_symlink() or not install_dir.is_dir():
        raise CliVersionPrepareError('receipt_failed', checked_version)
    info = os.lstat(install_dir)
    if info.st_uid != 0 or (stat.S_IMODE(info.st_mode) & 0o022):
        raise CliVersionPrepareError('unsafe_path', checked_version)
    receipt_path = install_dir / '.v3-cli-install.json'
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise CliVersionPrepareError('receipt_failed', checked_version)
    receipt_stat = os.lstat(receipt_path)
    if (receipt_stat.st_uid != 0
            or (stat.S_IMODE(receipt_stat.st_mode) & 0o022)
            or not (stat.S_IMODE(receipt_stat.st_mode) & 0o004)):
        raise CliVersionPrepareError('receipt_failed', checked_version)
    try:
        from storage_assets import cli_recovery_recipe

        recipe = cli_recovery_recipe(install_dir)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CliVersionPrepareError('receipt_failed', checked_version) from error
    if recipe.get('install_receipt') is None:
        raise CliVersionPrepareError('receipt_failed', checked_version)
    pinned_sha = expected_program_sha256
    if pinned_sha is None:
        pinned_sha = DIRECT_CLI_VERSIONS.get(checked_version)
    if pinned_sha is not None and recipe['executable_sha256'] != pinned_sha:
        raise CliVersionPrepareError('sha256_mismatch', checked_version)
    return recipe


def _stage_tree_copy(source_root: Path, stage_root: Path) -> None:
    """将已核验的只读目录树以硬链优先方式安全复制到暂存目录，拒绝越界符号链接并显式开放目录遍历位。

    :param source_root: 已通过完整性核验的预下载版本目录。
    :param stage_root: 目标同级私有暂存目录。
    :return: None。
    """
    resolved_source = source_root.resolve(strict=True)
    os.chmod(stage_root, 0o755)
    for current, dirs, files in os.walk(source_root, topdown=True, followlinks=False):
        current_path = Path(current)
        relative = current_path.relative_to(source_root)
        target_dir = stage_root if relative == Path('.') else stage_root / relative
        if relative != Path('.'):
            target_dir.mkdir(mode=0o755, exist_ok=False)
            # 节点代理以 umask 077 运行，必须显式 chmod 0755 确保 UID 1000/1001 可穿越全部子目录。
            os.chmod(target_dir, 0o755)
        for name in sorted(dirs):
            src_entry = current_path / name
            if src_entry.is_symlink():
                _copy_verified_symlink(src_entry, resolved_source, target_dir / name)
        dirs[:] = [name for name in sorted(dirs) if not (current_path / name).is_symlink()]
        for name in sorted(files):
            src_entry = current_path / name
            dst_entry = target_dir / name
            if src_entry.is_symlink():
                _copy_verified_symlink(src_entry, resolved_source, dst_entry)
                continue
            st = os.lstat(src_entry)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('预下载 CLI 目录包含非常规文件')
            try:
                os.link(src_entry, dst_entry, follow_symlinks=False)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                shutil.copyfile(src_entry, dst_entry)
                os.chmod(dst_entry, (stat.S_IMODE(st.st_mode) | 0o444) & ~0o022)
    os.chmod(stage_root, 0o755)


def _copy_verified_symlink(src_link: Path, resolved_source: Path, dst_link: Path) -> None:
    """校验符号链接目标严格位于已核验源目录内后再重建相对链接。

    :param src_link: 源符号链接路径。
    :param resolved_source: 源版本目录规范绝对路径。
    :param dst_link: 目标符号链接路径。
    :return: None。
    """
    target = os.readlink(src_link)
    if os.path.isabs(target):
        raise ValueError('预下载 CLI 目录包含绝对路径符号链接')
    resolved_target = src_link.resolve(strict=True)
    if not resolved_target.is_relative_to(resolved_source):
        raise ValueError('预下载 CLI 符号链接越过版本目录')
    os.symlink(target, dst_link)


def seed_cli_from_preload(preload_root: Path, target_cli_root: Path, version: str, *,
                          lock_path: Path, expected_program_sha256: str | None = None,
                          lock_timeout: float = CLI_LOCK_TIMEOUT_SECONDS) -> bool:
    """在账号同把安装锁内校验共享预下载版本并原子发布至账号 ``cli/<version>``。

    复用与 ``v3-cli-version`` 相同的 ``runtime/network/cli-install.lock``，采用有界非阻塞抢锁
    （默认 30s，避免在持节点锁期间无限阻塞），锁内先复核目标目录是否已完整就绪，再校验源预下载目录，
    经暂存目录与旧残缺目录原子交换发布，并显式设置目录 0755 权限以抵御 ``umask 077``。

    :param preload_root: 节点级 ``cli-preload`` 根目录。
    :param target_cli_root: 账号 ``<env_root>/cli`` 目录。
    :param version: 目标 CLI 版本号。
    :param lock_path: 与 ``cli-version.sh`` 共享的账号安装锁文件路径（``runtime/network/cli-install.lock``）。
    :param expected_program_sha256: 可选受管直发 SHA-256。
    :param lock_timeout: 获取账号安装锁的最长等待秒数，超时抛出 ``CliVersionPrepareError('lock_busy', version)``。
    :return: 目标目录已就绪或成功从预下载发布返回 True；预下载不可用或校验失败时返回 False 以走容器内兜底安装。
    """
    checked_version = valid_cli_version(version)
    if checked_version is None:
        raise CliVersionPrepareError('invalid_version', '')
    source_dir = preload_root / checked_version
    if not source_dir.exists() or source_dir.is_symlink():
        return False
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    target_cli_root.mkdir(mode=0o755, parents=True, exist_ok=True)
    if target_cli_root.is_symlink():
        raise CliVersionPrepareError('unsafe_path', checked_version)
    # 账号原有 cli 根目录在 umask 077 下可能为 0700，必须显式恢复 0755 保证 UID 1000/1001 可穿越。
    os.chmod(target_cli_root, 0o755)
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + max(0.0, float(lock_timeout))
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CliVersionPrepareError('lock_busy', checked_version) from None
                time.sleep(0.05)
        target_dir = target_cli_root / checked_version
        if target_dir.is_symlink():
            raise CliVersionPrepareError('unsafe_path', checked_version)
        # 锁内重读目标就绪状态，已通过完整回执与摘要校验则直接复用。
        if target_dir.exists():
            try:
                verify_cli_installation(target_dir, checked_version,
                    expected_program_sha256=expected_program_sha256)
                return True
            except CliVersionPrepareError:
                # 已有残缺或未核验目录，走下方原子移走与替换。
                pass
        try:
            verify_cli_installation(source_dir, checked_version,
                expected_program_sha256=expected_program_sha256)
        except CliVersionPrepareError:
            return False
        stage_dir = target_cli_root / f'.install-{checked_version}.{secrets.token_hex(4)}'
        previous_dir: Path | None = None
        stage_dir.mkdir(mode=0o755, exist_ok=False)
        os.chmod(stage_dir, 0o755)
        try:
            _stage_tree_copy(source_dir, stage_dir)
            if target_dir.exists():
                previous_dir = target_cli_root / f'.previous-{checked_version}.{secrets.token_hex(4)}'
                os.rename(target_dir, previous_dir)
            os.rename(stage_dir, target_dir)
            stage_dir = None  # 已原子发布，不再由 finally 误删。
            if previous_dir is not None and previous_dir.exists():
                shutil.rmtree(previous_dir, ignore_errors=True)
            return True
        except Exception:
            if previous_dir is not None and previous_dir.exists() and not target_dir.exists():
                try:
                    os.rename(previous_dir, target_dir)
                except OSError:
                    pass
            raise
        finally:
            if stage_dir is not None and stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
    finally:
        os.close(lock_fd)


def build_readonly_verify_script() -> str:
    """构造运行在目标账号镜像只读无网容器内的预下载 CLI 批量核验脚本。

    脚本在容器内只读扫描 ``/cli/<version>``，逐项验证 ``.ready``、root 权限、
    ``package-lock.json`` 官方来源、``claude`` 相对路径防逃逸、三项 SHA-256 及受管直发摘要。

    :return: 可传入 ``python3 -I -c`` 的源码字符串。
    """
    return (
        'import hashlib,json,os,re,stat,sys\n'
        'from pathlib import Path\n'
        'from urllib.parse import urlsplit\n'
        'spec=json.loads(sys.argv[1])\n'
        'cli=Path("/cli")\n'
        'out={}\n'
        'for ver,pinned in spec.items():\n'
        '    d=cli/ver\n'
        '    try:\n'
        '        if d.is_symlink() or not d.is_dir(): out[ver]="missing"; continue\n'
        '        st=os.lstat(d)\n'
        '        if st.st_uid!=0 or (stat.S_IMODE(st.st_mode)&0o022): out[ver]="unsafe_path"; continue\n'
        '        ready=d/".ready"; rc=d/".v3-cli-install.json"\n'
        '        if ready.is_symlink() or not ready.is_file() or rc.is_symlink() or not rc.is_file(): out[ver]="missing"; continue\n'
        '        rst=os.lstat(rc)\n'
        '        if rst.st_uid!=0 or (stat.S_IMODE(rst.st_mode)&0o022) or not (stat.S_IMODE(rst.st_mode)&0o004): out[ver]="receipt_failed"; continue\n'
        '        rv=json.loads(rc.read_text(encoding="utf-8"))\n'
        '        lock=json.loads((d/"package-lock.json").read_text(encoding="utf-8"))\n'
        '        defn=json.loads((d/"node_modules/@anthropic-ai/claude-code/package.json").read_text(encoding="utf-8"))\n'
        '        entry=lock.get("packages",{}).get("node_modules/@anthropic-ai/claude-code",{})\n'
        '        if defn.get("name")!="@anthropic-ai/claude-code" or defn.get("version")!=ver or entry.get("version")!=ver: out[ver]="version_mismatch"; continue\n'
        '        bad_lock=False\n'
        '        for pv in lock.get("packages",{}).values():\n'
        '            if "resolved" not in pv: continue\n'
        '            u=urlsplit(pv["resolved"])\n'
        '            if u.scheme!="https" or u.hostname!="registry.npmjs.org" or u.username or u.password or not re.fullmatch(r"sha512-[A-Za-z0-9+/=]+",pv.get("integrity","")):\n'
        '                bad_lock=True; break\n'
        '        if bad_lock: out[ver]="receipt_failed"; continue\n'
        '        root=d.resolve(strict=True)\n'
        '        prog=(d/"node_modules/.bin/claude").resolve(strict=True)\n'
        '        if not prog.is_relative_to(root) or not prog.is_file(): out[ver]="unsafe_path"; continue\n'
        '        def sha(p):\n'
        '            with p.open("rb") as f: return hashlib.file_digest(f,"sha256").hexdigest()\n'
        '        psha=sha(prog); lsha=sha(d/"package-lock.json"); ksha=sha(d/"package.json")\n'
        '        if (rv.get("schema")!=1 or rv.get("protocol")!=2 or rv.get("version")!=ver\n'
        '                or rv.get("program_sha256")!=psha or rv.get("lock_sha256")!=lsha or rv.get("package_sha256")!=ksha):\n'
        '            out[ver]="receipt_failed"; continue\n'
        '        if pinned and psha!=pinned: out[ver]="sha256_mismatch"; continue\n'
        '        out[ver]="ok"\n'
        '    except Exception:\n'
        '        out[ver]="receipt_failed"\n'
        'print(json.dumps(out))\n'
    )


def check_preloaded_on_docker(client, image_id: str, host_preload_root: str,
                              versions: dict[str, str | None], *, label_owner: str) -> dict[str, str]:
    """在目标 Docker 宿主上以无网只读短命容器核验哪些 CLI 版本已在 ``cli-preload`` 完整就绪。

    :param client: 目标 Docker 客户端（本机或远程 SSH Docker）。
    :param image_id: 已验签目标账号镜像 ID。
    :param host_preload_root: 目标宿主机 ``<data_root>/cli-preload`` 绝对路径。
    :param versions: ``{version: expected_program_sha256_or_None}`` 映射。
    :param label_owner: 短命容器归属标签值。
    :return: ``{version: 'ok' | 'missing' | 错误码}`` 映射。
    """
    if not versions:
        return {}
    from docker.errors import NotFound

    container = client.containers.run(
        image_id,
        ['-I', '-c', build_readonly_verify_script(), json.dumps(versions, separators=(',', ':'))],
        entrypoint=['python3'],
        detach=True,
        network_mode='none',
        read_only=True,
        cap_drop=['ALL'],
        security_opt=['no-new-privileges'],
        labels={'vibebench.cli-preload-owner': label_owner},
        volumes={host_preload_root: {'bind': '/cli', 'mode': 'ro'}},
        tmpfs={'/tmp': 'rw,nosuid,nodev,size=16m'},
    )
    try:
        result = container.wait(timeout=30)
        if result.get('StatusCode') != 0:
            return {ver: 'missing' for ver in versions}
        raw = container.logs(stdout=True, stderr=False)
        parsed = json.loads(raw.decode('utf-8'))
        if not isinstance(parsed, dict):
            return {ver: 'missing' for ver in versions}
        return {ver: str(parsed.get(ver, 'missing')) for ver in versions}
    except Exception:
        return {ver: 'missing' for ver in versions}
    finally:
        try:
            container.remove(force=True)
        except NotFound:
            pass
        except Exception:
            pass


def preload_cli_on_docker(client, image_id: str, host_data_root: str,
                          versions: dict[str, str | None], *, label_owner: str,
                          timeout: int = CLI_INSTALL_TIMEOUT_SECONDS,
                          kill_after: int = CLI_INSTALL_KILL_AFTER_SECONDS,
                          on_version: object = None,
                          environment: dict[str, str] | None = None) -> list[str]:
    """在目标 Docker 宿主上使用目标账号镜像预下载并校验缺失的 CLI 版本（共享锁防并发冲突）。

    :param client: 目标 Docker 客户端。
    :param image_id: 已验签目标账号镜像 ID。
    :param host_data_root: 目标节点数据根路径（用于派生 ``cli-preload`` 与 ``cli-preload-lock``）。
    :param versions: 待确保就绪的 ``{version: expected_sha256_or_None}`` 映射。
    :param label_owner: 短命容器归属标签，不使用 ``vibebench.cluster-node`` 以免干扰环境容器扫描。
    :param timeout: 单版本安装容器内超时（秒）。
    :param kill_after: 超时后 ``SIGKILL`` 宽限（秒）。
    :param on_version: 可选回调 ``(version: str) -> None``，供外层更新当前下载版本进度。
    :param environment: 可选标准代理环境变量字典（仅限 ``HTTP_PROXY``/``HTTPS_PROXY``/``NO_PROXY`` 等）。
    :return: 本次实际下载并校验完成的版本列表（全部命中缓存时为空列表）。
    """
    normalized: dict[str, str | None] = {}
    for raw_version, pinned in versions.items():
        checked = valid_cli_version(raw_version)
        if checked is None:
            raise CliVersionPrepareError('invalid_version', '')
        if pinned is not None and not (isinstance(pinned, str) and CLI_SHA256_PATTERN.fullmatch(pinned)):
            raise CliVersionPrepareError('sha256_mismatch', checked)
        normalized[checked] = pinned
    if not normalized:
        return []
    from docker.errors import NotFound
    from requests.exceptions import Timeout as RequestsTimeout

    host_preload_root = host_data_root.rstrip('/') + '/' + CLI_PRELOAD_DIRNAME
    host_lock_root = host_data_root.rstrip('/') + '/' + CLI_PRELOAD_LOCK_DIRNAME
    status = check_preloaded_on_docker(client, image_id, host_preload_root, normalized, label_owner=label_owner)
    missing = [ver for ver in sorted(normalized) if status.get(ver) != 'ok']
    if not missing:
        return []
    env = {'V3_CLI_LOCK_TIMEOUT': str(CLI_LOCK_TIMEOUT_SECONDS)}
    if environment:
        for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy'):
            value = environment.get(key)
            if isinstance(value, str) and value:
                env[key] = value
    downloaded: list[str] = []
    for ver in missing:
        if callable(on_version):
            on_version(ver)
        container = client.containers.run(
            image_id,
            [f'--kill-after={kill_after}', str(timeout), '/usr/local/bin/v3-cli-version', ver],
            entrypoint=['/usr/bin/timeout'],
            detach=True,
            cap_drop=['ALL'],
            security_opt=['no-new-privileges'],
            labels={'vibebench.cli-preload-owner': label_owner},
            environment=env,
            volumes={
                host_preload_root: {'bind': '/cli', 'mode': 'rw'},
                # 共享宿主机锁目录，保证同节点并发预下载与重试通过同一 /run/v3/cli-install.lock 严格互斥。
                host_lock_root: {'bind': '/run/v3', 'mode': 'rw'},
            },
            tmpfs={
                '/tmp': 'rw,nosuid,nodev,size=64m',
                '/root': 'rw,nosuid,nodev,size=64m',
                '/var/log': 'rw,nosuid,nodev,size=32m',
            },
        )
        try:
            wait_result = container.wait(timeout=timeout + kill_after + 15)
            code = int(wait_result.get('StatusCode', 1))
        except (TimeoutError, RequestsTimeout) as error:
            raise CliVersionPrepareError('timeout', ver) from error
        except Exception as error:
            if 'timed out' in str(error).lower():
                raise CliVersionPrepareError('timeout', ver) from error
            raise
        finally:
            try:
                container.remove(force=True)
            except NotFound:
                pass
            except Exception:
                pass
        if code != 0:
            raise classify_cli_exit_code(code, ver)
        verified = check_preloaded_on_docker(client, image_id, host_preload_root, {ver: normalized[ver]}, label_owner=label_owner)
        ver_status = verified.get(ver, 'receipt_failed')
        if ver_status != 'ok':
            raise CliVersionPrepareError(ver_status if ver_status in CLI_FAILURE_CODES else 'receipt_failed', ver)
        downloaded.append(ver)
    return downloaded


def build_direct_versions_probe_script() -> str:
    """构造按固定绝对路径读取候选控制镜像 ``/app/tui_direct_version.py`` 的隔离探测脚本。

    ``python3 -I`` 会将当前工作目录排除出 ``sys.path``，因此必须按绝对路径加载；
    同时兼容历史单版本常量对（``DIRECT_CLI_VERSION`` / ``DIRECT_CLI_SHA256``，如 v1.67.4）与多版本映射
    ``DIRECT_CLI_VERSIONS``；仅当镜像缺失该文件（更早历史镜像）时返回空字典，加载或格式错误一律非零退出 fail-closed。

    :return: 可传入 ``python3 -I -c`` 的源码字符串。
    """
    return (
        'import importlib.util, json\n'
        'from pathlib import Path\n'
        'path = Path("/app/tui_direct_version.py")\n'
        'if not path.is_file():\n'
        '    print("{}")\n'
        '    raise SystemExit(0)\n'
        'spec = importlib.util.spec_from_file_location("_candidate_tui_direct_version", path)\n'
        'if spec is None or spec.loader is None:\n'
        '    raise SystemExit(2)\n'
        'module = importlib.util.module_from_spec(spec)\n'
        'spec.loader.exec_module(module)\n'
        'versions = getattr(module, "DIRECT_CLI_VERSIONS", None)\n'
        'if versions is None:\n'
        '    single_ver = getattr(module, "DIRECT_CLI_VERSION", None)\n'
        '    single_sha = getattr(module, "DIRECT_CLI_SHA256", None)\n'
        '    if isinstance(single_ver, str) and single_ver and isinstance(single_sha, str) and single_sha:\n'
        '        versions = {single_ver: single_sha}\n'
        'if not isinstance(versions, dict):\n'
        '    raise SystemExit(3)\n'
        'print(json.dumps(versions))\n'
    )


def parse_direct_versions_probe_output(raw: str) -> dict[str, str]:
    """校验候选控制镜像直发版本探测脚本的标准输出，格式异常时 fail-closed 抛出异常。

    :param raw: 探测容器 stdout 文本。
    :return: 经版本正则与 64 位 SHA-256 校验的 ``{version: sha256}`` 映射。
    """
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise CliVersionPrepareError('receipt_failed', '', detail='候选控制镜像直发 CLI 清单解析失败') from error
    if not isinstance(parsed, dict):
        raise CliVersionPrepareError('receipt_failed', '', detail='候选控制镜像直发 CLI 清单格式无效')
    result: dict[str, str] = {}
    for ver, sha in parsed.items():
        if valid_cli_version(ver) is None or not (isinstance(sha, str) and CLI_SHA256_PATTERN.fullmatch(sha)):
            raise CliVersionPrepareError('receipt_failed', valid_cli_version(ver) or '',
                detail='候选控制镜像直发 CLI 清单包含无效条目')
        result[ver] = sha
    return result


def inspect_control_direct_versions(client, control_image_id: str, *, label_owner: str) -> dict[str, str]:
    """从已验签目标控制镜像固定绝对路径 ``/app/tui_direct_version.py`` 读取 ``DIRECT_CLI_VERSIONS``。

    仅历史旧控制镜像缺少该文件时返回空字典；探测执行失败或清单畸形一律抛出 ``CliVersionPrepareError``。

    :param client: 目标 Docker 客户端。
    :param control_image_id: 已验签候选控制镜像 ID。
    :param label_owner: 短命容器归属标签。
    :return: ``{version: sha256}`` 映射。
    """
    from docker.errors import NotFound

    container = client.containers.run(
        control_image_id,
        ['-I', '-c', build_direct_versions_probe_script()],
        entrypoint=['python3'],
        detach=True,
        network_mode='none',
        read_only=True,
        cap_drop=['ALL'],
        security_opt=['no-new-privileges'],
        labels={'vibebench.cli-preload-owner': label_owner},
        tmpfs={'/tmp': 'rw,nosuid,nodev,size=8m'},
    )
    try:
        result = container.wait(timeout=20)
        if result.get('StatusCode') != 0:
            raise CliVersionPrepareError('receipt_failed', '', detail='候选控制镜像直发 CLI 清单读取失败')
        raw = container.logs(stdout=True, stderr=False).decode('utf-8')
    finally:
        try:
            container.remove(force=True)
        except NotFound:
            pass
        except Exception:
            pass
    return parse_direct_versions_probe_output(raw)
