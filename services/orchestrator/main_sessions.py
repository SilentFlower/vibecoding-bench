"""登录会话（LoginManager）与续跑会话（ContinueManager）管理模块。"""
from __future__ import annotations

from account_runtime import atomic_json
from cluster_draft_login_contract import DraftLoginPreparation
from cluster_draft_login_contract import DraftLoginSettings
from cluster_draft_login_contract import DraftLoginWork
from cluster_draft_login_contract import draft_preparation_sha256
from cluster_execution_grants import ExecutionScope
from docker.errors import NotFound
from pathlib import Path
from typing import Optional
import json
import os
import re
import shutil
import threading
import uuid
from main_runner import Runner
from main_runtime_bridge import main_module as _m


class LoginSession:
    """单个 OAuth 引导会话：一对 sidecar+worker + 元数据"""

    __slots__ = ("sid", "name", "sidecar_id", "worker_id", "created_at",
                 "proxy", "profile_dir", "force_reauth", "committed", "home", "version",
                 "account_id", "binding_id", "identity", "commit_context", "phase", "import_payload", "authorization_url", "auth_method", "environment_id", "draft_generation", "code_receipts", "remote_operation", "remote_expires_at")

    def __init__(self, sid: str, name: str, sidecar_id: Optional[str],
                 worker_id: str, proxy: dict, profile_dir: Path,
                 force_reauth: bool, version: Optional[str] = None) -> None:
        """保存本次登录的归属及冻结版本，恢复时不重新读取账号默认。

        :param sid: 登录会话标识。
        :param name: 账号名称。
        :param sidecar_id: 网络容器标识。
        :param worker_id: CLI 容器标识。
        :param proxy: 本次代理配置。
        :param profile_dir: 本次受控配置目录。
        :param force_reauth: 是否强制重新授权。
        :param version: 创建或恢复时已选择的版本。
        :return: None。
        """
        self.sid = sid
        self.name = name
        self.sidecar_id = sidecar_id
        self.worker_id = worker_id
        self.created_at = _m().time.time()
        self.proxy = proxy
        self.profile_dir = profile_dir
        self.force_reauth = force_reauth
        self.committed = False
        self.home = _m().WORKER_HOME
        self.version = _m()._resolve_run_claude_code_version(version)
        self.account_id = None
        self.binding_id = None
        self.identity = {}
        self.commit_context = {}
        self.phase = "authorizing"
        self.import_payload = None
        self.authorization_url = None
        self.auth_method = None
        self.environment_id = None
        self.draft_generation = None
        self.code_receipts: dict[str, dict] = {}
        self.remote_operation = None
        self.remote_expires_at = None


class ContinueSession:
    """
    单个 run 的继续对话会话，保存容器、Claude session 和权限模式快照。

    :param sid: continue 会话 ID
    :param run_id: 原 runs.id
    :param account_id: 原 run 使用的账号 ID
    :param sidecar_id: continue sidecar 容器 ID
    :param worker_id: continue worker 容器 ID
    :param session_id: Claude session ID
    :param permission_mode: 原 run 的 Claude Code 权限模式
    """

    __slots__ = ("sid", "run_id", "account_id", "sidecar_id", "worker_id",
                 "session_id", "permission_mode", "created_at", "status", "generation",
                 "connected", "run", "identity", "guard_lock", "quota", "resume_not_before", "run_window")

    def __init__(
        self,
        sid: str,
        run_id: str,
        account_id: int,
        sidecar_id: Optional[str],
        worker_id: Optional[str],
        session_id: str,
        permission_mode: str,
    ) -> None:
        self.sid = sid
        self.run_id = run_id
        self.account_id = account_id
        self.sidecar_id = sidecar_id
        self.worker_id = worker_id
        self.session_id = session_id
        self.permission_mode = permission_mode
        self.created_at = _m().time.time()
        self.status = "running" if worker_id else "quota_wait"
        self.generation = 0
        self.connected = False
        self.run: dict = {}
        self.identity = ""
        self.guard_lock = threading.RLock()
        self.quota: dict = {}
        self.resume_not_before = 0.0
        self.run_window: dict = {}


