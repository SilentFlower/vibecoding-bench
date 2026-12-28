"""Cc2ApiClient 客户端、账号 Profile/凭据同步与软删恢复辅助模块。"""
from __future__ import annotations

from cli_telemetry_policy import cli_telemetry_environment
from cluster_store import ClusterStore
from database_migrations import apply_migrations
from fastapi import HTTPException
from login_drafts import LoginDraftStore
from pathlib import Path
from system_update_gate import startup_database_verified
from topic_library import decode_followups
from topic_library import encode_followups
from topic_library import parse_topics
from typing import Literal
from typing import Optional
import json
import os
import re
import sqlite3
import threading
import uuid
from main_runtime_bridge import main_module as _m


class Cc2ApiClient:
    """封装 orchestrator 到 cc2api 管理 API 的受信任调用。"""

    def __init__(
        self,
        base_url: str,
        admin_password: str,
        timeout_sec: float,
    ) -> None:
        """
        初始化 cc2api 客户端。

        :param base_url: cc2api 根地址
        :param admin_password: 管理 API Bearer 密码
        :param timeout_sec: 单次请求超时秒数
        :return: None
        """
        self.base_url = base_url.rstrip("/")
        self.admin_password = admin_password
        self.timeout_sec = max(1.0, float(timeout_sec))

    def is_configured(self) -> bool:
        """
        判断 cc2api 集成是否具备最小配置。

        :return: base URL 和管理密码都存在时返回 True
        """
        return bool(self.base_url and self.admin_password)

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        *, timeout: float | None = None,
    ) -> dict | list[dict]:
        """
        发送管理 API JSON 请求。

        :param method: HTTP 方法
        :param path: 以 `/` 开头的管理 API 路径
        :param body: 可选 JSON 请求体
        :param timeout: 特定内部维护请求的最长等待时长。
        :return: JSON对象；原生准备批量GET为有界对象数组。
        """
        if not self.is_configured():
            raise ValueError("cc2api 集成尚未配置")
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        update_proof = _m().UPDATE_GATE.proof() if os.environ.get('V3_UPDATE_GATE_DIR') else None
        request = _m().urllib.request.Request(
            f"{self.base_url}{path}",
            data=payload,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.admin_password}",
                **({'x-v3-update-admission': update_proof, 'x-v3-service-token': os.environ.get('V3_INTERNAL_TOKEN', '')}
                    if update_proof else {}),
                **({"x-v3-service-token": os.environ.get("V3_INTERNAL_TOKEN", "")} if
                    (path == "/admin/accounts" and body and body.get("cli_identity"))
                    or path == '/admin/runtime/credential-capabilities'
                    or (body and body.get('system_install') and re.fullmatch(r'/admin/runtime/accounts/[0-9]+/lease', path))
                    or re.fullmatch(r'/admin/runtime/accounts/[0-9]+/proxy-selection', path)
                    or re.fullmatch(r'/admin/accounts/[0-9]+/work-control', path)
                    or re.fullmatch(r'/admin/runtime/task-proxy-operations/[a-f0-9]{32}/claim', path)
                    or re.fullmatch(r"/admin/accounts/[0-9]+/(?:oauth-ownership|oauth-credentials/(?:import(?:/[a-f0-9]{32})?|recover-refresh)|cli-process/import)", path) else {}),
            },
        )
        try:
            with _m().urllib.request.urlopen(request, timeout=self.timeout_sec if timeout is None else timeout) as response:
                raw = response.read(2 * 1024 * 1024)
        except _m().urllib.error.HTTPError as exc:
            raw = exc.read(4096)
            detail = f"HTTP {exc.code}"
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    detail = _m()._redact_cc2api_error(data.get("error") or data.get("detail") or detail)
            except json.JSONDecodeError:
                pass
            message = f"cc2api 请求失败：{detail}"
            if _m()._cc2api_error_detail_is_permanent(detail):
                raise ValueError(message) from exc
            if exc.code in (401, 403, 408, 429) or exc.code >= 500:
                raise ConnectionError(message) from exc
            raise ValueError(message) from exc
        except (_m().urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ConnectionError("cc2api 请求失败：网络不可用") from exc

        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError as exc:
            raise ValueError("cc2api 响应不是有效 JSON") from exc
        # 该批量只读接口定义为数组，其余管理接口继续要求对象，避免放宽全局合同。
        if method == 'GET' and path == '/admin/native-preparations':
            if not isinstance(data, list) or len(data) > 4096 or any(not isinstance(item, dict) for item in data):
                raise ValueError('原生准备状态响应必须是有界对象数组')
            return data
        if not isinstance(data, dict):
            raise ValueError("cc2api 响应必须是 JSON object")
        return data

    def list_accounts(self, *, require_complete: bool = False,
                      platform: Literal["claude_code", "antigravity", "all"] | None = None) -> list[dict]:
        """
        分页读取网关账号。

        :param require_complete: 缺失证明要求完整分页与有效 ID，不能把坏响应当作空列表
        :param platform: 账号平台筛选，省略时沿用网关默认平台
        :return: cc2api Account object 列表
        """
        page = 1
        accounts: list[dict] = []
        while True:
            query: dict[str, int | str] = {"page": page, "page_size": 100}
            if platform is not None:
                query["platform"] = platform
            data = self._request("GET", "/admin/accounts?" + _m().urllib.parse.urlencode(query))
            rows = data.get("data")
            if not isinstance(rows, list):
                raise ValueError("cc2api 账号列表响应无效")
            if require_complete:
                total = data.get("total")
                metadata = (data.get("page"), data.get("page_size"), total, data.get("total_pages"))
                # 解绑依赖“不存在”的结论，缺页、坏行或重复 ID 都不能成为删除证明。
                if (any(type(value) is not int for value in metadata) or total < 0
                        or metadata[0] != page or metadata[1] != 100 or metadata[3] != (total + 99) // 100
                        or len(rows) != min(100, max(0, total - (page - 1) * 100))
                        or any(not isinstance(row, dict) or type(row.get("id")) is not int
                            or row["id"] <= 0 for row in rows)):
                    raise ValueError("cc2api 账号列表不完整，无法确认原绑定已删除")
            accounts.extend(row for row in rows if isinstance(row, dict))
            total_pages = int(data.get("total_pages") or 1)
            if page >= total_pages:
                if require_complete and (len(accounts) != total or len({row["id"] for row in accounts}) != total):
                    raise ValueError("cc2api 账号列表不完整，无法确认原绑定已删除")
                return accounts
            page += 1

    def create_account(self, payload: dict) -> dict:
        """
        创建 cc2api OAuth 账号。

        :param payload: cc2api CreateAccountRequest 字段
        :return: 新建后的 Account object
        """
        return self._request("POST", "/admin/accounts", payload)

    def update_subscription_metadata(self, account_id: int, payload: dict) -> dict:
        """局部同步官方套餐字段，不携带或覆盖轮换中的登录凭据。

        :param account_id: 已验证身份的 cc2api 账号 ID
        :param payload: 官方 profile 中实际存在的套餐元数据
        :return: 更新后的账号
        """
        return self._request("PUT", f"/admin/accounts/{account_id}", payload)

    def resolve_credentials(
        self,
        account_id: int,
        min_validity_seconds: int,
        force_refresh: bool = False,
    ) -> dict:
        """
        在 cc2api 账号锁内解析 OAuth 凭据。

        :param account_id: cc2api 账号 ID
        :param min_validity_seconds: AT 最小剩余有效期
        :param force_refresh: 是否强制刷新一次
        :return: AT、RT 和 expires_at 快照
        """
        data = self._request(
            "POST",
            f"/admin/accounts/{account_id}/oauth-credentials/resolve",
            {
                "min_validity_seconds": int(min_validity_seconds),
                "force_refresh": bool(force_refresh),
            },
        )
        if int(data.get("account_id") or 0) != int(account_id):
            raise ValueError("cc2api 凭据账号 ID 不匹配")
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        expires_at = data.get("expires_at")
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("cc2api 凭据缺少 access_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ValueError("cc2api 凭据缺少 refresh_token")
        if not isinstance(expires_at, (int, float)):
            raise ValueError("cc2api 凭据缺少 expires_at")
        return {
            "account_id": int(account_id),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": int(expires_at),
        }

    def refresh_usage(self, account_id: int) -> dict:
        """
        通过 cc2api 账号服务刷新 OAuth usage。

        :param account_id: cc2api 账号 ID
        :return: cc2api usage handler 响应
        """
        return self._request("POST", f"/admin/accounts/{account_id}/usage")

    def import_credentials(self, account_id: int, payload: dict) -> dict:
        """向原绑定账号导入真实 CLI 新凭据。

        :param account_id: 原关联 ID
        :param payload: 凭据、身份、操作 ID 与租约证明
        :return: 同一操作的最终权威快照
        """
        data = self._request("POST", f"/admin/accounts/{account_id}/oauth-credentials/import", payload)
        return self._import_snapshot(account_id, payload["operation_id"], data)

    def import_status(self, account_id: int, operation_id: str) -> Optional[dict]:
        """查询回执；网络错误不能被当成未提交。

        :param account_id: 原关联 ID
        :param operation_id: 唯一提交 ID
        :return: 已提交的当前快照，明确未提交时为 None
        """
        if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
            raise ValueError("凭据提交操作 ID 不合法")
        data = self._request("GET", f"/admin/accounts/{account_id}/oauth-credentials/import/{operation_id}")
        if data.get("imported") is False and data.get("account_id") == account_id and data.get("operation_id") == operation_id:
            return None
        return self._import_snapshot(account_id, operation_id, data)

    @staticmethod
    def _import_snapshot(account_id: int, operation_id: str, data: dict) -> dict:
        """严格核对导入回执，拒绝错误账号和不完整凭据。

        :param account_id: 期望账号
        :param operation_id: 期望操作
        :param data: 受信任服务返回值
        :return: 最小凭据快照
        """
        if data.get("imported") is not True or data.get("account_id") != account_id or data.get("operation_id") != operation_id:
            raise ValueError("凭据导入回执不匹配")
        if any(not isinstance(data.get(key), str) or not data[key] for key in ("access_token", "refresh_token")) or type(data.get("expires_at")) is not int:
            raise ValueError("凭据导入回执不完整")
        return {key: data[key] for key in ("account_id", "access_token", "refresh_token", "expires_at")}


cc2api_client = Cc2ApiClient(
    _m().CC2API_BASE_URL,
    _m().CC2API_ADMIN_PASSWORD,
    _m().CC2API_REQUEST_TIMEOUT_SEC,
)


def _read_bench_profile_identity(account_name: str, profile_dir: Optional[Path] = None,
    top_config_path: Optional[Path] = None) -> dict:
    """
    读取同步 cc2api 所需的 bench OAuth profile 字段。

    :param account_name: bench accounts.name
    :param profile_dir: 可选暂存凭据目录
    :param top_config_path: 可选暂存顶层配置
    :return: 经过结构校验的身份与凭据字段
    """
    profile_dir = profile_dir or _m().PROFILES_DIR / account_name
    credentials_path = profile_dir / ".credentials.json"
    top_config_path = top_config_path or profile_dir / ".claude.json"
    try:
        credentials = json.loads(credentials_path.read_text(encoding="utf-8"))
        top_config = json.loads(top_config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("bench profile 文件不完整") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("bench profile JSON 无效") from exc
    oauth = credentials.get("claudeAiOauth") if isinstance(credentials, dict) else None
    oauth_account = top_config.get("oauthAccount") if isinstance(top_config, dict) else None
    if not isinstance(oauth, dict) or not isinstance(oauth_account, dict):
        raise ValueError("bench profile OAuth 身份信息不完整")
    access_token = oauth.get("accessToken")
    refresh_token = oauth.get("refreshToken")
    expires_at = oauth.get("expiresAt")
    email = oauth_account.get("emailAddress")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("bench profile 缺少 access token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ValueError("bench profile 缺少 refresh token")
    if not isinstance(expires_at, (int, float)):
        raise ValueError("bench profile 缺少 expiresAt")
    if not isinstance(email, str) or not email.strip():
        raise ValueError("bench profile 缺少 emailAddress")
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(expires_at),
        "subscription_type": oauth["subscriptionType"].strip() or None if isinstance(oauth.get("subscriptionType"), str) else None,
        "rate_limit_tier": oauth["rateLimitTier"].strip() or None if isinstance(oauth.get("rateLimitTier"), str) else None,
        "email": email.strip(),
        "account_uuid": str(oauth_account.get("accountUuid") or "").strip() or None,
        "organization_uuid": str(oauth_account.get("organizationUuid") or "").strip() or None,
    }


def _account_proxy_url(account: dict) -> str:
    """
    把 bench 分列代理配置转换为 cc2api proxy_url。

    :param account: bench accounts 行
    :return: 完整代理 URL；未配置代理时返回空字符串
    """
    host = str(account.get("upstream_socks5_host") or "").strip()
    if not host:
        return ""
    scheme = _m()._normalize_upstream_proxy_scheme(account.get("upstream_proxy_scheme"))
    port = int(account.get("upstream_socks5_port") or 1080)
    user = _m().urllib.parse.quote(str(account.get("upstream_socks5_user") or ""), safe="")
    password = _m().urllib.parse.quote(str(account.get("upstream_socks5_pass") or ""), safe="")
    auth = ""
    if user:
        auth = user
        if password:
            auth += f":{password}"
        auth += "@"
    return f"{scheme}://{auth}{host}:{port}"


def _sync_cc2api_credentials_to_profile(account_name: str, snapshot: dict) -> None:
    """
    用 cc2api 最终凭据原子更新 bench profile。

    :param account_name: bench 账号名
    :param snapshot: `Cc2ApiClient.resolve_credentials` 返回值
    :return: None
    """
    with _m()._profile_lock(account_name):
        _m()._sync_cc2api_credentials_to_profile_locked(account_name, snapshot)


def _sync_cc2api_credentials_to_profile_locked(
    account_name: str,
    snapshot: dict,
) -> None:
    """
    在已持有 profile 锁时写入 cc2api 凭据。

    :param account_name: bench 账号名
    :param snapshot: `Cc2ApiClient.resolve_credentials` 返回值
    :return: None
    """
    access_token = snapshot.get("access_token")
    refresh_token = snapshot.get("refresh_token")
    expires_at = snapshot.get("expires_at")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("cc2api 凭据缺少 access_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ValueError("cc2api 凭据缺少 refresh_token")
    if not isinstance(expires_at, (int, float)):
        raise ValueError("cc2api 凭据缺少 expires_at")
    credentials_path = _m().PROFILES_DIR / account_name / ".credentials.json"
    try:
        data = json.loads(credentials_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("bench profile 缺少凭据文件") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("bench profile 凭据 JSON 无效") from exc
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict):
        raise ValueError("bench profile 缺少 claudeAiOauth")
    oauth["accessToken"] = access_token
    oauth["refreshToken"] = refresh_token
    oauth["expiresAt"] = int(expires_at)
    tmp_path = credentials_path.with_name(
        f"{credentials_path.name}.tmp.{uuid.uuid4().hex}"
    )
    fd: Optional[int] = None
    try:
        # 凭据临时文件从创建时就必须是 0600，避免原子替换前出现短暂明文暴露窗口。
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = None
            stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        tmp_path.replace(credentials_path)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
    _m()._make_worker_owned(credentials_path)
    os.chmod(credentials_path, 0o600)


def _resolve_and_sync_cc2api_credentials(
    account_name: str,
    cc2api_account_id: int,
    min_validity_seconds: int,
    force_refresh: bool = False,
) -> dict:
    """
    串行完成 cc2api 凭据解析与 profile 落盘。

    :param account_name: bench 账号名
    :param cc2api_account_id: cc2api 账号 ID
    :param min_validity_seconds: access token 最小剩余有效期
    :param force_refresh: 是否强制刷新一次
    :return: cc2api 最终凭据快照
    """
    validity = max(60, min(7200, int(min_validity_seconds)))
    with _m()._profile_lock(account_name):
        snapshot = _m().cc2api_client.resolve_credentials(
            int(cc2api_account_id),
            validity,
            force_refresh,
        )
        _m()._sync_cc2api_credentials_to_profile_locked(account_name, snapshot)
        return snapshot


def _write_json_atomically(path: Path, payload: dict) -> None:
    """
    原子写入内部状态 JSON，避免 worker 读取半截标记文件。

    :param path: 目标 JSON 路径
    :param payload: 可 JSON 序列化的状态对象
    :return: None
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex}")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)
    _m()._make_worker_owned(path)


def _cc2api_account_is_active_oauth(account: dict) -> bool:
    """
    判断 cc2api 账号是否可作为 bench 的 OAuth 凭据来源。

    :param account: cc2api Account object
    :return: active OAuth 账号返回 True
    """
    return (
        str(account.get("status") or "").lower() == "active"
        and str(account.get("auth_type") or "").lower() == "oauth"
    )


def _cc2api_account_summary(account: dict) -> dict:
    """
    生成允许返回 WebUI 的 cc2api 账号摘要。

    :param account: cc2api Account object
    :return: 不含 token、代理和设备画像的脱敏摘要
    """
    return {
        "id": int(account.get("id") or 0),
        "name": str(account.get("name") or ""),
        "email_masked": _m()._mask_email(account.get("email")),
        "status": str(account.get("status") or ""),
        "auth_type": str(account.get("auth_type") or ""),
        "account_uuid_present": bool(_m()._normalize_identity_value(account.get("account_uuid"))),
    }


def _validate_cc2api_identity(profile: dict, cc2api_account: dict) -> None:
    """
    校验显式选择的 cc2api 账号与 bench profile 属于同一身份。

    :param profile: `_read_bench_profile_identity` 返回值
    :param cc2api_account: cc2api Account object
    :return: None
    """
    bench_uuid = _m()._normalize_identity_value(profile.get("account_uuid"))
    cc_uuid = _m()._normalize_identity_value(cc2api_account.get("account_uuid"))
    bench_email = _m()._normalize_identity_value(profile.get("email"))
    cc_email = _m()._normalize_identity_value(cc2api_account.get("email"))
    if bench_uuid:
        if not cc_uuid or cc_uuid != bench_uuid:
            raise ValueError("cc2api 账号 UUID 与 bench profile 不匹配")
        return
    if not bench_email or cc_email != bench_email:
        raise ValueError("cc2api 账号邮箱与 bench profile 不匹配")


def _find_cc2api_account_for_profile(profile: dict, accounts: list[dict]) -> Optional[dict]:
    """
    按 UUID 优先、邮箱兜底规则查找现有 cc2api 账号。

    :param profile: `_read_bench_profile_identity` 返回值
    :param accounts: cc2api 账号列表
    :return: 唯一匹配账号；没有匹配时返回 None
    """
    bench_uuid = _m()._normalize_identity_value(profile.get("account_uuid"))
    bench_email = _m()._normalize_identity_value(profile.get("email"))
    if bench_uuid:
        uuid_matches = [
            account
            for account in accounts
            if _m()._normalize_identity_value(account.get("account_uuid")) == bench_uuid
        ]
        if len(uuid_matches) > 1:
            raise ValueError("多个 cc2api 账号使用了同一个 account UUID")
        email_conflicts = [
            account
            for account in accounts
            if _m()._normalize_identity_value(account.get("email")) == bench_email
            and _m()._normalize_identity_value(account.get("account_uuid"))
            and _m()._normalize_identity_value(account.get("account_uuid")) != bench_uuid
        ]
        if email_conflicts:
            raise ValueError("cc2api 中存在相同邮箱但 account UUID 不同的账号")
        return uuid_matches[0] if uuid_matches else None

    email_matches = [
        account
        for account in accounts
        if _m()._normalize_identity_value(account.get("email")) == bench_email
    ]
    if len(email_matches) > 1:
        raise ValueError("多个 cc2api 账号使用了同一个邮箱")
    return email_matches[0] if email_matches else None


def _sync_bound_account_credentials_locked(
    account: dict,
    min_validity_seconds: int,
    force_refresh: bool = False,
) -> dict:
    """
    在已持有 OAuth owner lock 时解析并镜像绑定账号凭据。

    :param account: bench accounts 行
    :param min_validity_seconds: 本次运行要求的最小 AT 有效期
    :param force_refresh: 是否要求 cc2api 强制刷新一次
    :return: cc2api 最终凭据快照
    """
    if _m().credential_ownership:
        _m().credential_ownership.guard(account)
    cc2api_account_id = account.get("cc2api_account_id")
    if cc2api_account_id is None:
        raise ValueError("bench 账号尚未绑定 cc2api")
    try:
        snapshot = _m()._resolve_and_sync_cc2api_credentials(
            str(account["name"]),
            int(cc2api_account_id),
            min_validity_seconds,
            force_refresh,
        )
    except (ValueError, ConnectionError):
        if _m().credential_ownership:
            _m().credential_ownership.observe_gateway_failure(account)
        raise
    if _m().account_runtime and (not _m().cluster_service or _m().cluster_service.store.assignment(account['id'])['kind'] == 'local'):
        row = _m().account_runtime._row(account["name"], account["id"])
        _m().account_runtime.sync_credentials(row, account)
    return snapshot


def _sync_bound_account_credentials(
    account: dict,
    min_validity_seconds: int,
    force_refresh: bool = False,
) -> dict:
    """
    在账号所有权锁内重读绑定并镜像 cc2api 最终凭据。

    :param account: 调用方读取的 bench accounts 行
    :param min_validity_seconds: 本次运行要求的最小 AT 有效期
    :param force_refresh: 是否要求 cc2api 强制刷新一次
    :return: cc2api 最终凭据快照
    """
    account_id = account.get("id")
    account_name = str(account.get("name") or "")
    expected_binding = account.get("cc2api_account_id")
    if account_id is None or not account_name:
        raise ValueError("bench 账号信息不完整")
    if expected_binding is None:
        raise ValueError("bench 账号尚未绑定 cc2api")

    with _m()._oauth_owner_lock(account_name):
        conn = _m().get_db()
        try:
            current_row = _m()._get_available_account(conn, int(account_id))
            if not current_row:
                raise ValueError("bench 账号不存在或已停用")
            current = dict(current_row)
        finally:
            conn.close()
        current_binding = current.get("cc2api_account_id")
        if current_binding is None or int(current_binding) != int(expected_binding):
            raise ValueError("bench 账号的 cc2api 绑定已变化，请重试")
        return _m()._sync_bound_account_credentials_locked(
            current,
            min_validity_seconds,
            force_refresh,
        )


def _cc2api_error_is_permanent(exc: Exception) -> bool:
    """
    区分需要暂停养号的永久错误与可重试网络错误。

    :param exc: cc2api 调用异常
    :return: 非网络类 ValueError 返回 True
    """
    return isinstance(exc, ValueError) and not isinstance(exc, ConnectionError)


def _claude_exec_env(use_sidecar: bool, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """
    生成 docker exec 启动 Claude 子命令时必须显式传入的环境变量。

    entrypoint 里 export 的变量不会自动进入 docker exec 创建的新进程；走
    sidecar MITM 时必须重复传 CA 路径，否则登录 TUI 可能不信 MITM 证书。

    :param use_sidecar: 本次子命令是否需要显式信任抓包 CA。
    :param extra: 本次已冻结的版本及其他执行环境。
    :return: 子命令应使用的完整附加环境。
    """
    # 已冻结的版本优先，不能在 exec 阶段因可变全局设置改用另一个版本。
    claude_code_version = _m()._resolve_run_claude_code_version((extra or {}).get("CLAUDE_CODE_VERSION"))
    env = {
        "HOME": _m().WORKER_HOME,
        "CLAUDE_CODE_VERSION": claude_code_version,
    }
    if use_sidecar:
        ca = "/etc/mitm/mitmproxy-ca-cert.pem"
        env.update({
            "NODE_EXTRA_CA_CERTS": ca,
            "SSL_CERT_FILE": ca,
            "REQUESTS_CA_BUNDLE": ca,
            "CURL_CA_BUNDLE": ca,
            "GIT_SSL_CAINFO": ca,
        })
    if extra:
        env.update(extra)
    return cli_telemetry_environment(env)


def _host_bench_data_path(container_path: Path) -> Path:
    """
    将 orchestrator 容器内 BENCH_DATA 路径转换成宿主机挂载路径。

    :param container_path: orchestrator 视角下的文件路径
    :return: docker daemon 可识别的宿主机路径
    """
    try:
        relative_path = container_path.relative_to(_m().BENCH_DATA)
    except ValueError:
        return container_path
    return _m().HOST_BENCH_DATA / relative_path


def _resolve_capture_flows_dirs(
    run: dict,
    *,
    ensure_exists: bool = False,
) -> Optional[tuple[Path, Path]]:
    """
    解析 run 是否需要完整抓包，以及对应的容器内/宿主机 flows 目录。

    :param run: runs 表行
    :param ensure_exists: 是否创建本地 flows 目录
    :return: (orchestrator 容器内 flows 目录, 宿主机 flows 目录)；非 capture run 返回 None
    """
    capture_summary_path = run.get("capture_summary_path")
    is_capture_run = isinstance(capture_summary_path, str) and bool(capture_summary_path)
    is_capture_run = is_capture_run or (run.get("run_kind") or "normal") == "capture"
    if not is_capture_run:
        return None

    flows_dir_value = run.get("flows_dir")
    if isinstance(flows_dir_value, str) and flows_dir_value:
        flows_dir = Path(flows_dir_value)
    else:
        run_id = str(run.get("id") or "")
        matches = [p.parent for p in _m().FLOWS_DIR.rglob(f"{run_id}/stats.jsonl")] if run_id else []
        if not matches:
            raise ValueError(f"capture run {run_id or '(unknown)'} has no flows_dir")
        flows_dir = matches[0]

    # sibling sidecar 挂卷必须用宿主机路径；DB 里保存的是 orchestrator 容器内路径。
    if ensure_exists:
        flows_dir.mkdir(parents=True, exist_ok=True)
    return flows_dir, _m()._host_bench_data_path(flows_dir)


# ============== DB ==============

_db_lock = threading.Lock()


def get_db() -> sqlite3.Connection:
    """打开编排 SQLite 连接并配置 15 秒忙等待，兼容蓝绿双槽短并发读取。

    :return: 带 Row 工厂与 `busy_timeout=15000` 的 SQLite 连接（`ClusterStore.get(wait_for_writer=False)` 可显式覆写 0ms）。
    """
    conn = sqlite3.connect(_m().DB_PATH, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def verify_db_readonly() -> None:
    """待机槽零写入校验：若数据库已存在则仅以只读 URI 验证可读性，严禁写盘。

    :return: None。
    """
    db_path = Path(_m().DB_PATH)
    if not db_path.is_file():
        return
    conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    finally:
        conn.close()


def init_db() -> None:
    """初始化版本化数据库、启用 WAL 模式并沿原规则填充空题库。@return None。"""
    _m().DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    verified = startup_database_verified(_m().DB_PATH, 'bench')
    conn = _m().get_db()
    try:
        apply_migrations(conn, verified_database=verified)
        # 切换为 WAL 模式以支持蓝绿并发读写及无停服在线热备，不改变 sqlite_master 摘要。
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        with conn:
            _m()._seed_topics_if_empty(conn)
    finally:
        conn.close()




# ============== Topics（SQLite 为主，topics.md 首次 seed）==============
def load_seed_topics() -> list[dict]:
    """通过共享解析器读取初始题面及独立补充，兼容无子行的历史材料。

    :return: 可直接用于首次 seed 的题目字段。
    """
    if not _m().TOPICS_FILE.exists():
        return []
    result = []
    for topic in parse_topics(_m().TOPICS_FILE):
        item = {"no": topic.no, "category": topic.category, "title": topic.title,
            "description": topic.description}
        if topic.followups:
            item["followups_json"] = encode_followups(topic.followups)
        result.append(item)
    return result


def _seed_topics_if_empty(conn: sqlite3.Connection) -> None:
    """
    首次启动时把 `topics.md` 导入 SQLite。

    :param conn: 当前数据库连接
    :return: None
    """
    row = conn.execute("SELECT COUNT(*) AS n FROM topics").fetchone()
    if row and row["n"] > 0:
        return
    for topic in _m().load_seed_topics():
        conn.execute(
            "INSERT OR IGNORE INTO topics(no, title, description, category, followups_json) "
            "VALUES(?,?,?,?,?)",
            (
                topic["no"],
                topic["title"],
                topic.get("description") or "",
                topic.get("category") or "",
                topic.get("followups_json", "[]"),
            ),
        )


def list_topic_rows(include_deleted: bool = False) -> list[dict]:
    """
    从 SQLite 读取 topic 列表。

    :param include_deleted: 是否包含软删 topic
    :return: topic dict 列表
    """
    conn = _m().get_db()
    try:
        where = "" if include_deleted else "WHERE deleted_at IS NULL AND enabled=1"
        rows = conn.execute(
            f"SELECT * FROM topics {where} ORDER BY no"
        ).fetchall()
        items = [dict(r) for r in rows]
        for item in items:
            item["followups"] = decode_followups(item.pop("followups_json", None))
        return items
    finally:
        conn.close()


def _account_reference_counts(conn: sqlite3.Connection, account_id: int) -> dict[str, int]:
    """
    统计账号是否仍被任务、运行或批次引用。

    :param conn: 当前数据库连接
    :param account_id: accounts.id
    :return: 各引用表的数量
    """
    counts: dict[str, int] = {}
    for table in ("tasks", "runs", "task_batches"):
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE account_id=?",
            (account_id,),
        ).fetchone()
        counts[table] = int(row["n"] if row else 0)
    projects = conn.execute("SELECT COUNT(*) AS n FROM project_iteration_batches WHERE account_id=?", (account_id,)).fetchone()["n"]
    if projects:
        counts["project_iteration_batches"] = projects
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_credential_ownerships'").fetchone():
        if conn.execute('SELECT 1 FROM account_credential_ownerships WHERE account_id=?', (account_id,)).fetchone():
            counts['account_credential_ownerships'] = 1
    agents = conn.execute('SELECT COUNT(*) AS n FROM projects_agents WHERE account_id=?', (account_id,)).fetchone()['n']
    if agents:
        counts['projects_agents'] = agents
    # 配置和轮次带有账号外键；仅保存 Pi 指南也需要保留账号引用。
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='warmup_pi_agents'").fetchone():
        warmup = conn.execute('SELECT COUNT(*) AS n FROM warmup_pi_agents WHERE account_id=?', (account_id,)).fetchone()['n']
        if warmup:
            counts['warmup_pi_agents'] = warmup
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_migrations'").fetchone():
        migrations = conn.execute('SELECT COUNT(*) FROM node_migrations WHERE account_id=?', (account_id,)).fetchone()[0]
        if migrations:
            counts['node_migrations'] = migrations
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_executions'").fetchone():
        executions = conn.execute('SELECT COUNT(*) FROM node_executions WHERE account_id=?', (account_id,)).fetchone()[0]
        if executions:
            counts['node_executions'] = executions
    return counts


def _account_is_available(account: dict) -> bool:
    """
    判断账号是否仍允许参与新运行或凭据刷新。

    :param account: accounts 表行
    :return: 启用且未软删除时返回 True
    """
    return int(account.get("enabled") or 0) == 1 and account.get("deleted_at") is None


def _get_available_account(conn: sqlite3.Connection, account_id: int, *, include_disabled: bool = False) -> Optional[sqlite3.Row]:
    """
    读取允许参与新运行和凭据刷新的账号。

    :param conn: 当前数据库连接
    :param account_id: accounts.id
    :param include_disabled: 管理迁移可读取停用账号，保持原启用值。
    :return: 已确认账号行；普通读取继续排除停用账号。
    """
    row = conn.execute(
        "SELECT * FROM accounts WHERE id=? AND (enabled=1 OR ?=1) AND deleted_at IS NULL",
        (account_id, int(include_disabled)),
    ).fetchone()
    return row if row and not _m()._login_save_pending(conn, row["name"]) else None


def _login_save_pending(conn: sqlite3.Connection, name: str) -> bool:
    if not _m().account_runtime:
        return False
    environment = conn.execute("SELECT * FROM account_environments WHERE name=?", (name,)).fetchone()
    if not environment:
        return False
    try:
        return LoginDraftStore(_m().account_runtime, _m().get_db, _m()._db_lock).record(dict(environment))["phase"] == "submitting"
    except FileNotFoundError:
        # 提交尾部已删除标记，账号的 HOME 与数据库已完整保存。
        return False
    except (ValueError, KeyError):
        return True


def _restore_deleted_account(
    conn: sqlite3.Connection,
    account_id: int,
    name: str,
    proxy_scheme: str,
    upstream_socks5_host: Optional[str],
    upstream_socks5_port: Optional[int],
    upstream_socks5_user: Optional[str],
    upstream_socks5_pass: Optional[str],
    timezone: Optional[str],
    enabled: int,
) -> int:
    """
    恢复同名软删除账号，保留历史 account_id 引用。

    :param conn: 当前数据库连接
    :param account_id: 要恢复的 accounts.id
    :param name: 账号 profile 名
    :param proxy_scheme: 上游代理协议
    :param upstream_socks5_host: 上游代理 host
    :param upstream_socks5_port: 上游代理端口
    :param upstream_socks5_user: 上游代理用户名
    :param upstream_socks5_pass: 上游代理密码
    :param timezone: 账号显式时区；None 表示自动派生
    :param enabled: 恢复后的启用状态
    :return: 恢复后的账号 ID
    """
    if _m().cluster_service:
        try:
            ClusterStore.require_account_restore(conn, name)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
    conn.execute(
        "UPDATE accounts SET profile_path=?, upstream_proxy_scheme=?, "
        "upstream_socks5_host=?, upstream_socks5_port=?, upstream_socks5_user=?, "
        "upstream_socks5_pass=?, timezone=?, enabled=?, deleted_at=NULL WHERE id=?",
        (
            f"profiles/{name}",
            proxy_scheme,
            upstream_socks5_host,
            upstream_socks5_port,
            upstream_socks5_user,
            upstream_socks5_pass,
            timezone,
            enabled,
            account_id,
        ),
    )
    return account_id


def _infer_deleted_account_id(conn: sqlite3.Connection, account_name: str) -> Optional[int]:
    """
    从历史 run 的 flows_dir 反推被误删账号的原始 ID。

    :param conn: 当前数据库连接
    :param account_name: 账号 profile 名
    :return: 能唯一推断时返回原 account_id，否则返回 None
    """
    existing = conn.execute(
        "SELECT id FROM accounts WHERE name=?",
        (account_name,),
    ).fetchone()
    if existing:
        return None
    flows_prefix = str(_m().FLOWS_DIR / account_name) + "/%"
    rows = conn.execute(
        "SELECT r.account_id, COUNT(*) AS n "
        "FROM runs r LEFT JOIN accounts a ON a.id=r.account_id "
        "WHERE a.id IS NULL AND r.flows_dir LIKE ? "
        "GROUP BY r.account_id ORDER BY n DESC",
        (flows_prefix,),
    ).fetchall()
    if len(rows) != 1:
        return None
    return int(rows[0]["account_id"])


def get_runtime_model_setting() -> Optional[str]:
    """
    读取 WebUI 保存的普通 / 批量 run 默认模型覆盖值。

    :return: 模型覆盖值；未配置时返回 None
    """
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (_m()._RUNTIME_MODEL_SETTING_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _m()._normalize_claude_model_name(row["value"], "runtime_model")
    except ValueError:
        # SQLite 是运行态存储，遇到旧版本遗留坏值时不能静默传给 worker。
        raise ValueError("已保存的默认模型配置无效，请在 WebUI 运行页重置")


def effective_runtime_model() -> str:
    """
    返回普通 / 批量 run 当前生效的默认模型。

    :return: WebUI 覆盖值优先，否则返回 `.env` 的 CLAUDE_DEFAULT_MODEL
    """
    return _m().get_runtime_model_setting() or _m().CLAUDE_DEFAULT_MODEL


def save_runtime_model_setting(value: Optional[str]) -> Optional[str]:
    """
    保存或清除 WebUI 默认模型覆盖值。

    :param value: 用户提交的模型名；空值表示清除覆盖并回退到 `.env`
    :return: 保存后的模型名；清除覆盖时返回 None
    """
    try:
        model = _m()._normalize_claude_model_name(value, "default_model")
    except ValueError as e:
        raise HTTPException(400, str(e))

    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                if model is None:
                    conn.execute(
                        "DELETE FROM app_settings WHERE key=?",
                        (_m()._RUNTIME_MODEL_SETTING_KEY,),
                    )
                    return None
                conn.execute(
                    "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,julianday('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=julianday('now')",
                    (_m()._RUNTIME_MODEL_SETTING_KEY, model),
                )
                return model
        finally:
            conn.close()


def get_runtime_effort_setting() -> Optional[str]:
    """
    读取 WebUI 保存的普通 / 批量 run 思考预算覆盖值。

    :return: 思考预算覆盖值；未配置时返回 None
    """
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (_m()._RUNTIME_EFFORT_SETTING_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _m()._normalize_claude_effort_level(row["value"], "runtime_effort")
    except ValueError:
        # SQLite 是运行态存储，遇到旧版本遗留坏值时不能静默传给 worker。
        raise ValueError("已保存的思考预算配置无效，请在 WebUI 运行页重置")


def effective_runtime_effort() -> str:
    """
    返回普通 / 批量 run 当前生效的思考预算。

    :return: WebUI 覆盖值优先，否则返回 `.env` 的 CLAUDE_CODE_EFFORT_LEVEL
    """
    return _m().get_runtime_effort_setting() or _m().CLAUDE_CODE_EFFORT_LEVEL


def save_runtime_effort_setting(value: Optional[str]) -> Optional[str]:
    """
    保存或清除 WebUI 思考预算覆盖值。

    :param value: 用户提交的思考预算；空值表示清除覆盖并回退到 `.env`
    :return: 保存后的思考预算；清除覆盖时返回 None
    """
    try:
        effort = _m()._normalize_claude_effort_level(value, "effort_level")
    except ValueError as e:
        raise HTTPException(400, str(e))

    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                if effort is None:
                    conn.execute(
                        "DELETE FROM app_settings WHERE key=?",
                        (_m()._RUNTIME_EFFORT_SETTING_KEY,),
                    )
                    return None
                conn.execute(
                    "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,julianday('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=julianday('now')",
                    (_m()._RUNTIME_EFFORT_SETTING_KEY, effort),
                )
                return effort
        finally:
            conn.close()


def get_runtime_claude_code_version_setting() -> Optional[str]:
    """
    读取 WebUI 保存的 Claude Code 版本覆盖值。

    :return: Claude Code 版本覆盖值；未配置时返回 None
    """
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (_m()._RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return _m()._normalize_claude_code_version(row["value"], "runtime_claude_code_version")
    except ValueError:
        # SQLite 是运行态存储，遇到旧版本遗留坏值时不能静默传给 worker。
        raise ValueError("已保存的 Claude Code 版本配置无效，请在 WebUI 运行页重置")


def effective_claude_code_version() -> str:
    """
    返回当前新 worker 应使用的 Claude Code CLI 版本。

    :return: WebUI 覆盖值优先，否则返回 `.env` 的 CLAUDE_CODE_VERSION
    """
    return _m().get_runtime_claude_code_version_setting() or _m().CLAUDE_CODE_VERSION


def _resolve_account_cli_version(account: dict, value: Optional[str] = None) -> tuple[str, str]:
    """解析一次执行的精确版本及来源，不修改账号或全局设置。

    :param account: 已核对归属的账号；新账号草稿允许仅包含名称。
    :param value: 本次显式版本，空值表示继承账号配置。
    :return: 精确版本与 explicit/account/global 来源。
    """
    explicit = _m()._normalize_claude_code_version(value, "claude_code_version")
    if explicit:
        return explicit, "explicit"
    configured = _m()._normalize_claude_code_version(account.get("claude_code_version"), "account.claude_code_version")
    if configured:
        return configured, "account"
    return _m().effective_claude_code_version(), "global"


def _account_cli_settings(account: dict) -> dict:
    """生成账号 CLI 配置的公开快照，不准备环境或启动执行。

    :param account: 当前账号行。
    :return: 权威配置、有效版本、来源及两个空间独立的抓包开关。
    """
    version, source = _m()._resolve_account_cli_version(account)
    return {"account_id": account["id"], "display_name": account.get("display_name") or account["name"],
        "claude_code_version": account.get("claude_code_version"),
        "effective_claude_code_version": version, "claude_code_version_source": source,
        "projects_capture_enabled": bool(account.get("projects_capture_enabled", 0)),
        "warmup_capture_enabled": bool(account.get("warmup_capture_enabled", 0))}


def _resolve_run_claude_code_version(value: Optional[str]) -> str:
    """
    解析 run 已保存的 Claude Code 版本，兼容缺少快照的旧内部调用。

    :param value: run 或调度 payload 中的版本快照
    :return: 规范化后的快照；空值时返回当前有效版本
    """
    return (
        _m()._normalize_claude_code_version(value, "run.claude_code_version")
        or _m().effective_claude_code_version()
    )
