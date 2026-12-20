"""现有管理链路的 AGY 原生授权及凭据适配，所有模型提交数为零。"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG
from urllib.parse import parse_qs, urlsplit

from runtime_files import atomic_json, directory_fd

LEGACY_SOURCE_VERSION = '1.5.9'
LEGACY_SOURCE_SHA256 = '39816d49d5ab92229952987225c23ea3fed7580699dcb4a444e0388e0ac1ce43'
LEGACY_SOURCE_BYTES = 265700040
LEGACY_BINARY = '/usr/local/bin/agy-1.5.9'
CANDIDATE_VERSION = '1.5.20'
CANDIDATE_BYTES = 281662176
CANDIDATE_SHA256 = 'f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48'
CANDIDATE_BINARY = '/usr/local/bin/agy-1.5.20'
CANDIDATE_LABEL = 'vibebench.agy-runtime-1520-candidates'
CANDIDATE_161_VERSION = '1.6.1'
CANDIDATE_161_BYTES = 369959912
CANDIDATE_161_SHA256 = '93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57'
CANDIDATE_161_BINARY = '/usr/local/bin/agy-1.6.1'
CANDIDATE_161_LABEL = 'vibebench.agy-runtime-161-candidates'
TUI_BACKEND = 'agy_tui'
CANDIDATE_BACKENDS = TUI_BACKEND
TOKEN_PATH = Path('.gemini/antigravity-cli/antigravity-oauth-token')
UNIFIED_TOKEN_PATH = Path('.gemini/antigravity-cli/antigravity-oauth-token-unified')
UNIFIED_SESSION_MARKER = Path('.gemini/antigravity-cli/antigravity-oauth-token-unified-session')
EXCHANGE_MULTI_PLAN_ERROR = 'AGY 账号关联多个套餐，暂不支持自动选择'
EXCHANGE_NO_PLAN_ERROR = 'AGY 账号暂无可用 Antigravity 套餐'
EXCHANGE_INVALID_GRANT_ERROR = 'AGY 原生授权码已被拒绝，请重新获取'
EXCHANGE_CLIENT_ERRORS = frozenset({
    EXCHANGE_MULTI_PLAN_ERROR,
    EXCHANGE_NO_PLAN_ERROR,
    EXCHANGE_INVALID_GRANT_ERROR,
})
_PLAN_PROMPT_PATTERN = re.compile(r'Enter plan number \(1-(\d+), or q to cancel\):')
TTL_SECONDS = 1800
USER_STATUS_RPC_BUDGET_SECONDS = 20.0

ACTIVE_TUI_SOURCES = {
    CANDIDATE_VERSION: (CANDIDATE_SHA256, CANDIDATE_BYTES, CANDIDATE_BINARY, CANDIDATE_LABEL),
    CANDIDATE_161_VERSION: (CANDIDATE_161_SHA256, CANDIDATE_161_BYTES, CANDIDATE_161_BINARY, CANDIDATE_161_LABEL),
}
ACTIVE_TUI_SOURCES_BY_SHA256 = {
    sha: (version, size, binary, label)
    for version, (sha, size, binary, label) in ACTIVE_TUI_SOURCES.items()
}

_KNOWN_AUTH_ASSETS = {
    CANDIDATE_VERSION: (CANDIDATE_SHA256, CANDIDATE_BYTES),
    LEGACY_SOURCE_VERSION: (LEGACY_SOURCE_SHA256, LEGACY_SOURCE_BYTES),
}


def auth_asset_identity(value: dict | None) -> dict | None:
    """核对构建清单中的授权制品身份，兼容读取现役 1.5.20 与历史 1.5.9 发行清单。
    @param value 制品记录或历史缺省。
    @return 已核验身份；未提供制品返回空。
    """
    if value is None:
        return None
    if not isinstance(value, dict) or type(value.get('available')) is not bool:
        raise ValueError('AGY 构建制品声明无效')
    expected = {'available', 'source_version', 'sha256'} | ({'bytes'} if value['available'] else set())
    version = value.get('source_version')
    if set(value) != expected or version not in _KNOWN_AUTH_ASSETS:
        raise ValueError('AGY 构建制品字段或版本无效')
    if value['available']:
        digest, size = _KNOWN_AUTH_ASSETS[version]
        if value['sha256'] != digest or type(value['bytes']) is not int or value['bytes'] != size:
            raise ValueError('AGY 构建制品身份不匹配')
        return dict(value)
    if value['sha256'] != '':
        raise ValueError('AGY 未提供制品的声明不一致')
    return None


def require_auth_asset(value: dict | None) -> dict:
    """要求正式交付具备固定AGY能力。@param value 构建制品声明。@return 已核验的完整能力身份。"""
    identity = auth_asset_identity(value)
    if identity is None:
        raise ValueError('正式交付缺少固定AGY处理产物')
    return identity


def native_candidate_asset_identity(value: dict | None, *, builtin: dict | None) -> dict | None:
    """核对 1.5.20 候选清单。@param value 候选身份。@param builtin 授权身份。@return 已核验候选或空值。"""
    if value is None:
        return None
    require_auth_asset(builtin)
    expected = {'available': True, 'source_version': CANDIDATE_VERSION,
                'bytes': CANDIDATE_BYTES, 'sha256': CANDIDATE_SHA256}
    if (not isinstance(value, dict) or type(value.get('bytes')) is not int
            or value.get('available') is not True or value != expected):
        raise ValueError('AGY 1.5.20 候选制品身份不匹配')
    return expected


def native_161_candidate_asset_identity(value: dict | None, *, builtin: dict | None) -> dict | None:
    """核对可选的 1.6.1 候选清单。@param value 1.6.1 候选身份。@param builtin 授权身份。@return 已核验候选或空值。"""
    if value is None:
        return None
    require_auth_asset(builtin)
    expected = {'available': True, 'source_version': CANDIDATE_161_VERSION,
                'bytes': CANDIDATE_161_BYTES, 'sha256': CANDIDATE_161_SHA256}
    if (not isinstance(value, dict) or type(value.get('bytes')) is not int
            or value.get('available') is not True or value != expected):
        raise ValueError('AGY 1.6.1 候选制品身份不匹配')
    return expected


def _stage_executable(source: str, target: Path, size: int, sha256: str, description: str) -> None:
    """复制并核对冻结输入。@param source 输入。@param target 快照文件。@param size 长度。@param sha256 摘要。@param description 诊断名称。@return 无。"""
    shutil.copyfile(source, target)
    with target.open('rb') as stream:
        valid = target.stat().st_size == size and hashlib.file_digest(stream, 'sha256').hexdigest() == sha256
    if not valid:
        target.unlink()
        raise ValueError(f'AGY {description}身份不匹配')
    target.chmod(0o755)


def stage_native_candidate(destination: Path, version: str | None = None, *, source: str | None = None) -> tuple[dict, dict | None]:
    """单次暂存官方 1.5.20 统一执行体，并生成授权与候选两份兼容清单字段。
    @param destination 快照目录。
    @param version 显式要求的候选版本；缺省且提供制品时自动启用 1.5.20。
    @param source 可选本地执行体路径；缺省时读取 V3_AGY_NATIVE_CANDIDATE_ASSET。
    @return (agy_auth 记录, agy_native_candidate 记录或 None)。
    """
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if version is not None and version != CANDIDATE_VERSION:
        raise ValueError('AGY 候选版本无效')
    resolved_source = source if source is not None else os.environ.get('V3_AGY_NATIVE_CANDIDATE_ASSET')
    if not resolved_source:
        if version is not None:
            raise ValueError('请设置 V3_AGY_NATIVE_CANDIDATE_ASSET 提供官方 1.5.20 执行体')
        (destination / 'agy-native-candidate-unavailable').touch(mode=0o600)
        return {'available': False, 'source_version': CANDIDATE_VERSION, 'sha256': ''}, None
    _stage_executable(resolved_source, destination / Path(CANDIDATE_BINARY).name, CANDIDATE_BYTES,
                      CANDIDATE_SHA256, '1.5.20 执行体')
    asset = {'available': True, 'source_version': CANDIDATE_VERSION,
             'bytes': CANDIDATE_BYTES, 'sha256': CANDIDATE_SHA256}
    return dict(asset), dict(asset)


def stage_native_161_candidate(destination: Path, *, source: str | None = None) -> dict | None:
    """按需暂存官方 1.6.1 执行体至同批构建上下文。
    @param destination 快照目录。
    @param source 可选本地 1.6.1 执行体路径；缺省时读取 V3_AGY_NATIVE_161_ASSET。
    @return 已核验的 agy_native_161_candidate 记录或 None。
    """
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved_source = source if source is not None else os.environ.get('V3_AGY_NATIVE_161_ASSET')
    if not resolved_source:
        return None
    _stage_executable(resolved_source, destination / Path(CANDIDATE_161_BINARY).name, CANDIDATE_161_BYTES,
                      CANDIDATE_161_SHA256, '1.6.1 执行体')
    return {'available': True, 'source_version': CANDIDATE_161_VERSION,
            'bytes': CANDIDATE_161_BYTES, 'sha256': CANDIDATE_161_SHA256}


def native_document(value: dict, *, require_refresh: bool = True) -> dict:
    """校验固定原版的私有凭据。@param value 原生对象。@param require_refresh 是否要求RT。@return 独立副本。"""
    token = value.get('token') if isinstance(value, dict) else None
    if (not isinstance(token, dict) or value.get('auth_method') != 'consumer'
            or ('unified' in value and type(value['unified']) is not bool)
            or not isinstance(token.get('access_token'), str) or not token['access_token'].strip()
            or len(token['access_token']) > 16384):
        raise ValueError('AGY 凭据结构无效')
    refresh = token.get('refresh_token')
    if (refresh is not None and (not isinstance(refresh, str) or len(refresh) > 16384)
            or require_refresh and not refresh):
        raise ValueError('AGY 刷新凭据无效')
    try:
        expiry = datetime.fromisoformat(token['expiry'].replace('Z', '+00:00'))
        if expiry.tzinfo is None:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('AGY 有效期无效') from None
    return copy.deepcopy(value)


def authorization_url(screen: str) -> str | None:
    """读取原生 Google OOB 链接。@param screen 私有终端文本。@return 校验后的原始链接或空值。"""
    hyperlinks = re.findall(r'\x1b\]8;[^;]*;(https://accounts\.google\.com/[^\x07\x1b]+)', screen)
    plain = re.sub(r'\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])', '', screen)
    for candidate in [*hyperlinks, *re.findall(r'https://accounts\.google\.com/[^\s\x00-\x1f<>]+', plain)]:
        if len(candidate) > 8192:
            continue
        try:
            parsed = urlsplit(candidate)
            query = parse_qs(parsed.query, keep_blank_values=True)
            required = {'client_id', 'response_type', 'redirect_uri', 'scope', 'code_challenge', 'code_challenge_method', 'state'}
            if (parsed.scheme == 'https' and parsed.netloc == 'accounts.google.com' and not parsed.fragment
                    and required.issubset(query) and all(len(query[key]) == 1 and query[key][0] for key in required)
                    and query['response_type'] == ['code'] and query['code_challenge_method'] == ['S256']
                    and query['redirect_uri'] == ['https://antigravity.google/oauth-callback']
                    and re.fullmatch(r'[A-Za-z0-9_-]{43}', query['code_challenge'][0])):
                return candidate
        except ValueError:
            continue
    return None


class AgyOperationBusy(ValueError):
    """原操作仍在持锁执行。"""


AGY_ELIGIBILITY_ERROR_MESSAGE = 'AGY 账号需要完成 Google 资格验证'
VALIDATION_URL_PREFIX = 'https://accounts.google.com/'
VALIDATION_URL_MAX_BYTES = 2048
_VALIDATION_URL_PATTERN = re.compile(r'https://accounts\.google\.com/[^\s"\'<>\\\x00-\x1f\x7f]+')


def sanitize_validation_url(value: str | None) -> str | None:
    """校验并归一化 Google 账号验证链接，仅放行 accounts.google.com HTTPS 白名单。

    @param value 待校验的候选链接。
    @return 合规验证链接；不合规或为空时返回 None。
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip().rstrip('.,;)')
    if (not candidate.startswith(VALIDATION_URL_PREFIX)
            or len(candidate) <= len(VALIDATION_URL_PREFIX)
            or len(candidate.encode('utf-8')) > VALIDATION_URL_MAX_BYTES):
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in '"\'<>\\' for ch in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    # 严格核对协议与精确主机名，杜绝开放重定向、非 HTTPS 或伪造子域透传。
    if parsed.scheme != 'https' or parsed.netloc != 'accounts.google.com':
        return None
    return candidate