class LoginManager:
    def __init__(self, client: "docker.DockerClient") -> None:
        self.client = client
        self.sessions: dict[str, LoginSession] = {}
        # 同一个账号名同时只允许一个 login session（防并发覆盖 profile）
        self._name_locks: dict[str, str] = {}
        self._lock = threading.Lock()
        self.completed: dict[str, dict] = {}

    def sweep_expired(self) -> None:
        """收口到期的 v3 tmux 登录，包括没有浏览器连接的会话。

        :return: None
        """
        if not _m().account_runtime:
            return
        with self._lock:
            expired = [sid for sid, session in self.sessions.items()
                if session.phase in ("preparing", "authorizing", "ended", "ready_to_submit")
                and _m().time.time() >= (session.remote_expires_at or session.created_at + int(os.environ.get("V3_LOGIN_TTL_SECONDS", "1800")))]
            self.completed = {sid: value for sid, value in self.completed.items() if value["expires_at"] > _m().time.time()}
        for sid in expired:
            try:
                session = self.get(sid)
                if session:
                    with _m()._oauth_owner_lock(session.name):
                        self.cleanup(sid)
            except Exception:
                # AccountRuntime 已将不能证明收口的环境隔离；继续清理其它会话。
                pass

    def cleanup_stale(self) -> None:
        """启动时调用：清掉上次 orchestrator 进程残留的 bench-login-* 容器"""
        if _m().account_runtime:
            return
        try:
            for c in self.client.containers.list(
                all=True, filters={"name": "bench-login-"}
            ):
                try:
                    c.remove(force=True)
                except Exception:
                    pass
        except Exception:
            pass

    def has_active_name(self, name: str) -> bool:
        """
        判断账号名是否存在尚未收口的登录或重授权会话。

        :param name: bench 账号名
        :return: 存在活跃登录会话时返回 True
        """
        with self._lock:
            sid=self._name_locks.get(name)
            session=self.sessions.get(sid)
        if sid is None:
            return False
        if session is not None and session.remote_operation:
            try:
                row=_m()._remote_session_logins(session).find(sid)
            except Exception:
                return True
            if (row is not None and row['operation_id']==session.remote_operation
                    and row['environment_id']==session.environment_id and row['phase']=='closed'):
                # 后台已完成原停止时，旧浏览器会话缓存不能长期占住名称；仅消费持久关闭事实。
                with self._lock:
                    if self._name_locks.get(name)==sid and self.sessions.get(sid) is session:
                        self._name_locks.pop(name)
                    return name in self._name_locks
        return True

    def start(
        self,
        name: str,
        proxy: dict,
        force_reauth: bool = False,
        timezone: Optional[str] = None,
        version: Optional[str] = None,
        node_id: Optional[int] = None,
    ) -> LoginSession:
        """
        启动账号 OAuth 登录容器。

        :param name: 账号 profile 名
        :param proxy: 上游代理配置
        :param force_reauth: 是否使用一次性 profile 副本强制重授权
        :param timezone: 登录 worker 显式时区；None 表示使用安全回退
        :param version: 恢复草稿时沿用首次选择的 CLI 版本
        :param node_id: 仅首次新建可选节点，省略保持原本机路径。
        :return: 登录会话对象
        """
        if not _m()._ACC_NAME_RE.match(name):
            raise ValueError(
                "invalid account name: must match [a-zA-Z0-9_-]+"
            )
        # v3 时区来自显式账号配置，不能再把账号名 hash 当作设备画像来源。
        tz = _m()._normalize_account_timezone(timezone) if _m().account_runtime else _m()._effective_account_timezone(name, timezone)
        with self._lock:
            if name in self._name_locks:
                raise ValueError(
                    f"login session already in progress for '{name}'; "
                    f"cancel it first"
                )
            sid = uuid.uuid4().hex[:12]
            self._name_locks[name] = sid

        draft_row, draft_registered = None, False
        try:
            if _m().account_runtime:
                connection = _m().get_db()
                try:
                    existing = connection.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()
                    environment = connection.execute("SELECT * FROM account_environments WHERE name=?", (name,)).fetchone()
                finally:
                    connection.close()
                account = dict(existing) if existing else {"name": name}
                _m()._guard_remote_draft_name(name)
                remote_draft=_m()._remote_draft_record(dict(environment)) if environment else None
                if remote_draft is not None and not (existing and remote_draft['phase']=='closed'
                        and remote_draft['saved_account_id']==existing['id']):
                    raise ValueError('该名称已有节点登录草稿，请使用继续登录或重新登录')
                if node_id is not None:
                    if type(node_id) is not int or node_id<=0 or _m().cluster_service is None:
                        raise ValueError('所选登录节点无效或节点服务尚未就绪')
                    selected=_m().cluster_service.store.get(node_id)
                    if existing:
                        raise ValueError('已有账号请使用原节点登录或节点迁移入口')
                    if selected['kind']=='ssh':
                        if environment:
                            raise ValueError('该名称已有本机登录草稿，请先继续或删除原草稿')
                        return self._start_remote_draft(node_id,name,sid,proxy,tz,version)
                remote_logins=_m()._remote_account_logins(account) if existing else None
                if remote_logins is not None:
                    if not force_reauth:
                        raise ValueError('已有节点账号需要使用明确重授权入口')
                    version,_=_m()._resolve_account_cli_version(account,version)
                    row=remote_logins.start(account,sid,version,ttl=int(os.environ.get('V3_LOGIN_TTL_SECONDS','1800')),owner_locked=True)
                    return self._remote_session(row)
                if environment:
                    pending = _m()._login_drafts().record(dict(environment))
                    if pending["phase"] in ("deleting", "submitting"):
                        raise ValueError("原登录仍在清理或保存，请先完成原草稿操作")
                binding_id = account.get("cc2api_account_id")
                configuration = _m().cc2api_client._request("GET", f"/admin/runtime/accounts/{binding_id}/config") if binding_id is not None else None
                account.update(upstream_proxy_scheme=proxy.get("scheme"),
                    upstream_socks5_host=proxy.get("host"), upstream_socks5_port=proxy.get("port"),
                    upstream_socks5_user=proxy.get("user"), upstream_socks5_pass=proxy.get("pass"),
                    timezone=tz if timezone is not None else account.get("timezone"))
                version, _ = _m()._resolve_account_cli_version(account, version)
                if not existing:
                    drafts = _m()._login_drafts()
                    draft_row = _m().account_runtime._row(name, timezone=tz)
                    record = drafts.guard(draft_row)
                    if record["phase"] == "deleting":
                        raise ValueError("草稿正在清理，请先完成删除")
                    drafts.save(draft_row, sid=sid, generation=uuid.uuid4().hex, phase="preparing",
                        version=version, created_at=_m().time.time(), home=f"/home/node/.v3-login/{sid}" if force_reauth else "/home/node")
                    draft_registered = True
                if binding_id is not None and _m().credential_ownership:
                    _m().credential_ownership.begin_reauth(account, sid)
                row, container, profile, home = _m().account_runtime.begin_login(sid, account, version, force_reauth)
                session = _m().LoginSession(sid, name, container.id, container.id, proxy, profile, force_reauth, version)
                session.home, session.version = home, version
                if draft_row:
                    record = drafts.save(row, phase="authorizing")
                    session.environment_id, session.draft_generation = row["environment_id"], record["generation"]
                if binding_id is not None:
                    session.account_id, session.binding_id = int(account["id"]), int(binding_id)
                    session.identity = {key: configuration.get(key) for key in ("email", "account_uuid", "organization_uuid")}
                    session.commit_context = _m().account_runtime.login_commit_context(session)
                with self._lock:
                    self.sessions[sid] = session
                return session
            actual_host_profile = _m().HOST_BENCH_DATA / "profiles" / name
            actual_local_profile = _m().BENCH_DATA / "profiles" / name
            connection = _m().get_db()
            try:
                existing = connection.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()
            finally:
                connection.close()
            claude_code_version, _ = _m()._resolve_account_cli_version(dict(existing) if existing else {}, version)
            actual_local_profile.mkdir(parents=True, exist_ok=True)
            _m()._persist_default_claude_settings(actual_local_profile)
            _m()._persist_default_claude_top_config(actual_local_profile)
            if force_reauth:
                # 重授权不能直接删除真实 profile 里的旧凭据；用户取消时历史账号仍要可用。
                # 因此给登录容器挂一个一次性 profile 副本，并移除副本里的 credentials，
                # 迫使 `claude auth login` 进入 OAuth 流程，commit 成功后再白名单覆盖回真实 profile。
                local_profile = _m().BENCH_DATA / "login-sessions" / sid / "profile"
                host_profile = _m().HOST_BENCH_DATA / "login-sessions" / sid / "profile"
                shutil.rmtree(local_profile.parent, ignore_errors=True)
                local_profile.mkdir(parents=True, exist_ok=True)
                _m()._copy_profile_whitelist_to_claude_home(actual_local_profile, local_profile)
                try:
                    (local_profile / ".credentials.json").unlink()
                except FileNotFoundError:
                    pass
                _m()._persist_default_claude_settings(local_profile)
                _m()._persist_default_claude_top_config(local_profile)
            else:
                host_profile = actual_host_profile
                local_profile = actual_local_profile
            _m().CA_DIR.mkdir(parents=True, exist_ok=True)
            host_ca = _m().HOST_BENCH_DATA / "ca"

            sidecar_name = f"bench-login-sidecar-{sid}"
            worker_name = f"bench-login-worker-{sid}"
            sidecar_id: Optional[str] = None
            worker_network: str = "bridge"
            # login 模式与 task 模式共用同一派生指纹；TZ 使用同一套显式优先规则，
            # 确保 OAuth 时和后续 API 调用在 Anthropic 端看起来是同一台机器。
            fp = _m().derive_fingerprint(name)

            # 有代理才起 sidecar；没填的话直走宿主默认网络（用户自担风险）
            if proxy.get("host"):
                sidecar_env = _m()._sidecar_proxy_env(proxy)
                sidecar_env["DNS_READY_HOST"] = _m().DNS_READY_HOST
                sidecar = self.client.containers.run(
                    _m().SIDECAR_IMAGE,
                    name=sidecar_name,
                    hostname=fp["hostname"],
                    mac_address=fp["mac"],
                    detach=True,
                    auto_remove=False,
                    cap_add=["NET_ADMIN"],
                    devices=["/dev/net/tun:/dev/net/tun"],
                    volumes={
                        str(host_ca): {"bind": "/ca", "mode": "rw"},
                    },
                    environment=sidecar_env,
                )
                sidecar_id = sidecar.id
                _m()._wait_sidecar_ready(self.client, sidecar_id)
                worker_network = f"container:{sidecar_name}"

            # worker：login 模式，profile 目录直接 rw 挂到 node 用户 HOME。
            # hostname 注入条件:network_mode=container:xxx 时 Docker 拒绝
            # 同时传 hostname(会继承 sidecar 的);只在 bridge 模式自己设。
            # MAC 同样:有 sidecar 时由 sidecar 决定,bridge 模式我们控不了。
            # mem_limit 与 task 模式一致,确保 login 时 Anthropic 看到的
            # constrainedMemory 跟后续 task 时是同一台机器。
            _m()._make_worker_owned(local_profile)
            worker_kwargs: dict = {
                "name": worker_name,
                "mem_limit": fp["mem"],
                "memswap_limit": fp["mem"],
                "detach": True,
                "auto_remove": False,
                "tty": True,
                "stdin_open": True,
                "network_mode": worker_network,
                "volumes": {
                    str(host_profile): {"bind": f"{_m().WORKER_HOME}/.claude", "mode": "rw"},
                    str(host_ca): {"bind": "/etc/mitm", "mode": "ro"},
                },
                "environment": {
                    "WORKER_MODE": "login",
                    "USE_SIDECAR_DNS": "1" if sidecar_id else "0",
                    "HOME": _m().WORKER_HOME,
                    "ACC_NAME": name,
                    "CLAUDE_CODE_VERSION": claude_code_version,
                    "TZ": tz,
                    "LANG": fp["lang"],
                    "LC_ALL": fp["lang"],
                },
            }
            if worker_network == "bridge":
                # 走 bridge 才能自己设 hostname;共享 netns 时继承 sidecar 的
                worker_kwargs["hostname"] = fp["hostname"]
            worker = self.client.containers.run(_m().WORKER_IMAGE, **worker_kwargs)

            session = _m().LoginSession(
                sid, name, sidecar_id, worker.id, proxy, local_profile,
                force_reauth, claude_code_version,
            )
            with self._lock:
                self.sessions[sid] = session
            return session
        except Exception:
            try:
                if draft_registered:
                    if 'container' in locals():
                        _m().account_runtime.cleanup(_m().account_runtime.execution_token(container.id, f"login:{sid}"))
                    drafts.save(draft_row, phase="interrupted")
            finally:
                with self._lock:
                    self._name_locks.pop(name, None)
            if force_reauth:
                shutil.rmtree(_m().BENCH_DATA / "login-sessions" / sid, ignore_errors=True)
            raise

    def _start_remote_draft(self, node_id, name, sid, proxy, timezone, version):
        """首次新建先冻结节点与NULL环境，再沿具体协调器准备原登录。"""
        if _m().cluster_draft_logins is None or _m().cluster_draft_logins.prepare_admission is None:
            raise ValueError('节点草稿登录服务尚未就绪')
        node=_m().cluster_service.store.get(node_id)
        prepared=json.loads(node['preparation_json'] or '{}')
        if (not node['enabled'] or prepared.get('state')!='prepared'
                or prepared.get('release')!=_m().cluster_draft_logins.ledger.release):
            raise ValueError('所选节点需要先启用并完成同批组件准备')
        with _m()._profile_lock(name):
            drafts=_m()._login_drafts()
            row=_m().account_runtime._row(name,timezone=timezone)
            drafts.guard(row)
            profile=_m().PROFILES_DIR/name
            drafts._safe_tree(profile,_m().PROFILES_DIR)
            _m()._persist_default_claude_settings(profile)
            _m()._persist_default_claude_top_config(profile)
            version,_=_m()._resolve_account_cli_version({},version)
            files={filename:(profile/filename).read_text(encoding='utf-8') for filename in ('.claude.json','settings.json')
                if (profile/filename).is_file()}
            try:
                settings=DraftLoginSettings(name=name,timezone=json.loads(row['fingerprint_json'])['tz'],upstream_proxy_scheme=proxy.get('scheme') or 'socks5',
                    upstream_socks5_host=proxy.get('host') or '',upstream_socks5_port=proxy.get('port') or 1080,
                    upstream_socks5_user=proxy.get('user') or '',upstream_socks5_pass=proxy.get('pass') or '')
                work=DraftLoginWork(id=uuid.uuid4().hex,sid=sid,environment_id=row['environment_id'],name=name,
                    draft_generation=uuid.uuid4().hex,version=version,home='/home/node/.v3-login/'+sid,
                    preparation_sha256=draft_preparation_sha256(settings,row['fingerprint_json'],files),
                    expires_at=int(_m().time.time())+int(os.environ.get('V3_LOGIN_TTL_SECONDS','1800')))
                preparation=DraftLoginPreparation(node_key=node['node_key'],work=work,settings=settings,
                    fingerprint_json=row['fingerprint_json'],profile_files=files)
            except (ValueError,TypeError):
                raise ValueError('节点草稿配置无效，请检查名称、代理、时区和版本') from None
            drafts.save(row,sid=sid,generation=work.draft_generation,phase='preparing',version=version,
                home=work.home,created_at=_m().time.time(),node_id=node_id,node_key=node['node_key'],
                node_name=node['name'],node_prepare_intent=False)
        try:
            operation=_m().cluster_draft_logins.start(node_id,preparation,owner_locked=True)
        except Exception:
            drafts.save(row,phase='interrupted')
            raise
        drafts.save(row,phase='authorizing')
        return self._remote_draft_session(operation)

    def get(self, sid: str) -> Optional[LoginSession]:
        """读取当前会话，重启后按持久SID恢复具体节点操作。

        :param sid: 原登录标识。
        :return: 原会话或None。
        """
        session=self.sessions.get(sid)
        if session is not None or re.fullmatch('[a-f0-9]{12}',sid) is None:
            return session
        rows=[row for coordinator in (_m().cluster_logins,_m().cluster_bound_logins,_m().cluster_draft_logins) if coordinator is not None
            for row in [coordinator.find(sid)] if row is not None]
        if len(rows)>1:
            raise ValueError('原登录SID关联了冲突的节点操作')
        row=rows[0] if rows else None
        if row is None:
            return None
        commit=(row['record'].get('node_receipt') or {}).get('commit') or {}
        if row['phase']=='closed' and (commit.get('stage')!='accepted' or commit.get('cleanup_pending') is not False):
            return None
        return self._remote_session(row)

    def _remote_session(self, row: dict) -> LoginSession:
        """按冻结操作恢复管理会话，历史完成结果保留原绑定身份。

        :param row: 原具体登录账本。
        :return: 原SID对应的管理会话。
        """
        work=row['record']['work']
        if work.get('kind')=='draft-login':
            return self._remote_draft_session(row)
        scope=ExecutionScope.model_validate(row['record']['scope'])
        coordinator=_m().cluster_bound_logins if scope.gateway_account_id is not None else _m().cluster_logins
        if coordinator is None:
            raise ValueError('原节点登录协调器尚未就绪')
        if row['phase']=='closed':
            connection=_m().get_db()
            try:
                current=connection.execute('SELECT * FROM accounts WHERE id=?',(scope.account_id,)).fetchone()
            finally:
                connection.close()
            if current is None:
                raise ValueError('原登录账号记录暂不可读')
            account=dict(current)
        else:
            account=coordinator.sessions._account(scope,available=False)
        proxy={key:account.get(source) for key,source in (('scheme','upstream_proxy_scheme'),('host','upstream_socks5_host'),
            ('port','upstream_socks5_port'),('user','upstream_socks5_user'),('pass','upstream_socks5_pass'))}
        operation=row['operation_id']
        session=_m().LoginSession(work['sid'],account['name'],None,'remote-account-login:'+operation,proxy,
            _m().BENCH_DATA/'remote-login-sessions'/operation/'unavailable',True,work['version'])
        session.account_id=account['id']
        session.environment_id=scope.environment_id
        session.binding_id=scope.gateway_account_id
        session.identity=work.get('expected_identity',{})
        session.remote_operation,session.remote_expires_at=operation,work['expires_at']
        if (row['record'].get('node_receipt') or {}).get('commit'):
            session.phase='committed' if row['phase']=='closed' else 'submitting'
        elif row['phase'] in ('reconcile','stopping','closed'):
            session.phase='ended'
        with self._lock:
            previous=self.sessions.setdefault(session.sid,session)
            if row['phase']!='closed':
                self._name_locks[account['name']]=session.sid
            return previous

    def _remote_draft_session(self, row: dict) -> LoginSession:
        """原草稿SID直接恢复为远程管理会话，原实际HOME始终留在Node。"""
        if _m().cluster_draft_logins is None:
            raise ValueError('原节点草稿协调器尚未就绪')
        preparation=_m().cluster_draft_logins.preparation(row)
        work,settings=preparation.work,preparation.settings
        proxy={'scheme':settings.upstream_proxy_scheme,'host':settings.upstream_socks5_host,
            'port':settings.upstream_socks5_port,'user':settings.upstream_socks5_user,'pass':settings.upstream_socks5_pass}
        session=_m().LoginSession(work.sid,work.name,None,'remote-draft-login:'+work.id,proxy,
            _m().BENCH_DATA/'remote-login-sessions'/work.id/'unavailable',True,work.version)
        session.remote_operation,session.remote_expires_at=work.id,work.expires_at
        session.environment_id,session.draft_generation=work.environment_id,work.draft_generation
        session.account_id,session.home=row['saved_account_id'],work.home
        if (row['record'].get('node_receipt') or {}).get('commit'):
            session.phase='committed' if row['phase']=='closed' else 'submitting'
        else:
            session.phase='ended' if row['phase'] in ('closed','reconcile','stopping','deleting') else (
                'preparing' if row['phase']=='preparing' else 'authorizing')
        with self._lock:
            previous=self.sessions.setdefault(work.sid,session)
            if row['phase']!='closed':
                self._name_locks[work.name]=work.sid
            return previous

    def auth_status(self, sid: str) -> dict:
        s = self.get(sid)
        if not s:
            raise KeyError(sid)
        if s.remote_operation:
            status=_m()._remote_session_logins(s).status(s.remote_operation)
            return {'loggedIn':status.get('credentials_ready') is True,'authMethod':status.get('auth_method')}
        if _m().account_runtime:
            result = _m().account_runtime.exec_cli(_m().account_runtime.execution_token(s.worker_id, f"login:{s.sid}"),
                ["claude", "auth", "status"], s.home, s.version)
            try:
                return json.loads(result.output)
            except (ValueError, TypeError):
                return {"loggedIn": False}
        api = self.client.api
        ex = api.exec_create(
            s.worker_id, ["claude", "auth", "status"],
            stdout=True, stderr=True,
            user=_m().WORKER_USER,
            environment=_m()._claude_exec_env(s.sidecar_id is not None, {"CLAUDE_CODE_VERSION": s.version}),
            workdir=_m().WORKER_HOME,
        )
        raw = api.exec_start(ex["Id"])
        text = raw.decode("utf-8", errors="ignore").strip()
        # claude auth status 返回 JSON
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text, "loggedIn": False}

    def persist_top_config(self, sid: str) -> None:
        """
        把登录容器内的 $HOME/.claude.json 写回 profile 目录。

        不能把该文件直接 bind mount 到容器内：Claude Code 用临时文件 +
        rename 原子写配置，Docker file bind mount 会让 rename 报 EBUSY。
        """
        s = self.get(sid)
        if not s:
            raise KeyError(sid)
        api = self.client.api
        ex = api.exec_create(
            s.worker_id,
            ["sh", "-lc", "cat \"$HOME/.claude.json\""],
            stdout=True,
            stderr=True,
            user=_m().WORKER_USER,
            environment={"HOME": s.home},
            workdir=s.home,
        )
        raw = api.exec_start(ex["Id"])
        inspected = api.exec_inspect(ex["Id"])
        if inspected.get("ExitCode") != 0:
            raise ValueError(
                f"failed to read top-level .claude.json: exit "
                f"{inspected.get('ExitCode')}"
            )
        text = raw.decode("utf-8", errors="ignore")
        if not text.strip():
            raise ValueError("top-level .claude.json is empty or missing")
        path = _m().BENCH_DATA / "profiles" / s.name / ".claude.json"
        path.write_text(text, encoding="utf-8")
        _m()._persist_default_claude_top_config(path.parent)
        _m()._make_worker_owned(path)

    def persist_profile_files(self, sid: str) -> None:
        """
        把登录容器写入的认证文件同步回真实账号 profile。

        :param sid: 登录会话 ID
        :return: None
        """
        s = self.get(sid)
        if not s:
            raise KeyError(sid)
        src_credentials = s.profile_dir / ".credentials.json"
        if not src_credentials.exists():
            raise ValueError("login session did not produce .credentials.json")
        dst_profile = _m().BENCH_DATA / "profiles" / s.name
        dst_profile.mkdir(parents=True, exist_ok=True)
        for name in (".credentials.json", "settings.json"):
            src = s.profile_dir / name
            if not src.exists() or not src.is_file():
                continue
            dst = dst_profile / name
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
            _m()._make_worker_owned(dst)

    def cleanup(self, sid: str) -> None:
        with self._lock:
            s = self.sessions.get(sid)
        if not s:
            return
        if s.remote_operation:
            _m()._remote_session_logins(s).cancel(s.remote_operation,owner_locked=True)
            with self._lock:
                s.phase='cancelled'
                self.sessions.pop(sid,None)
                if self._name_locks.get(s.name)==sid:
                    self._name_locks.pop(s.name)
            return
        if _m().account_runtime:
            _m().account_runtime.cleanup(_m().account_runtime.execution_token(s.worker_id, f"login:{sid}"))
            if s.binding_id is not None:
                pending_lease = _m().cc2api_client._request("GET", f"/admin/runtime/accounts/{s.binding_id}/lease").get("lease")
                if pending_lease:
                    _m().account_runtime.reconcile(s.commit_context["environment_id"])
                    if _m().cc2api_client._request("GET", f"/admin/runtime/accounts/{s.binding_id}/lease").get("lease"):
                        raise ValueError("登录维护门禁仍需对账")
                s.commit_context["path"].unlink(missing_ok=True)
                if _m().credential_ownership:
                    _m().credential_ownership.close_reauth(s.account_id, s.sid)
            if s.force_reauth:
                # 未提交草稿取消保留已写入产物；完整删除走独立归属校验路径。
                if not s.environment_id:
                    shutil.rmtree(s.profile_dir.parent, ignore_errors=True)
            if s.environment_id:
                drafts = _m()._login_drafts()
                row = drafts.row(s.environment_id)
                if row and row["account_id"] is None and drafts.record(row)["phase"] != "deleting":
                    drafts.save(row, phase="cancelled")
            with self._lock:
                s.phase = "cancelled"
                s.import_payload, s.authorization_url = None, None
                self.sessions.pop(sid, None)
                if self._name_locks.get(s.name) == sid:
                    del self._name_locks[s.name]
            return
        with self._lock:
            self.sessions.pop(sid, None)
        for cid in (s.worker_id, s.sidecar_id):
            if not cid:
                continue
            try:
                c = self.client.containers.get(cid)
                try:
                    c.stop(timeout=3)
                except Exception:
                    pass
                c.remove(force=True)
            except Exception:
                pass
        if s.force_reauth:
            shutil.rmtree(s.profile_dir.parent, ignore_errors=True)
        with self._lock:
            if self._name_locks.get(s.name) == sid:
                del self._name_locks[s.name]

    def commit_bound(self, session: LoginSession) -> dict:
        """提交已绑定账号重授权；调用方须先取得账号所有权锁。

        :param session: 原固定环境的登录会话
        :return: 不含凭据的提交结果；结果未知时保留暂存与门禁
        """
        connection = _m().get_db()
        try:
            row = connection.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (session.account_id,)).fetchone()
        finally:
            connection.close()
        if not row or row["name"] != session.name or row["cc2api_account_id"] != session.binding_id:
            raise ValueError("原关联账号已改变，不能提交重授权")
        blocker = _m()._oauth_owner_transition_blocker(dict(row), session.sid)
        if blocker:
            raise ValueError(f"账号仍有活动工作：{blocker}")
        path = session.commit_context["path"]
        snapshot = None
        if path.exists():
            record = json.loads(path.read_text())
            snapshot = _m().cc2api_client.import_status(session.binding_id, record["operation_id"])
        else:
            status = self.auth_status(session.sid)
            if not status.get("loggedIn"):
                raise ValueError("尚未登录，请先在终端完成授权")
            session.auth_method = status.get("authMethod")
            identity = _m()._read_bench_profile_identity(session.name, session.profile_dir, session.profile_dir.parent / ".claude.json")
            if session.identity.get("account_uuid") and not identity.get("account_uuid"):
                raise ValueError("新登录缺少账号 UUID，不能使用旧身份替代")
            _m()._validate_cc2api_identity(identity, session.identity)
            if _m()._normalize_identity_value(identity["email"]) != _m()._normalize_identity_value(session.identity.get("email")):
                raise ValueError("新登录邮箱与原关联账号不匹配")
            organization = _m()._normalize_identity_value(session.identity.get("organization_uuid"))
            if organization and organization != _m()._normalize_identity_value(identity.get("organization_uuid")):
                raise ValueError("新登录组织与原关联账号不匹配")
            context = _m().account_runtime.login_commit_context(session)
            if context["environment_id"] != session.commit_context["environment_id"] or context["generation"] != session.commit_context["generation"]:
                raise ValueError("原登录环境代次已改变")
            operation_id = uuid.uuid4().hex
            record = {"sid": session.sid, "name": session.name, "account_id": session.account_id,
                "cc2api_account_id": session.binding_id, "operation_id": operation_id,
                "environment_id": context["environment_id"], "generation": context["generation"],
                "lease": context["lease"], "phase": "submitting", "auth_method": status.get("authMethod"),
                "identity": {key: identity[key] for key in ("email", "account_uuid", "organization_uuid")}}
            session.import_payload = {key: identity[key] for key in ("email", "account_uuid", "organization_uuid", "access_token", "refresh_token", "expires_at")}
            # 旧登录产物缺字段时不改变原导入摘要；真实元数据与新凭据在同一事务提交。
            session.import_payload.update({key: identity[key] for key in ("subscription_type", "rate_limit_tier") if identity.get(key) is not None})
            session.import_payload.update(operation_id=operation_id, owner=context["lease"]["owner"], generation=context["lease"]["generation"])
            # 提交意图先落盘；HTTP 超时不能被误当成“尚未更新远端”。
            atomic_json(path, record)
            session.phase = "submitting"
        if snapshot is None:
            if session.import_payload is None:
                raise ValueError("提交结果需先对账，请在环境页执行对账")
            snapshot = _m().cc2api_client.import_credentials(session.binding_id, session.import_payload)
        with _m()._profile_lock(session.name):
            _m().account_runtime.finish_bound_login(record, snapshot)
        result = {"id": session.account_id, "name": session.name, "auth_method": record.get("auth_method"),
            "cc2api_account_id": session.binding_id, "credentials_synced": True}
        try:
            _m().account_runtime.login_commit_context(session)
        except ValueError:
            _m().account_runtime.reconcile(record["environment_id"])
            if path.exists():
                raise ValueError("凭据已同步，但登录维护仍需对账") from None
        self.cleanup(session.sid)
        session.phase, session.import_payload = "committed", None
        with self._lock:
            self.completed[session.sid] = {"result": result, "expires_at": _m().time.time() + 1800}
        return result

    def cleanup_reconciled(self, environment_id: str) -> None:
        """对账完成后解除遗留登录占用，让原页面可重试并允许重新登录。

        :param environment_id: 已完成对账的固定环境
        :return: None；未确认时保留会话
        """
        with self._lock:
            sessions = [session for session in self.sessions.values() if session.commit_context.get("environment_id") == environment_id
                or session.environment_id == environment_id]
        for session in sessions:
            with _m()._oauth_owner_lock(session.name):
                if self.get(session.sid) is not session:
                    continue
                if session.binding_id is None:
                    drafts = _m()._login_drafts()
                    row = drafts.row(environment_id)
                    if not row or row["account_id"] is not None or row["state"] != "stopped":
                        continue
                    record = drafts.guard(row, session.draft_generation)
                    if (record.get("sid") != session.sid or _m().account_runtime.environment_jobs(environment_id)
                        or (_m().account_runtime._root(row) / "runtime" / "execution.json").exists()):
                        continue
                    # 只收口本代已停止的未绑定会话，不让旧名称占用挡住恢复/重登。
                    self.cleanup(session.sid)
                    continue
                if _m().account_runtime.environment_jobs(environment_id) or session.commit_context["path"].exists():
                    continue
                snapshot = _m().cc2api_client.import_status(session.binding_id, session.import_payload["operation_id"]) if session.import_payload else None
                self.cleanup(session.sid)
                if snapshot is not None:
                    with self._lock:
                        self.completed[session.sid] = {"expires_at": _m().time.time() + 1800, "result": {
                            "id": session.account_id, "name": session.name, "auth_method": session.auth_method,
                            "cc2api_account_id": session.binding_id, "credentials_synced": True}}


class ContinueManager:
    """管理 runs 的继续对话 PTY 会话"""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner
        self.sessions: dict[str, ContinueSession] = {}
        self._run_locks: dict[str, str] = {}
        self._lock = threading.Lock()
        self._capture_started_at = 0.0

    def cleanup_stale(self) -> None:
        """启动时清掉上次残留的 bench-continue-* 容器"""
        if _m().account_runtime:
            return
        try:
            for c in self.runner.client.containers.list(
                all=True, filters={"name": "bench-continue-"}
            ):
                try:
                    c.remove(force=True)
                except Exception:
                    pass
        except Exception:
            pass

    def has_active_account(self, account_id: int) -> bool:
        """
        判断账号是否存在活跃的继续对话 worker。

        :param account_id: accounts.id
        :return: 存在活跃 continue 会话时返回 True
        """
        with self._lock:
            return any(
                session.account_id == account_id
                for session in self.sessions.values()
            )

    def start(self, run: dict, account: dict) -> ContinueSession:
        """
        为一个完成 run 启动继续对话会话。

        :param run: runs 表行
        :param account: accounts 表行
        :return: ContinueSession
        """
        policy = _m()._account_run_window(account)
        if not policy["allowed"]:
            raise ValueError(_m()._window_message(policy))
        if _m().login_manager and _m().login_manager.has_active_name(str(account["name"])):
            raise ValueError("账号正在重新授权，请完成后再继续对话")
        session_id = _m()._find_latest_claude_session_id(run["id"])
        if not session_id:
            raise ValueError(
                f"运行 {run['id']} 未创建 Claude 会话，无法继续；"
                "该 run 没有可恢复记录，请重新运行任务"
            )
        with self._lock:
            if run["id"] in self._run_locks:
                raise ValueError(f"continue session already active for run {run['id']}")
            sid = uuid.uuid4().hex[:12]
            self._run_locks[run["id"]] = sid
        unstarted_admission = False
        try:
            permission_mode = _m()._resolve_capture_permission_mode(
                run.get("capture_permission_mode")
            )
            if _m().quota_guard and _m().quota_guard.snapshot(account).get("account_error"):
                raise ValueError("账号存在永久认证异常，需先人工核实")
            source = f"continue:{sid}:0"
            sidecar_id, worker_id = None, None
            if not _m().quota_guard or _m().quota_guard.admit(account, source):
                if account.get("cc2api_account_id") is not None:
                    _m()._sync_bound_account_credentials_locked(account, 2400)
                # 凭据准备有外部等待，入场检查通过后仍可能跨过关窗边界。
                policy = _m()._account_run_window(account)
                if not policy["allowed"]:
                    unstarted_admission = True
                    raise ValueError(_m()._window_message(policy))
                sidecar_id, worker_id = self.runner.start_continue(sid, run, account, session_id)
            session = _m().ContinueSession(
                sid,
                run["id"],
                int(account["id"]),
                sidecar_id,
                worker_id,
                session_id,
                permission_mode,
            )
            session.run = dict(run)
            session.run_window = policy
            session.identity = _m()._quota_identity(account) if _m().quota_guard else ""
            session.quota = _m().quota_guard.snapshot(account) if _m().quota_guard else {}
            with self._lock:
                self.sessions[sid] = session
                if run.get("run_kind") == "capture":
                    if worker_id:
                        self._capture_started_at = _m().time.time()
                    else:
                        session.resume_not_before = _m().time.time() + 900
            return session
        except Exception:
            if _m().quota_guard:
                _m().quota_guard.release(account, f"continue:{sid}:0", unstarted=unstarted_admission)
            with self._lock:
                self._run_locks.pop(run["id"], None)
            raise

    def get(self, sid: str) -> Optional[ContinueSession]:
        """按 sid 返回继续对话会话。"""
        return self.sessions.get(sid)

    def cleanup(self, sid: str) -> None:
        """停止并清理继续对话容器，同时尽量回写本地配置。"""
        with self._lock:
            s = self.sessions.get(sid)
            remote = bool(s and _m().cluster_continues and _m().cluster_continues.handles(s.worker_id))
            if not remote:
                s = self.sessions.pop(sid, None)
        if not s:
            return
        with s.guard_lock:
            s.status = "closed"
            s.connected = False
            self.runner.persist_worker_profile(s.worker_id)
            try:
                self.runner.cleanup(s.sidecar_id, s.worker_id)
            except Exception:
                if remote:
                    s.status = 'reconcile'
                    s.quota = {'message': '原节点续聊实际停止等待核对'}
                raise
            if remote:
                with self._lock:
                    if self.sessions.get(sid) is s:
                        self.sessions.pop(sid)
            if _m().quota_guard and not remote:
                conn = _m().get_db()
                try:
                    account_row = conn.execute("SELECT * FROM accounts WHERE id=?", (s.account_id,)).fetchone()
                finally:
                    conn.close()
                if account_row:
                    _m().quota_guard.consume(dict(account_row))
                    _m().quota_guard.release(dict(account_row), f"continue:{s.sid}:{s.generation}")
        if not _m().account_runtime:
            conn = _m().get_db()
            try:
                row = conn.execute(
                    "SELECT name FROM accounts WHERE id=?",
                    (s.account_id,),
                ).fetchone()
                if row:
                    _m()._copy_claude_home_whitelist_to_profile(
                        _m().WORKSPACES_DIR / s.run_id / ".claude-home",
                        _m().PROFILES_DIR / row["name"],
                    )
            finally:
                conn.close()
            workspace_top_config = _m().WORKSPACES_DIR / s.run_id / ".claude.json"
            claude_home_top_config = _m().WORKSPACES_DIR / s.run_id / ".claude-home" / ".claude.json"
            if claude_home_top_config.exists():
                try:
                    shutil.copy2(claude_home_top_config, workspace_top_config)
                    _m()._make_worker_owned(workspace_top_config)
                except OSError:
                    pass
        with self._lock:
            if self._run_locks.get(s.run_id) == sid:
                del self._run_locks[s.run_id]

    def _suspend_quota(self, session: ContinueSession, account: dict) -> None:
        source = f"continue:{session.sid}:{session.generation}"
        session.status = "quota_wait"
        session.quota = _m().quota_guard.snapshot(account)
        if session.run.get("run_kind") == "capture":
            session.resume_not_before = _m().time.time() + 900
        self.runner.persist_worker_profile(session.worker_id)
        # 若删除失败，保留原 ID；下轮重试，绝不启动第二份执行。
        if _m().account_runtime:
            self.runner.cleanup(session.sidecar_id, session.worker_id)
        else:
            for container_id in (session.worker_id, session.sidecar_id):
                if container_id:
                    try:
                        self.runner.client.containers.get(container_id).remove(force=True)
                    except NotFound:
                        pass
        session.sidecar_id = None
        session.worker_id = None
        _m().quota_guard.release(account, source)
        session.generation += 1

    def _apply_control(self, session: ContinueSession, account: dict) -> bool:
        source = f"continue:{session.sid}:{session.generation}"
        try:
            payload = _m()._read_quota_control(session.run_id, source)
        except (OSError, ValueError):
            payload = {}
        if payload is None:
            return False
        if isinstance(payload, dict) and payload.get("source") == source and payload.get("status") == "quota_wait":
            _m().quota_guard.record_control_state(account, source, payload)
            if _m().quota_guard.snapshot(account).get("account_error"):
                session.quota = _m().quota_guard.snapshot(account)
                self.cleanup(session.sid)
            else:
                self._suspend_quota(session, account)
        else:
            session.quota = {"message": "额度门禁执行异常，继续会话已停止"}
            self.cleanup(session.sid)
        return True

    def quota_tick(self, account: dict) -> None:
        """
        收口已耗尽的交互执行，到期恢复仍在线的原会话。

        :param account: 当前账号行
        :return: None
        """
        with self._lock:
            sessions = [session for session in self.sessions.values() if session.account_id == account["id"]]
        for session in sessions:
            with session.guard_lock:
                if self.get(session.sid) is not session or session.status == "closed":
                    continue
                if not account.get("enabled") or _m()._quota_identity(account) != session.identity:
                    self.cleanup(session.sid)
                    continue
                source = f"continue:{session.sid}:{session.generation}"
                session.run_window = _m()._account_run_window(account)
                if _m().quota_guard.snapshot(account).get("account_error"):
                    session.quota = _m().quota_guard.snapshot(account)
                    self.cleanup(session.sid)
                    continue
                if session.status == "running" and self._apply_control(session, account):
                    continue
                if session.status != "quota_wait":
                    continue
                session.quota = _m().quota_guard.snapshot(account)
                if session.worker_id or session.sidecar_id:
                    self._suspend_quota(session, account)
                    continue
                if not session.connected or _m().time.time() < session.resume_not_before:
                    continue
                if session.run.get("run_kind") == "capture" and not _m().quota_guard.capture_resume_ready(session.run_id):
                    continue
                with _m()._oauth_owner_lock(str(account["name"])):
                    conn = _m().get_db()
                    try:
                        current = _m()._get_available_account(conn, session.account_id)
                        original = conn.execute("SELECT deleted_at FROM runs WHERE id=?", (session.run_id,)).fetchone()
                    finally:
                        conn.close()
                    if not current or not original or original["deleted_at"] is not None:
                        self.cleanup(session.sid)
                        continue
                    account = dict(current)
                    session.run_window = _m()._account_run_window(account)
                    if not session.run_window["allowed"]:
                        continue
                    if not _m().quota_guard.admit(account, source):
                        continue
                    try:
                        if account.get("cc2api_account_id") is not None:
                            _m()._sync_bound_account_credentials_locked(account, 2400)
                        # 保留原等待会话，并退还尚未发起执行的恢复机会。
                        session.run_window = _m()._account_run_window(account)
                        if not session.run_window["allowed"]:
                            _m().quota_guard.release(account, source, unstarted=True)
                            continue
                        run = {**session.run, "continue_generation": session.generation}
                        session.sidecar_id, session.worker_id = self.runner.start_continue(
                            session.sid, run, account, session.session_id)
                        session.status = "running"
                        if session.run.get("run_kind") == "capture":
                            with self._lock:
                                self._capture_started_at = _m().time.time()
                    except Exception:
                        # 非额度失败遵循失败收口，不在后台反复重建或重试认证。
                        _m().quota_guard.release(account, source)
                        self.cleanup(session.sid)

    def send_input(self, session: ContinueSession, generation: int, raw, data: bytes) -> bool:
        """
        只向仍有效且允许输入的 PTY 发送，不缓存等待期输入。

        :param session: 当前继续会话
        :param generation: 浏览器桥对应执行代次
        :param raw: PTY socket
        :param data: 文本或二进制输入
        :return: 实际发送时返回 True
        """
        with session.guard_lock:
            if self.get(session.sid) is not session or session.status != "running" or generation != session.generation:
                return False
            conn = _m().get_db()
            try:
                row = _m()._get_available_account(conn, session.account_id)
            finally:
                conn.close()
            if row is None:
                self.cleanup(session.sid)
                return False
            account = dict(row)
            session.run_window = _m()._account_run_window(account)
            if not session.run_window["allowed"]:
                return False
            if _m().quota_guard:
                _m().quota_guard.consume(account)
                if self._apply_control(session, account):
                    return False
                state = _m().quota_guard.snapshot(account)
                if state["blocked"] or (state["retry_ready"] and state["recovery_source"] != f"continue:{session.sid}:{generation}"):
                    self._suspend_quota(session, account)
                    return False
            raw.send(data)
            return True