def extract_validation_url(text: str | None) -> str | None:
    """从原厂 CLI 错误文本中提取最后一条合规的 Google 账号验证链接。

    @param text CLI 返回的错误文本。
    @return 经白名单校验的验证链接；未命中或均不合规时返回 None。
    """
    if not isinstance(text, str) or not text:
        return None
    for match in reversed(_VALIDATION_URL_PATTERN.findall(text)):
        sanitized = sanitize_validation_url(match)
        if sanitized is not None:
            return sanitized
    return None


def _check_quota_error(message: object) -> None:
    """区分额度读取的连接失败与账号资格拦截。@param message 原厂错误。@return 无。"""
    if not isinstance(message, str) or 'eligibility check failed' not in message.lower():
        return
    url = extract_validation_url(message)
    cause = message.lower().partition('eligibility check failed')[2]
    # 资格查询本身也依赖网络。仅真实的资格拦截允许写入账号卡片。
    if not url and 'validation_required' not in cause and 'verify your account' not in cause and re.search(
            r'(?:get|post) "https?://[^"]+": |\b(?:http|error|status)[: =]+5\d\d\b|service unavailable'
            r'|bad gateway|gateway timeout|proxyconnect tcp:|no such host|x509:|connection refused'
            r'|connection reset by peer|i/o timeout|tls handshake timeout|context deadline exceeded', cause):
        raise ValueError('AGY 平台额度读取失败')
    raise AgyEligibilityError(url)


class AgyEligibilityError(ValueError):
    """AGY 账号需要完成 Google 资格验证，消息固定且仅附带白名单验证链接。"""

    def __init__(self, validation_url: str | None = None):
        """构造固定安全文案的资格验证失败异常。

        @param validation_url 可选的 Google 账号验证链接，非白名单值将被丢弃。
        @return 无。
        """
        super().__init__(AGY_ELIGIBILITY_ERROR_MESSAGE)
        self._validation_url = sanitize_validation_url(validation_url)

    @property
    def validation_url(self) -> str | None:
        """返回经白名单校验的 Google 账号验证链接。

        @return 合规验证链接或 None。
        """
        return self._validation_url


_ALLOWED_ACTION_FIELDS = {
    'start': {'proxy_url', 'account_id', 'generation'},
    'exchange': {'session_id', 'code'},
    'cancel': {'session_id'},
    'verify': {'document', 'proxy_url'},
    'refresh': {'operation_id', 'account_id', 'generation', 'document', 'proxy_url'},
    'prepare': {'operation_id', 'account_id', 'generation', 'document', 'proxy_url'},
    'recover': {'operation_id', 'account_id', 'generation'},
    'recover-status': {'operation_id', 'account_id', 'generation'},
    'retire': {'operation_id', 'account_id', 'generation'},
    'proxy-references': {'operations'},
}
ALLOWED_ACTIONS = frozenset(_ALLOWED_ACTION_FIELDS)

# 仅放行本模块与底层文件校验中不含动态输入/URL/凭据的固定中文业务错误文案。
SAFE_ERROR_MESSAGES = frozenset({
    'AGY 凭据结构无效',
    'AGY 刷新凭据无效',
    'AGY 有效期无效',
    'AGY 私有操作根权限无效',
    'AGY 私有材料权限或大小无效',
    'AGY 私有材料格式无效',
    'AGY 操作归属无效',
    'AGY 操作锁权限无效',
    'AGY 原操作仍在进行，请读取原会话',
    'AGY 操作身份无效',
    'AGY 原生进程状态待核对',
    'AGY 原生进程归属不符',
    '账号镜像尚未提供固定 AGY 授权能力',
    'AGY 私有目录包含链接',
    'AGY 授权目标无效',
    'AGY 授权预占身份无效',
    'AGY 原授权操作已结束或归属已变化',
    'AGY 授权会话已满',
    'AGY 原生授权链接尚未就绪',
    'AGY 原授权操作归属无效',
    'AGY 原终止操作归属不符',
    'AGY 终止归属无效',
    'AGY 授权码格式无效',
    'AGY 原授权会话已过期',
    'AGY 原授权码回执不符',
    'AGY 原授权操作待核对',
    'AGY 原生认证仍待完成，请查询原会话',
    EXCHANGE_MULTI_PLAN_ERROR,
    EXCHANGE_NO_PLAN_ERROR,
    EXCHANGE_INVALID_GRANT_ERROR,
    'AGY 访问凭据有效期不足',
    'AGY 账号状态服务未就绪',
    'AGY 已认证状态读取失败',
    'AGY 已认证身份缺失',
    'AGY 平台额度读取失败',
    'AGY 账号需要完成 Google 资格验证',
    'AGY 刷新归属无效',
    'AGY 原刷新操作归属不符',
    'AGY 原刷新结果待对账',
    'AGY 刷新后的有效期不足',
    'AGY 原生刷新结果待对账',
    'AGY OAuth 明确拒绝原刷新',
    'AGY 原刷新材料有效期不足',
    'AGY 导入归属无效',
    'AGY 原导入操作待核对',
    'AGY 候选线路刷新未完成',
    'AGY 原导入结果待核对',
    'AGY 对账归属无效',
    'AGY 原操作归属不符',
    'AGY 原授权回执线路不符',
    'AGY 原授权码尚待提交',
    'AGY 原授权操作无效',
    'AGY 管理输入无效',
    'AGY 代理配置无效',
    'AGY 账号内核版本待核对',
    '私有目录权限或归属无效',
    '账号文件路径不能包含上级目录',
})


def safe_error_summary(error: BaseException, *, extra_messages: frozenset[str] = frozenset()) -> str | None:
    """提取白名单内的固定中文业务错误摘要，拒绝透出动态或敏感异常正文。

    @param error 捕获的异常对象。
    @param extra_messages 调用方补充的固定安全错误文案白名单。
    @return 命中白名单的固定错误摘要；未命中返回 None。
    """
    # 精确匹配异常类型，排除 JSONDecodeError 等 ValueError 子类及第三方库异常正文泄露。
    if type(error) not in (ValueError, RuntimeError, AgyOperationBusy, AgyEligibilityError):
        return None
    if len(error.args) != 1 or not isinstance(error.args[0], str):
        return None
    message = error.args[0]
    if message in SAFE_ERROR_MESSAGES or message in extra_messages:
        return message
    return None


_PROFILE_IDENTITY_FILES = (
    '.gemini/antigravity-cli/installation_id',
    '.gemini/antigravity-cli/jetski_state.pbtxt',
    '.gemini/antigravity-cli/cache/onboarding.json',
    '.gemini/antigravity-cli/cache/default_project_id.txt',
    '.gemini/config/config.json',
    '.gemini/config/.migrated',
    '.gemini/config/projects/default-cli-project.json',
)
_HOSTNAME_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?$')


def _parse_cli_json(output: str) -> dict:
    """从 agy --output-format json 的 stdout 提取顶层 JSON 对象。"""
    stripped = output.strip()
    if not stripped:
        raise ValueError('AGY 平台额度读取失败')
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if candidate.startswith('{') and candidate.endswith('}'):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    raise ValueError('AGY 平台额度读取失败')


def _native_refresh_rejected(folder: Path) -> bool:
    """只读取本次刷新进程的明确拒绝信号。@param folder 原操作目录。@return 是否需要重新授权。"""
    # 1.5.20 的 models 命令可能只在标准输出提示登录，结构化的拒绝码留在本轮 CLI 日志内。
    try:
        logs = directory_fd(folder / 'home' / TOKEN_PATH.parent / 'log')
    except OSError:
        return False
    try:
        for name in os.listdir(logs):
            if not name.startswith('cli-') or not name.endswith('.log'):
                continue
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=logs)
            with os.fdopen(fd, 'rb') as stream:
                if not S_ISREG(os.fstat(fd).st_mode):
                    continue
                for line in iter(lambda: stream.readline(65536), b''):
                    if re.match(rb'^[WE]\d{4} [\d:.]+ +\d+ browser\.go:\d+\] token refresh failed: oauth2: "invalid_grant"', line):
                        return True
    except OSError:
        # 诊断材料缺失时保留原凭据核对流程。
        return False
    finally:
        os.close(logs)
    return False


class AgyAuthManager:
    """使用私有操作目录和固定账号镜像管理原生进程。@param client Docker客户端。@param data 私有数据根。@param host_data 宿主挂载根。@param image 账号镜像。@param network 部署网络。"""

    def __init__(self, client, data: Path, host_data: Path, image: str, network: str, *,
                 hostname_lookup=None, source_version_lookup=None):
        """初始化授权适配。@param client Docker客户端。@param data 数据根。@param host_data 宿主根。@param image 镜像。@param network 网络。@param hostname_lookup 可选账号环境主机名查询回调。@param source_version_lookup 可选账号内核原生版本查询回调。@return 无。"""
        self.client, self.data, self.host_data = client, data, host_data
        self.image, self.network = image, network
        self.hostname_lookup = hostname_lookup
        self.source_version_lookup = source_version_lookup
        self.root = data / 'agy-auth'
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if self.root.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('AGY 私有操作根权限无效')
        self.profiles = self.root / 'profiles'
        self.profiles.mkdir(mode=0o700, exist_ok=True)
        self.guard = threading.Lock()
        self._reap()

    def _profile_dir(self, account_id: int) -> Path:
        folder = self.profiles / f'account-{account_id}'
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder

    def _profile_hostname(self, account_id: int) -> str:
        """优先复用该 AGY 账号环境的持久主机名，否则生成并持久化固定主机名。"""
        if callable(self.hostname_lookup):
            try:
                candidate = self.hostname_lookup(account_id)
                if isinstance(candidate, str) and _HOSTNAME_RE.fullmatch(candidate.strip()):
                    return candidate.strip()
            except Exception:
                pass
        folder = self._profile_dir(account_id)
        meta_path = folder / 'profile.json'
        try:
            saved = self._read(meta_path)
            host = saved.get('hostname')
            if isinstance(host, str) and _HOSTNAME_RE.fullmatch(host):
                return host
        except (FileNotFoundError, OSError, ValueError):
            pass
        host = f'agy-{account_id}-{secrets.token_hex(3)}'
        atomic_json(meta_path, {'hostname': host})
        return host

    def _seed_profile(self, home: Path, account_id: int | None) -> None:
        """将账号持久非敏感设备骨架（installation_id/jetski_state 等）预置到本次 HOME。"""
        if type(account_id) is not int or account_id < 1:
            return
        state_root = self._profile_dir(account_id) / 'state'
        if not state_root.is_dir() or state_root.is_symlink():
            return
        for rel in _PROFILE_IDENTITY_FILES:
            src = state_root / rel
            try:
                if src.is_symlink() or not src.is_file():
                    continue
                if src.stat().st_size > 65536:
                    continue
                raw = src.read_bytes()
            except OSError:
                continue
            dst = home / rel
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            dst.write_bytes(raw)
            dst.chmod(0o600)

    def _sync_profile(self, home: Path, account_id: int | None) -> None:
        """仅将白名单内的非敏感设备身份文件回写至账号持久骨架，严禁保存凭据或日志。"""
        if type(account_id) is not int or account_id < 1 or not home.is_dir() or home.is_symlink():
            return
        home_real = home.resolve()
        state_root = self._profile_dir(account_id) / 'state'
        state_root.mkdir(mode=0o700, exist_ok=True)
        for rel in _PROFILE_IDENTITY_FILES:
            src = home / rel
            try:
                if src.is_symlink() or not src.is_file() or not src.resolve().is_relative_to(home_real):
                    continue
                if src.stat().st_size > 65536:
                    continue
                raw = src.read_bytes()
            except OSError:
                continue
            dst = state_root / rel
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = dst.with_name(f'.{dst.name}.{uuid.uuid4().hex}.tmp')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, raw)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, dst)

    def _read(self, path: Path) -> dict:
        """读取受限普通操作文件，拒绝链接及共享权限。"""
        directory = directory_fd(path.parent)
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(descriptor, 'rb') as stream:
            info = os.fstat(stream.fileno())
            expected_uid = 1001 if path.name in (TOKEN_PATH.name, UNIFIED_TOKEN_PATH.name) else os.geteuid()
            if not S_ISREG(info.st_mode) or info.st_uid != expected_uid or info.st_mode & 0o077 or info.st_size > 2 * 1024 * 1024:
                raise ValueError('AGY 私有材料权限或大小无效')
            value = json.loads(stream.read(2 * 1024 * 1024 + 1))
        if not isinstance(value, dict):
            raise ValueError('AGY 私有材料格式无效')
        return value

    @contextmanager
    def _locked(self, identity: str):
        """跨进程串行同一会话或账号的实际原生操作。"""
        if not re.fullmatch(r'[a-z0-9-]{1,80}', identity):
            raise ValueError('AGY 操作归属无效')
        descriptor = os.open(self.root / (identity + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(descriptor)
            if not S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError('AGY 操作锁权限无效')
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AgyOperationBusy('AGY 原操作仍在进行，请读取原会话') from None
            yield
        finally:
            os.close(descriptor)

    def _folder(self, identity: str) -> Path:
        """解析已验证的操作目录。"""
        if not re.fullmatch(r'[a-f0-9]{32}', identity):
            raise ValueError('AGY 操作身份无效')
        return self.root / identity

    def _reap(self):
        """恢复时停止过期的未完成授权，保留凭据操作对账材料。"""
        for path in self.root.glob('*/state.json'):
            identity = path.parent.name
            try:
                with self._locked(identity):
                    state = self._read(path)
                    if state.get('phase') in ('retired', 'not_started') or (
                            state.get('phase') == 'completed' and state.get('account_id') is not None):
                        continue
                    age = time.time() - state.get('created_at', 0)
                    if state.get('kind') == 'authorization' and age > TTL_SECONDS:
                        self._stop(state)
                        if state.get('account_id') is None:
                            shutil.rmtree(path.parent)
                            continue
                        if state.get('code_digest'):
                            state['phase'] = 'reconcile'
                        else:
                            state['phase'] = 'expired'
                        atomic_json(path, state)
                    elif state.get('kind') in ('verification', 'quota') and age > 120:
                        self._stop(state)
                        shutil.rmtree(path.parent)
            except AgyOperationBusy:
                continue

    def cleanup(self) -> None:
        """周期回收到期的授权进程，保留关联账号的未知结果。@return 无。"""
        with self.guard, self._locked('start'):
            self._reap()

    def _stop(self, state: dict):
        """只回收记录中同代次的实验原生容器。"""
        name = state.get('container')
        if not name:
            return
        try:
            container = self.client.containers.get(name)
        except Exception as error:
            from docker.errors import NotFound
            if isinstance(error, NotFound):
                return
            raise ValueError('AGY 原生进程状态待核对') from None
        labels = container.labels or {}
        if labels.get('vibebench.agy-operation') != state['operation_id']:
            raise ValueError('AGY 原生进程归属不符')
        container.remove(force=True)

    def _resolve_source_version(self, state: dict, *, document: dict | None = None) -> str:
        """解析本次管理操作应使用的原厂 CLI 版本。
        Unified RT（unified=True）的刷新/导入固定由 1.6.1 执行（即使账号运行时已切回 1.5.20-v2）；
        其余管理操作（含已有账号 OAuth 重授、查用量、查模型/核验、标准 consumer 刷新/导入）跟随账号当前生效内核版本，
        已登记账号无法核实内核版本时直接 fail-closed 报错；新建账号缺省使用 1.5.20。
        @param state 当前操作状态。
        @param document 可选待处理凭据文档。
        @return 已核验的现役原生版本号。
        """
        if state.get('kind') in ('refresh', 'import') and (
                (document or {}).get('unified') is True or state.get('unified') is True):
            return CANDIDATE_161_VERSION
        pinned = state.get('source_version')
        if isinstance(pinned, str) and pinned in ACTIVE_TUI_SOURCES:
            return pinned
        account_id = state.get('account_id')
        if type(account_id) is int and account_id >= 1 and callable(self.source_version_lookup):
            candidate = self.source_version_lookup(account_id)
            if candidate is None:
                return CANDIDATE_VERSION
            if isinstance(candidate, str) and candidate in ACTIVE_TUI_SOURCES:
                return candidate
            raise ValueError('AGY 账号内核版本待核对')
        return CANDIDATE_VERSION

    def _launch(self, folder: Path, state: dict, *, interactive: bool, document: dict | None = None, native_args: list[str] | None = None):
        """按账号目标内核版本启动固定身份的原生进程，镜像标签及完整执行体均核验。"""
        source_version = self._resolve_source_version(state, document=document)
        expected_sha256, _, binary, required_label = ACTIVE_TUI_SOURCES[source_version]
        image = self.client.images.get(self.image)
        labels = image.labels or {}
        # 核验目标版本所需的 agy_tui 能力标签与授权基础镜像身份，缺失直接拒绝。
        if (TUI_BACKEND not in (labels.get(required_label) or '').split(',')
                or labels.get('vibebench.agy-auth-source-sha256') not in (CANDIDATE_SHA256, LEGACY_SOURCE_SHA256)):
            raise ValueError('账号镜像尚未提供固定 AGY 授权能力')
        home, workspace = folder / 'home', folder / 'workspace'
        home.mkdir(mode=0o700, exist_ok=True)
        workspace.mkdir(mode=0o700, exist_ok=True)
        account_id = state.get('account_id')
        self._seed_profile(home, account_id)
        if document is not None:
            use_unified_slot = (
                document.get('unified') is True
                and source_version == CANDIDATE_161_VERSION
                and state.get('kind') in ('refresh', 'import')
            )
            if use_unified_slot:
                # 1.6.1 刷新 Unified RT 需要同时存在 -unified 凭据与 -unified-session 空标记文件。
                atomic_json(home / UNIFIED_TOKEN_PATH, document)
                marker = home / UNIFIED_SESSION_MARKER
                marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                marker.write_bytes(b'')
                marker.chmod(0o600)
            else:
                written = copy.deepcopy(document)
                written.pop('unified', None)
                atomic_json(home / TOKEN_PATH, written)
        for path in [home, workspace, *home.rglob('*')]:
            if path.is_symlink():
                raise ValueError('AGY 私有目录包含链接')
            os.chown(path, 1001, 1001)
        name = 'bench-agy-auth-' + state['operation_id']
        environment = {'HOME': '/home/agy', 'USER': 'agy', 'LANG': 'C.UTF-8', 'TERM': 'xterm-256color',
            'AGY_CLI_DISABLE_AUTO_UPDATE': 'true', 'AGY_CLI_OSC94': 'off', 'AGY_CLI_GRAPHICS': 'off',
            'ANTIGRAVITY_REMOTE_OOB_AUTH': 'true',
            'SSH_CONNECTION': '127.0.0.1 1 127.0.0.1 2', 'NO_PROXY': '127.0.0.1,localhost'}
        if state.get('kind') != 'quota':
            environment['ANTIGRAVITY_SERVER_CSRF_TOKEN'] = secrets.token_urlsafe(32)
        if state.get('proxy_url'):
            environment.update(HTTP_PROXY=state['proxy_url'], HTTPS_PROXY=state['proxy_url'], ALL_PROXY=state['proxy_url'])
        state.update(container=name, phase='starting', source_version=source_version)
        atomic_json(folder / 'state.json', state)
        bootstrap = 'import hashlib,os,sys; p=sys.argv[1]; f=open(p,"rb"); h=hashlib.file_digest(f,"sha256").hexdigest(); f.close(); h==sys.argv[2] or sys.exit(2)\n'
        if state['kind'] == 'refresh' and urlsplit(state['proxy_url']).scheme == 'http':
            # 管理端把同批标准库入口交给隔离容器，保留原厂执行体核验和原代理。命令行不含凭据。
            bootstrap += Path(__file__).with_name('agy_refresh_proxy.py').read_text(encoding='utf-8')
        else:
            bootstrap += 'os.execv(p,[p]+sys.argv[3:])'
        extra = {}
        if type(account_id) is int and account_id >= 1:
            extra['hostname'] = self._profile_hostname(account_id)
        command = list(native_args) if native_args is not None else ([] if interactive else ['--input-format', 'stream-json', '--output-format', 'stream-json'])
        # 1.6.1 引入 Shared Local Server，管理侧一次性容器显式禁用共享守护进程，确保单容器自然退出。
        if source_version != CANDIDATE_VERSION:
            command = ['--no-server', *command]
        # 临时认证容器位于独立桥接 netns，开启 PMTU 黑洞探测（2）并关闭空闲慢启动重置（0）。
        container = self.client.containers.run(self.image, command,
            entrypoint=['python3', '-c', bootstrap, binary, expected_sha256], name=name,
            user='1001:1001', detach=True, stdin_open=True, tty=interactive, read_only=True,
            tmpfs={'/tmp': 'rw,nosuid,nodev,noexec,size=128m'}, cap_drop=['ALL'], security_opt=['no-new-privileges:true'],
            network=self.network, sysctls={'net.ipv4.tcp_mtu_probing': '2', 'net.ipv4.tcp_slow_start_after_idle': '0'}, mem_limit='512m', pids_limit=256, environment=environment,
            **extra,
            labels={'vibebench.agy-operation': state['operation_id']},
            volumes={str(self.host_data / home.relative_to(self.data)): {'bind': '/home/agy', 'mode': 'rw'},
                str(self.host_data / workspace.relative_to(self.data)): {'bind': '/workspace', 'mode': 'rw'}}, working_dir='/workspace')
        return container

    def _send(self, container, value: bytes):
        """向同一原生终端发送已冻结输入，socket 失败交给原操作对账。"""
        connection = container.attach_socket(params={'stdin': True, 'stream': True})
        try:
            connection._sock.settimeout(5)
            connection._sock.sendall(value)
        finally:
            connection.close()

    def start(self, proxy_url: str, account_id: int | None, generation: int | None,
              operation_id: str | None = None, *, source_version: str | None = None) -> dict:
        """生成原生 OOB 链接。@param proxy_url 授权线路。@param account_id 原账号。@param generation 原代次。@param operation_id 网关预占身份。@param source_version 可选新建账号原生版本。@return 会话及链接。"""
        if (account_id is None) != (generation is None) or (account_id is not None and
                (type(account_id) is not int or account_id < 1 or type(generation) is not int or generation < 1)):
            raise ValueError('AGY 授权目标无效')
        if operation_id is not None and (account_id is None or not isinstance(operation_id, str)):
            raise ValueError('AGY 授权预占身份无效')
        if source_version is not None and (account_id is not None or source_version not in ACTIVE_TUI_SOURCES):
            raise ValueError('AGY 管理输入无效')
        identity = operation_id if operation_id is not None else uuid.uuid4().hex
        folder = self._folder(identity)
        with ExitStack() as operation:
            with self.guard, self._locked('start'):
                self._reap()
                if account_id is not None:
                    operation.enter_context(self._locked('account-' + str(account_id)))
                operation.enter_context(self._locked(identity))
                if folder.exists():
                    previous = self._read(folder / 'state.json')
                    if (previous.get('kind') == 'authorization' and previous.get('phase') == 'authorizing'
                            and previous.get('account_id') == account_id and previous.get('generation') == generation
                            and previous.get('proxy_url') == proxy_url
                            and (source_version is None or previous.get('source_version') == source_version)):
                        return {'session_id': identity, 'auth_url': previous['auth_url']}
                    raise ValueError('AGY 原授权操作已结束或归属已变化')
                active = sum(self._read(path).get('phase') in ('starting', 'authorizing', 'code_pending')
                    for path in self.root.glob('*/state.json'))
                if active >= 8:
                    raise ValueError('AGY 授权会话已满')
                # 在建目录前完成内核版本解析，避免已有账号版本核对失败后留下空目录或脏状态。
                resolved_version = self._resolve_source_version({
                    'kind': 'authorization',
                    'account_id': account_id,
                    **({'source_version': source_version} if source_version is not None else {}),
                })
                folder.mkdir(mode=0o700)
                state = {'kind': 'authorization', 'operation_id': identity, 'phase': 'starting',
                    'created_at': time.time(), 'proxy_url': proxy_url, 'account_id': account_id, 'generation': generation,
                    'source_version': resolved_version}
                atomic_json(folder / 'state.json', state)
            return self._start_authorization(folder, state)

    def _start_authorization(self, folder: Path, state: dict) -> dict:
        """启动同一预占会话，整个调用保持操作锁。"""
        selected = False
        is_unified = state.get('source_version') == CANDIDATE_161_VERSION
        try:
            if is_unified:
                container = self._launch(folder, state, interactive=False, native_args=['login', '--no-browser'])
            else:
                container = self._launch(folder, state, interactive=True)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                screen = container.logs(tail=160).decode(errors='replace')[-131072:]
                url = authorization_url(screen)
                if url and (not is_unified or 'Paste the authorization code' in screen):
                    state.update(phase='authorizing', auth_url=url)
                    atomic_json(folder / 'state.json', state)
                    return {'session_id': state['operation_id'], 'auth_url': url}
                if is_unified:
                    reload_fn = getattr(container, 'reload', None)
                    if callable(reload_fn):
                        try:
                            reload_fn()
                        except Exception:
                            pass
                    if getattr(container, 'status', None) == 'exited':
                        break
                elif not selected and 'Select login method:' in screen and '1. Google OAuth' in screen:
                    self._send(container, b'\r')
                    selected = True
                time.sleep(.1)
            raise ValueError('AGY 原生授权链接尚未就绪')
        except Exception:
            self._stop(state)
            state['phase'] = 'failed'
            atomic_json(folder / 'state.json', state)
            raise

    def cancel(self, identity: str) -> dict:
        """结束原会话进程并保留必要的私有对账状态。@param identity 原会话。@return 取消状态。"""
        folder = self._folder(identity)
        with self._locked(identity):
            state = self._read(folder / 'state.json')
            if state.get('kind') == 'authorization':
                if state.get('phase') == 'completed':
                    state['exchange_closed'] = True
                    atomic_json(folder / 'state.json', state)
                    return {'cancelled': False, 'phase': 'reconcile'}
                self._stop(state)
                token_path = UNIFIED_TOKEN_PATH if state.get('source_version') == CANDIDATE_161_VERSION else TOKEN_PATH
                if state.get('phase') == 'failed' and not (folder / 'home' / token_path).exists():
                    state['phase'] = 'cancelled'
                else:
                    state['phase'] = 'reconcile' if state.get('code_digest') else 'cancelled'
                atomic_json(folder / 'state.json', state)
            else:
                raise ValueError('AGY 原授权操作归属无效')
        return {'cancelled': True, 'phase': state['phase']}

    def _retired_result(self, state: dict) -> dict:
        """返回不含凭据的同归属持久终止证明。"""
        return {key: state[key] for key in ('operation_id', 'account_id', 'generation', 'phase')} | {'retired': True}

    def _retire_locked(self, folder: Path, identity: str, account_id: int, generation: int) -> dict:
        """在账号与操作双锁内保存终止记录，阻止迟到请求消费RT。"""
        try:
            state = self._read(folder / 'state.json')
        except FileNotFoundError:
            folder.mkdir(mode=0o700, exist_ok=True)
            state = dict(kind='retired', operation_id=identity, account_id=account_id,
                generation=generation, phase='not_started', created_at=time.time())
        else:
            if state.get('account_id') != account_id or state.get('generation') != generation:
                raise ValueError('AGY 原终止操作归属不符')
            if state.get('phase') not in ('retired', 'not_started'):
                self._stop(state)
                state['phase'] = 'retired'
        atomic_json(folder / 'state.json', state)
        return self._retired_result(state)

    def retire(self, identity: str, account_id: int, generation: int) -> dict:
        """明确终止原操作并持久拒绝迟到重放。@param identity 操作。@param account_id 账号。@param generation 原代次。@return 脱敏终止证明。"""
        if type(account_id) is not int or account_id < 1 or type(generation) is not int or generation < 1:
            raise ValueError('AGY 终止归属无效')
        folder = self._folder(identity)
        with self._locked('account-' + str(account_id)), self._locked(identity):
            return self._retire_locked(folder, identity, account_id, generation)

    def exchange(self, identity: str, code: str) -> dict:
        """将授权码送回同一原生终端。@param identity 会话。@param code 用户提供的授权码。@return 完整原生凭据。"""
        if not isinstance(code, str) or not code.strip() or len(code) > 4096 or any(ord(value) <= 32 or ord(value) >= 127 for value in code.strip()):
            raise ValueError('AGY 授权码格式无效')
        folder = self._folder(identity)
        with self._locked(identity):
            state = self._read(folder / 'state.json')
            if (state.get('kind') != 'authorization' or state.get('exchange_closed')
                    or time.time() > state['created_at'] + TTL_SECONDS):
                raise ValueError('AGY 原授权会话已过期')
            digest = hashlib.sha256(code.strip().encode()).hexdigest()
            if state['phase'] == 'completed':
                if state.get('code_digest') != digest:
                    raise ValueError('AGY 原授权码回执不符')
                return self._read(folder / 'result.json')
            if state['phase'] not in ('authorizing', 'code_pending') or state.get('code_digest', digest) != digest:
                raise ValueError('AGY 原授权操作待核对')
            source_version = state.get('source_version') or CANDIDATE_VERSION
            is_unified = source_version == CANDIDATE_161_VERSION
            token_file = folder / 'home' / (UNIFIED_TOKEN_PATH if is_unified else TOKEN_PATH)
            container = None
            if state['phase'] == 'authorizing':
                state.update(phase='code_pending', code_digest=digest)
                atomic_json(folder / 'state.json', state)
                container = self.client.containers.get(state['container'])
                if is_unified:
                    self._send(container, code.strip().encode() + b'\n')
                else:
                    self._send(container, b'\x1b[200~' + code.strip().encode() + b'\x1b[201~\r')
            elif is_unified and state.get('container'):
                try:
                    container = self.client.containers.get(state['container'])
                except Exception:
                    container = None
            plan_selected = False
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if token_file.exists():
                    document = native_document(self._read(token_file))
                    # 显式写入布尔值，确保 1.6.1 升标与 1.5.20 降级重授在正常提交与重启对账路径保持完全一致。
                    document['unified'] = is_unified
                    self._stop(state)
                    self._sync_profile(folder / 'home', state.get('account_id'))
                    # 授权成功以同线路的已认证身份为准，目录由账号管理流程另行读取。
                    verified = self.verify(document, state['proxy_url'], identity_only=True,
                        account_id=state.get('account_id'), source_version=source_version)
                    # 对账读取同一份核验回执，避免依赖重启后丢失的网关会话。
                    result = {'document': document, **verified, 'proxy_url': state['proxy_url']}
                    atomic_json(folder / 'result.json', result)
                    state['phase'] = 'completed'
                    atomic_json(folder / 'state.json', state)
                    return result
                if is_unified and container is not None:
                    screen = container.logs(tail=160).decode(errors='replace')[-131072:]
                    match = _PLAN_PROMPT_PATTERN.search(screen)
                    if match and not plan_selected:
                        plan_count = int(match.group(1))
                        if plan_count == 1:
                            self._send(container, b'1\n')
                            plan_selected = True
                        else:
                            try:
                                self._send(container, b'q\n')
                            except Exception:
                                pass
                            self._stop(state)
                            if token_file.exists():
                                continue
                            state['phase'] = 'failed'
                            atomic_json(folder / 'state.json', state)
                            raise ValueError(EXCHANGE_MULTI_PLAN_ERROR)
                    reload_fn = getattr(container, 'reload', None)
                    if callable(reload_fn):
                        try:
                            reload_fn()
                        except Exception:
                            pass
                    if getattr(container, 'status', None) == 'exited':
                        if token_file.exists():
                            continue
                        final_screen = container.logs(tail=160).decode(errors='replace')[-131072:]
                        lower = final_screen.lower()
                        if 'no plan found for this account' in lower:
                            self._stop(state)
                            state['phase'] = 'failed'
                            atomic_json(folder / 'state.json', state)
                            raise ValueError(EXCHANGE_NO_PLAN_ERROR)
                        if 'invalid_grant' in lower:
                            self._stop(state)
                            state['phase'] = 'failed'
                            atomic_json(folder / 'state.json', state)
                            raise ValueError(EXCHANGE_INVALID_GRANT_ERROR)
                        break
                time.sleep(.1)
            raise ValueError('AGY 原生认证仍待完成，请查询原会话')

    def _model_names(self, access: dict, proxy_url: str, *, account_id: int | None = None,
                     source_version: str | None = None) -> list[str]:
        """在独立受限容器内读取已认证凭据可见的 CLI 模型名。"""
        from docker.errors import APIError
        from requests.exceptions import RequestException

        identity = uuid.uuid4().hex
        folder = self._folder(identity)
        folder.mkdir(mode=0o700)
        state = {'kind': 'verification', 'operation_id': identity, 'created_at': time.time(), 'proxy_url': proxy_url}
        if account_id is not None:
            state['account_id'] = account_id
        if isinstance(source_version, str) and source_version in ACTIVE_TUI_SOURCES:
            state['source_version'] = source_version
        try:
            container = self._launch(folder, state, interactive=False, document=access, native_args=['models'])
            if container.wait(timeout=25).get('StatusCode') != 0:
                return []
            output = container.logs()[:1048576].decode(errors='replace')
            return sorted(set(re.findall(r'\b(?:gemini|claude|gpt)-[A-Za-z0-9_.-]+', output)))
        except (APIError, RequestException, TimeoutError):
            return []
        finally:
            self._stop(state)
            self._sync_profile(folder / 'home', account_id)
            shutil.rmtree(folder)

    def quota(self, document: dict, proxy_url: str, *, account_id: int | None = None) -> dict:
        """通过单次原厂 agy -p /usage --output-format json 查询共享额度，自然退出并复用账号持久设备骨架。"""
        from docker.errors import APIError
        from requests.exceptions import RequestException

        document = native_document(document)
        expiry = datetime.fromisoformat(document['token']['expiry'].replace('Z', '+00:00')).timestamp()
        if expiry <= time.time() + 60:
            raise ValueError('AGY 访问凭据有效期不足')
        identity = uuid.uuid4().hex
        folder = self._folder(identity)
        folder.mkdir(mode=0o700)
        state = {'kind': 'quota', 'operation_id': identity, 'created_at': time.time(), 'proxy_url': proxy_url}
        if account_id is not None:
            state['account_id'] = account_id
        access = copy.deepcopy(document)
        access['token'].pop('refresh_token', None)
        observed_at_ms = int(time.time() * 1000)
        try:
            container = self._launch(folder, state, interactive=False, document=access,
                native_args=['-p', '/usage', '--output-format', 'json', '--print-timeout', '25s'])
            try:
                status_code = container.wait(timeout=35).get('StatusCode')
            except (APIError, RequestException, TimeoutError):
                raise ValueError('AGY 平台额度读取失败') from None
            try:
                raw_stdout = container.logs(stdout=True, stderr=False)[:1048576].decode(errors='replace')
            except TypeError:
                raw_stdout = container.logs()[:1048576].decode(errors='replace')
            if status_code != 0:
                try:
                    failed = _parse_cli_json(raw_stdout)
                except ValueError:
                    failed = None
                _check_quota_error(failed.get('error') if isinstance(failed, dict) else None)
                raise ValueError('AGY 平台额度读取失败')
        finally:
            self._stop(state)
            self._sync_profile(folder / 'home', account_id)
            shutil.rmtree(folder)

        from agy_runtime.models import decode_cli_usage_quota

        decoded = _parse_cli_json(raw_stdout)
        if decoded.get('status') == 'ERROR':
            _check_quota_error(decoded.get('error'))
        return {
            'platform_quota': decode_cli_usage_quota(decoded, observed_at_ms),
            'source_version': state.get('source_version') or CANDIDATE_VERSION,
            'source_observed_at_ms': observed_at_ms,
        }

    def verify(self, document: dict, proxy_url: str, *, include_quota: bool = False, identity_only: bool = False,
               account_id: int | None = None, source_version: str | None = None) -> dict:
        """使用 AT-only 原生进程读取账号状态。@param document 原生凭据。@param proxy_url 固定代理。@param include_quota 同时读取平台额度。@param identity_only 只核验认证身份。@param account_id 可选账号ID以复用持久设备骨架。@param source_version 可选已冻结原生版本。@return 真实身份及所请求的观测。"""
        document = native_document(document)
        expiry = datetime.fromisoformat(document['token']['expiry'].replace('Z', '+00:00')).timestamp()
        if expiry <= time.time() + 60:
            raise ValueError('AGY 访问凭据有效期不足')
        identity = uuid.uuid4().hex
        folder = self._folder(identity)
        folder.mkdir(mode=0o700)
        state = {'kind': 'verification', 'operation_id': identity, 'created_at': time.time(), 'proxy_url': proxy_url}
        if account_id is not None:
            state['account_id'] = account_id
        if isinstance(source_version, str) and source_version in ACTIVE_TUI_SOURCES:
            state['source_version'] = source_version
        access = copy.deepcopy(document)
        access['token'].pop('refresh_token', None)
        # 与轻量 /usage 对齐：在选核与启动容器前即冻结版本观测时刻，避免 LS 启动耗时掩盖并发回切。
        source_observed_at_ms = int(time.time() * 1000)
        try:
            container = self._launch(folder, state, interactive=False, document=access)
            deadline = time.monotonic() + 20
            port = None
            while time.monotonic() < deadline:
                for path in (folder / 'home/.gemini/antigravity-cli/log').glob('*.log'):
                    hits = re.findall(r'Language server listening on random port at (\d+) for HTTP\b', path.read_text(errors='replace'))
                    if hits:
                        port = int(hits[-1])
                        break
                if port:
                    break
                time.sleep(.1)
            if not port:
                raise ValueError('AGY 账号状态服务未就绪')
            code = f'''from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException
import json,os,sys,time

def read(method):
    attempts = 5 if method == 'GetUserStatus' else (2 if method == 'RetrieveUserQuotaSummary' else 1)
    budget = {float(USER_STATUS_RPC_BUDGET_SECONDS)!r} if method == 'GetUserStatus' else 40.0
    deadline = time.monotonic() + budget
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection = HTTPConnection('127.0.0.1',int(sys.argv[1]),timeout=min(20.0,remaining))
        try:
            connection.request('POST','/exa.language_server_pb.LanguageServerService/'+method,sys.argv[2].encode(),
                {{'Content-Type':'application/json','x-codeium-csrf-token':os.environ['ANTIGRAVITY_SERVER_CSRF_TOKEN']}})
            response = connection.getresponse()
            body = response.read(1048577)
            if response.status==200 and len(body)<=1048576:
                decoded = json.loads(body)
                ready = isinstance(decoded, dict) and (
                    isinstance((decoded.get('userStatus') or {{}}).get('email'), str)
                    and bool(decoded['userStatus']['email'].strip())
                    if method == 'GetUserStatus' else bool(decoded.get('response'))
                )
                if attempt + 1 >= attempts or ready:
                    return decoded
        except (OSError,HTTPException,ValueError):
            pass
        finally:
            connection.close()
        if attempt + 1 < attempts:
            delay = 0.25 if method == 'GetUserStatus' else 0.5
            if deadline - time.monotonic() <= delay:
                break
            time.sleep(delay)
    return None

with ThreadPoolExecutor(max_workers=len(sys.argv[3:])) as pool:
    print(json.dumps(dict(zip(sys.argv[3:],pool.map(read,sys.argv[3:])))))
'''
            rpc = ['python3', '-c', code, str(port)]
            observed_at_ms = int(time.time() * 1000)
            result = container.exec_run([*rpc, '{}', 'GetUserStatus'], user='1001:1001')
            status_response = json.loads(result.output).get('GetUserStatus') if result.exit_code == 0 else None
            if not isinstance(status_response, dict) or not isinstance(status_response.get('userStatus'), dict):
                raise ValueError('AGY 已认证状态读取失败')
            status = status_response['userStatus']
            email = status.get('email')
            if not isinstance(email, str) or not email.strip() or len(email) > 320:
                raise ValueError('AGY 已认证身份缺失')
            if identity_only:
                return {'email_address': email.strip()}
            from docker.errors import APIError
            from requests.exceptions import RequestException

            methods = ['GetAvailableModels', 'RetrieveUserQuotaSummary'] if include_quota else ['GetAvailableModels']
            responses = {}
            try:
                catalog = container.exec_run([*rpc, '{"forceRefresh":true}' if include_quota else '{}', *methods],
                    user='1001:1001')
                if catalog.exit_code == 0:
                    decoded = json.loads(catalog.output)
                    if isinstance(decoded, dict):
                        responses = decoded
            except (APIError, RequestException, TimeoutError, ValueError):
                # 账号身份已核验。暂时无法读取目录和额度时保留观测缺口。
                pass
        finally:
            self._stop(state)
            self._sync_profile(folder / 'home', account_id)
            shutil.rmtree(folder)

        # 状态服务先退出，避免两份 CLI 争用同一容器的内存。发送模型仍需与同版本目录交叉确认。
        names = self._model_names(access, proxy_url, account_id=account_id,
                                  source_version=state.get('source_version'))
        from agy_runtime.models import decode_catalog, decode_media_support, decode_quota

        mapping = {}
        media_inputs = {}
        raw_catalog = responses.get('GetAvailableModels')
        if names and raw_catalog is not None:
            try:
                observed = decode_catalog(raw_catalog)
                mapping = {name: observed[name] for name in names if name in observed}
                media_inputs = decode_media_support(raw_catalog, mapping)
            except (ValueError, TypeError, KeyError):
                # 缺失的枚举不能用模型名猜测，身份和额度仍采用各自已观测的数据。
                mapping = {}
        source_version = state.get('source_version') or '1.5.9'
        verified = {'email_address': email.strip(), 'source_version': source_version,
            'source_observed_at_ms': source_observed_at_ms, 'capabilities': {'source': f'agy:{source_version}:native',
            'observed_at_ms': observed_at_ms, 'models': names,
            'model_mappings': mapping, 'model_mapping_status': 'observed' if mapping else 'unavailable',
            'media_inputs': media_inputs, 'png_inputs': {name: formats['image/png']
                for name, formats in media_inputs.items() if 'image/png' in formats},
            'provider': {key: status[key] for key in ('planStatus', 'userTier') if key in status}}}
        if include_quota:
            verified['platform_quota'] = decode_quota(responses.get('RetrieveUserQuotaSummary'),
                responses.get('GetAvailableModels'), status, observed_at_ms)
        return verified

    def refresh(self, identity: str, account_id: int, generation: int, document: dict, proxy_url: str) -> dict:
        """在同账号锁内执行一次原生刷新并保存回执。@param identity 操作ID。@param account_id 账号。@param generation 原代次。@param document 权威凭据。@param proxy_url 代理。@return 私有刷新结果。"""
        # 固定宿主更新器也会导入本模块，Docker HTTP 依赖只在执行刷新时加载。
        from requests.exceptions import ReadTimeout

        document = native_document(document)
        if type(account_id) is not int or account_id < 1 or type(generation) is not int or generation < 1:
            raise ValueError('AGY 刷新归属无效')
        folder = self._folder(identity)
        with self._locked('account-' + str(account_id)):
            fingerprint = hashlib.sha256(json.dumps([account_id, generation, document, proxy_url], sort_keys=True).encode()).hexdigest()
            if folder.exists():
                state = self._read(folder / 'state.json')
                if state.get('request_digest') != fingerprint or state.get('kind') != 'refresh':
                    raise ValueError('AGY 原刷新操作归属不符')
                if state['phase'] == 'completed':
                    return self._read(folder / 'result.json')
                raise ValueError('AGY 原刷新结果待对账')
            # 在建目录与落盘状态前先完成内核版本解析；未启动原厂写者时的前置失败不留 reconcile 残局，
            # 后续 recover-status 可直接产出 not_started/retired 证明解除网关门禁。
            is_unified = document.get('unified') is True
            source_version = self._resolve_source_version(
                {'kind': 'refresh', 'account_id': account_id, 'unified': is_unified},
                document=document,
            )
            folder.mkdir(mode=0o700)
            state = {'kind': 'refresh', 'operation_id': identity, 'account_id': account_id, 'generation': generation,
                'phase': 'pending', 'created_at': time.time(), 'proxy_url': proxy_url, 'request_digest': fingerprint,
                'source_version': source_version, 'unified': is_unified}
            atomic_json(folder / 'state.json', state)
            # 只在唯一管理副本设置到期，强制原生刷新；权威数据库和在途 AT 保持原值。
            atomic_json(folder / 'input.json', document)
            pending = copy.deepcopy(document)
            pending['token']['expiry'] = '1970-01-01T00:00:00Z'
            stage, status = 'start_refresh', 'retrying'
            try:
                container = self._launch(folder, state, interactive=False, document=pending, native_args=['models'])
                stage = 'refresh'
                try:
                    exit_code = container.wait(timeout=45).get('StatusCode')
                except (ReadTimeout, TimeoutError):
                    exit_code = None
                    state.setdefault('first_failure', stage)
                explicit_rejection = False
                if exit_code != 0:
                    # 只识别结构化的 OAuth 拒绝标记，原生输出可能含私有数据。
                    try:
                        output = container.logs(tail=80)
                        explicit_rejection = isinstance(output, bytes) and re.search(
                            rb'"error"\s*:\s*"invalid_grant"', output[-65536:]) is not None
                    except Exception:
                        pass
                # 原生可能已写入新凭据，随后才在模型目录卡住。确认唯一写者退出后再读取。
                stage = 'stop_refresh'
                self._stop(state)
                if exit_code != 0 and not explicit_rejection:
                    explicit_rejection = _native_refresh_rejected(folder)
                self._sync_profile(folder / 'home', account_id)
                stage = 'credential_file'
                try:
                    updated = self._refresh_document(folder, state)
                except (OSError, ValueError):
                    if explicit_rejection:
                        stage, status = 'refresh', 'reauthorization_required'
                    raise
                if datetime.fromisoformat(updated['token']['expiry'].replace('Z', '+00:00')).timestamp() <= time.time() + 60:
                    if (exit_code == os.EX_TEMPFAIL and urlsplit(proxy_url).scheme == 'http'
                            and not explicit_rejection and secrets.compare_digest(
                                json.dumps(updated['token'], sort_keys=True), json.dumps(pending['token'], sort_keys=True))):
                        # 原写者已退出、所有 OAuth 隧道均未交付，且仍是本操作的强制过期副本。
                        # 后台凭同一操作的终止回执解除刷新占用，后续请求可重新发起正常续期。
                        state.update(phase='retired', first_failure='refresh')
                        atomic_json(folder / 'state.json', state)
                        raise ValueError('AGY 原生刷新结果待对账')
                    stage, status = ('refresh', 'reauthorization_required') if explicit_rejection else (
                        'credential_expiry', 'needs_check')
                    raise ValueError('AGY 刷新后的有效期不足')
                stage = 'identity_check'
                verified = self.verify(updated, proxy_url, identity_only=True, account_id=account_id)
                stage = 'receipt'
                return self._save_refresh_result(folder, state, updated, verified)
            except Exception:
                if state['phase'] == 'retired':
                    raise
                state.setdefault('first_failure', stage)
                state.update(phase='reconcile', recovery_status=status)
                atomic_json(folder / 'state.json', state)
                if stage == 'identity_check':
                    # 新凭据已经落盘。持锁方直接复用后台的只读核验，避免等待同一把锁或再次消费 RT。
                    result = self._recover_refresh(folder, state)
                    if 'document' in result:
                        return result
                else:
                    self._stop(state)
                raise ValueError('AGY 原生刷新结果待对账') from None

    def _save_refresh_result(self, folder: Path, state: dict, document: dict, verified: dict) -> dict:
        """持久保存已核验的同操作凭据及首次失败摘要。"""
        outcome = {'document': document, **verified, 'proxy_url': state['proxy_url'],
            **{key: state[key] for key in ('operation_id', 'account_id', 'generation')}}
        if 'first_failure' in state:
            outcome['first_failure'] = state['first_failure']
        atomic_json(folder / 'result.json', outcome)
        state.update(phase='completed', recovery_status='ready')
        atomic_json(folder / 'state.json', state)
        return outcome

    def _recover_refresh(self, folder: Path, state: dict) -> dict:
        """只核对原刷新落盘的 AT，重启后保持首次失败。"""
        stage, status, expiry = 'stop_refresh', 'retrying', None
        try:
            self._stop(state)
            stage = 'credential_file'
            if state.get('recovery_status') == 'reauthorization_required':
                status = 'reauthorization_required'
                raise ValueError('AGY OAuth 明确拒绝原刷新')
            document = self._refresh_document(folder, state)
            expiry = datetime.fromisoformat(document['token']['expiry'].replace('Z', '+00:00')).timestamp()
            stage = 'credential_expiry'
            if expiry <= time.time() + 60:
                status = 'needs_check'
                raise ValueError('AGY 原刷新材料有效期不足')
            stage = 'identity_check'
            verified = self.verify(document, state['proxy_url'], identity_only=True, account_id=state.get('account_id'))
            stage = 'receipt'
            return self._save_refresh_result(folder, state, document, verified)
        except Exception:
            if stage == 'credential_file' and status == 'retrying':
                status = 'needs_check'
            state.setdefault('first_failure', stage)
            state.update(phase='reconcile', recovery_status=status)
            atomic_json(folder / 'state.json', state)
            return {key: state[key] for key in ('operation_id', 'account_id', 'generation',
                'first_failure', 'recovery_status')} | {'expires_at': int(expiry) if expiry else None}

    def _refresh_document(self, folder: Path, state: dict | None = None) -> dict:
        """优先保留已落盘的新 RT，原生省略时沿用原操作输入；保留 Unified 槽位标记及手工替换 RT 的显式 unified=False 清标。"""
        unified_path = folder / 'home' / UNIFIED_TOKEN_PATH
        use_unified = bool((state or {}).get('unified') is True) or unified_path.exists()
        value = self._read(unified_path if use_unified else folder / 'home' / TOKEN_PATH)
        original_input = None
        if use_unified:
            value['unified'] = True
        else:
            try:
                original_input = self._read(folder / 'input.json')
            except FileNotFoundError:
                original_input = None
            if isinstance(original_input, dict) and original_input.get('unified') is False:
                value['unified'] = False
        if isinstance(value.get('token'), dict) and 'refresh_token' not in value['token']:
            if original_input is None:
                original_input = self._read(folder / 'input.json')
            value['token']['refresh_token'] = original_input['token']['refresh_token']
        return native_document(value)

    def prepare_import(self, identity: str, account_id: int, generation: int, document: dict, proxy_url: str) -> dict:
        """持久保存候选并按需刷新，再执行AT-only核验。@param identity 操作。@param account_id 账号。@param generation 原代次。@param document 候选。@param proxy_url 代理。@return 可恢复的私有回执。"""
        document = native_document(document)
        if type(account_id) is not int or account_id < 1 or type(generation) is not int or generation < 1:
            raise ValueError('AGY 导入归属无效')
        folder = self._folder(identity)
        with self._locked('account-' + str(account_id)):
            fingerprint = hashlib.sha256(json.dumps([account_id, generation, document, proxy_url], sort_keys=True).encode()).hexdigest()
            if folder.exists():
                state = self._read(folder / 'state.json')
                if state.get('kind') != 'import' or state.get('request_digest') != fingerprint or state.get('phase') != 'completed':
                    raise ValueError('AGY 原导入操作待核对')
                return self._read(folder / 'result.json')
            # 导入前置版本解析在落盘状态前执行，避免原厂写者未启动就进入人工对账。
            is_unified = document.get('unified') is True
            source_version = self._resolve_source_version(
                {'kind': 'import', 'account_id': account_id, 'unified': is_unified},
                document=document,
            )
            folder.mkdir(mode=0o700)
            state = dict(kind='import', operation_id=identity, account_id=account_id, generation=generation,
                phase='pending', created_at=time.time(), proxy_url=proxy_url, request_digest=fingerprint,
                source_version=source_version, unified=is_unified)
            atomic_json(folder / 'state.json', state)
            atomic_json(folder / 'input.json', document)
            try:
                expiry = datetime.fromisoformat(document['token']['expiry'].replace('Z', '+00:00')).timestamp()
                if expiry <= time.time() + 60:
                    # 旧AT到期时由同一操作持有RT，用候选线路刷新后再核验身份。
                    pending = copy.deepcopy(document)
                    pending['token']['expiry'] = '1970-01-01T00:00:00Z'
                    container = self._launch(folder, state, interactive=False, document=pending, native_args=['models'])
                    if container.wait(timeout=45).get('StatusCode') != 0:
                        raise ValueError('AGY 候选线路刷新未完成')
                    document = self._refresh_document(folder, state)
                    self._stop(state)
                    self._sync_profile(folder / 'home', account_id)
                outcome = {'document': document, **self.verify(document, proxy_url, account_id=account_id), 'proxy_url': proxy_url}
                atomic_json(folder / 'result.json', outcome)
                state['phase'] = 'completed'
                atomic_json(folder / 'state.json', state)
                return outcome
            except Exception:
                self._stop(state)
                state['phase'] = 'reconcile'
                atomic_json(folder / 'state.json', state)
                raise ValueError('AGY 原导入结果待核对') from None

    def recover(self, identity: str, account_id: int, generation: int, *, report_status: bool = False) -> dict:
        """恢复同操作当前私有材料。@param identity 操作。@param account_id 账号。@param generation 原代次。@param report_status 是否返回受控恢复状态。@return 私有回执。"""
        if type(account_id) is not int or account_id < 1 or type(generation) is not int or generation < 1:
            raise ValueError('AGY 对账归属无效')
        folder = self._folder(identity)
        with self._locked('account-' + str(account_id)), self._locked(identity):
            try:
                state = self._read(folder / 'state.json')
            except FileNotFoundError:
                return self._retire_locked(folder, identity, account_id, generation)
            if (state.get('account_id') != account_id or state.get('generation') != generation
                    or state.get('kind') not in ('refresh', 'authorization', 'import', 'retired')):
                raise ValueError('AGY 原操作归属不符')
            if state.get('phase') in ('retired', 'not_started'):
                return self._retired_result(state)
            if state.get('phase') == 'completed':
                result = self._read(folder / 'result.json')
                if state['kind'] == 'refresh':
                    expiry = datetime.fromisoformat(result['document']['token']['expiry'].replace('Z', '+00:00')).timestamp()
                    if expiry <= time.time() + 60:
                        if report_status:
                            return {'operation_id': identity, 'account_id': account_id, 'generation': generation,
                                'recovery_status': 'needs_check', 'first_failure': state.get('first_failure', 'credential_expiry')}
                        raise ValueError('AGY 原刷新材料有效期不足')
                if state['kind'] == 'authorization':
                    if result.get('proxy_url', state['proxy_url']) != state['proxy_url']:
                        raise ValueError('AGY 原授权回执线路不符')
                    result['proxy_url'] = state['proxy_url']
                    if isinstance(result.get('document'), dict):
                        result['document'].setdefault('unified', state.get('source_version') == CANDIDATE_161_VERSION)
                return result | {'operation_id': identity, 'account_id': account_id, 'generation': generation}
            if state['kind'] == 'refresh':
                result = self._recover_refresh(folder, state)
                if 'document' not in result and not report_status:
                    raise ValueError('AGY 原生刷新结果待对账')
                return result
            if state.get('kind') == 'authorization' and not state.get('code_digest'):
                if report_status and state.get('phase') in ('starting', 'failed', 'expired', 'cancelled'):
                    return self._retire_locked(folder, identity, account_id, generation)
                if report_status:
                    return {'operation_id': identity, 'account_id': account_id, 'generation': generation,
                        'recovery_status': 'authorizing'}
                raise ValueError('AGY 原授权码尚待提交')
            if report_status and state.get('kind') == 'import':
                return {'operation_id': identity, 'account_id': account_id, 'generation': generation,
                    'recovery_status': 'needs_check'}
            # 先结束原唯一 RT 进程，再核对已原子保存的当前材料；恢复仅使用 AT。
            self._stop(state)
            if state['kind'] == 'import':
                refreshed_slot = UNIFIED_TOKEN_PATH if state.get('unified') is True else TOKEN_PATH
                document = (self._refresh_document(folder, state)
                            if (folder / 'home' / refreshed_slot).exists()
                            else native_document(self._read(folder / 'input.json')))
                verified = self.verify(document, state['proxy_url'], identity_only=False, account_id=account_id)
            else:
                source_version = state.get('source_version') or CANDIDATE_VERSION
                is_unified = source_version == CANDIDATE_161_VERSION
                token_file = folder / 'home' / (UNIFIED_TOKEN_PATH if is_unified else TOKEN_PATH)
                if not token_file.exists():
                    # 授权流程从未消费账号原有 RT；写者已退出且确认未落盘新凭据时直接退役解封，避免永久锁死在 reconcile。
                    return self._retire_locked(folder, identity, account_id, generation)
                document = native_document(self._read(token_file))
                document['unified'] = is_unified
                verified = self.verify(document, state['proxy_url'], identity_only=True,
                    account_id=account_id, source_version=source_version)
            outcome = {'document': document, **verified, 'proxy_url': state['proxy_url'], 'account_id': account_id,
                'generation': generation, 'operation_id': identity}
            atomic_json(folder / 'result.json', outcome)
            state['phase'] = 'completed'
            atomic_json(folder / 'state.json', state)
            return outcome

    def authorization_proxy_references(self, operations: list[str]) -> dict:
        """读取网关仍持有的授权线路。@param operations 原凭据操作。@return 内部目录引用。"""
        if not isinstance(operations, list) or any(not isinstance(item, str) for item in operations):
            raise ValueError('AGY 原授权操作无效')
        references = []
        for identity in operations:
            try:
                state = self._read(self._folder(identity) / 'state.json')
            except FileNotFoundError:
                # 授权驱动先保存状态再返回会话；未启动的刷新或导入没有已冻结的授权线路。
                continue
            if state.get('operation_id') != identity:
                raise ValueError('AGY 原操作归属不符')
            if state.get('kind') != 'authorization' or state.get('phase') not in (
                    'starting', 'authorizing', 'code_pending', 'completed', 'reconcile'):
                continue
            if state['proxy_url']:
                references.append([identity, state['proxy_url']])
        return {'references': references}

    def handle(self, action: str, value: dict) -> dict:
        """分派受信管理请求，严格限定每类输入。@param action 固定操作。@param value 私有请求。@return 原生结果。"""
        if not isinstance(value, dict) or action not in _ALLOWED_ACTION_FIELDS:
            raise ValueError('AGY 管理输入无效')
        fields = _ALLOWED_ACTION_FIELDS[action]
        if action == 'start' and value.get('replace_proxy') is True and value.get('account_id') is not None:
            fields = fields | {'replace_proxy'}
        if action == 'start' and 'operation_id' in value and value.get('account_id') is not None:
            fields = fields | {'operation_id'}
        if action == 'start' and 'source_version' in value:
            if value.get('account_id') is not None or value['source_version'] not in ACTIVE_TUI_SOURCES:
                raise ValueError('AGY 管理输入无效')
            fields = fields | {'source_version'}
        if action == 'verify':
            if 'account_id' in value:
                if type(value['account_id']) is not int or value['account_id'] < 1:
                    raise ValueError('AGY 管理输入无效')
                fields = fields | {'account_id'}
            if 'quota_only' in value:
                if type(value['quota_only']) is not bool:
                    raise ValueError('AGY 管理输入无效')
                fields = fields | {'quota_only'}
            if 'source_version' in value:
                if ('account_id' in value or value.get('quota_only') is True
                        or value['source_version'] not in ACTIVE_TUI_SOURCES):
                    raise ValueError('AGY 管理输入无效')
                fields = fields | {'source_version'}
        if set(value) != fields:
            raise ValueError('AGY 管理输入无效')
        if 'proxy_url' in value and (not isinstance(value['proxy_url'], str) or len(value['proxy_url']) > 8192 or any(ord(c) < 32 for c in value['proxy_url'])):
            raise ValueError('AGY 代理配置无效')
        if action == 'start':
            return self.start(value['proxy_url'], value['account_id'], value['generation'],
                value.get('operation_id'), source_version=value.get('source_version'))
        if action == 'exchange':
            return self.exchange(value['session_id'], value['code'])
        if action == 'cancel':
            return self.cancel(value['session_id'])
        if action == 'verify':
            if value.get('quota_only') is True:
                return self.quota(value['document'], value['proxy_url'], account_id=value.get('account_id'))
            if 'account_id' in value:
                return self.verify(value['document'], value['proxy_url'], include_quota=True, account_id=value['account_id'])
            return self.verify(value['document'], value['proxy_url'], include_quota=True,
                source_version=value.get('source_version'))
        if action == 'refresh':
            return self.refresh(value['operation_id'], value['account_id'], value['generation'], value['document'], value['proxy_url'])
        if action == 'retire':
            return self.retire(value['operation_id'], value['account_id'], value['generation'])
        if action == 'prepare':
            return self.prepare_import(value['operation_id'], value['account_id'], value['generation'], value['document'], value['proxy_url'])
        if action == 'proxy-references':
            return self.authorization_proxy_references(value['operations'])
        try:
            return self.recover(value['operation_id'], value['account_id'], value['generation'],
                report_status=action == 'recover-status')
        except AgyOperationBusy:
            if action != 'recover-status':
                raise
            # 仍有实际写者持有文件锁。调用方只等待，并再次读取同范围的持久回执。
            return {**value, 'recovery_status': 'in_flight'}
