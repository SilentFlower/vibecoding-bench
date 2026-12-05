"""账号 TUI 事件源依照本次发送器提交的绑定启动或恢复官方进程。"""

from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
from hashlib import file_digest, sha256
from itertools import chain, count
import json
from logging import getLogger
import os
from pathlib import Path
import re
from stat import S_IMODE, S_ISREG
from subprocess import Popen
from typing import BinaryIO, TypeVar
from uuid import UUID, uuid4

from runtime_files import (
    _exchange_files, _rename_without_replace, _write_text_at, atomic_json, atomic_text, directory_fd,
    private_directory,
)


IMPORT_BOUNDARY = "flower2apiImportBoundary"
SESSION_POOL_PROTOCOL = 2
_FIXED_SESSION = ContextVar("tui_fixed_session", default=None)
_ReadResult = TypeVar("_ReadResult")
_LOG = getLogger(__name__)
_POOL_ARCHIVE = re.compile(
    r"(?P<archive>pool-(?P<session>[0-9a-fA-F-]{36})-(?P<revision>[0-9a-fA-F-]{36})\.jsonl)"
    r"(?:\.swap-(?P<digest>[0-9a-f]{64}))?"
)


class _MissingMainHistory(ValueError):
    """已核验的原生档案暂时只有非主轮记录。"""


@dataclass(frozen=True)
class HistoryReplay:
    """同一分叉用于本次启动的确认前缀，文件生命周期由调用者管理。
    @param native_id 私有档案的原生 UUID。@param path 本轮可追加的临时确认前缀。
    """

    native_id: str
    path: Path


@dataclass
class WorkspaceLaunchObservation:
    """记录同一次工作区启动的本机事实。
    @param history_published 本次已从外部输入发布已验证历史。
    @param origin 子进程启动后确认的会话来源。
    """

    history_published: bool = False
    origin: str | None = None


def _key(fields) -> str:
    # 与发送器相同的有序 JSON 元组，显式编码避免不同身份字段拼接成相同字符串。
    data = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(data).hexdigest()


def _branch_id(native_id: str, boundary: str, revision: int) -> str:
    digest = bytes.fromhex(_key(("v2-history-branch", native_id, boundary, revision)))
    return str(UUID(bytes=digest[:16], version=4))


def _owned_dir(stack: ExitStack, path: Path) -> int:
    fd = directory_fd(path)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or S_IMODE(info.st_mode) != 0o700:
        raise ValueError("V2 工作区目录的归属或权限不符")
    return fd


def _owned_file(directory: int, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    stream = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if (
        not S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        stream.close()
        raise ValueError("V2 会话文件的归属或权限不符")
    return stream


def _project_history_dir(config: Path, work: Path) -> Path:
    return config / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(work))


def _main_history(stream, work: Path, native_id: str) -> Iterator[dict]:
    main = False
    for line in stream:
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("V2 恢复历史记录必须为对象")
        if row.get("type") in ("user", "assistant") and not row.get("isSidechain"):
            if row.get("sessionId") != native_id or row.get("cwd") != str(work):
                raise ValueError("V2 恢复历史与当前会话工作区不匹配")
            main = True
            yield row
    if not main:
        raise _MissingMainHistory("V2 恢复历史缺少原生主轮")


def _binding_path(reservation: dict, storage: Path):
    scope = (reservation["account_id"], reservation["environment_id"], reservation["principal_id"])
    session = reservation["session_id"]
    key = _key((scope, session))
    return scope, session, key, storage / "tui-workspaces" / (key + ".json")


def _session_uuid(value: object) -> bool:
    """核对会话 UUID 的连字符格式，保留原有大小写。@param value 待核对值。@return 是否合法。"""
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value.lower()
    except ValueError:
        return False


def bind_transient_workspace(reservation: dict, storage: Path, *, upstream_session_id: str | None = None) -> dict:
    """在一次性账号目录内建立可由原启动器核对的绑定。
    @param reservation 已认领的独立判定预留。@param storage 本轮独占的空目录。@return 固定启动位置。
    @param upstream_session_id 可选，已认证的池运行 ID，临时存储仍独立分配。
    """
    scope, session, key, binding = _binding_path(reservation, storage)
    private_directory(binding.parent)
    work = binding.parent / _key((scope, "session", session))
    private_directory(work)
    native_id = str(uuid4())
    atomic_json(binding, {"session_key": key, "client_path": None, "native_session_id": native_id})
    launch = {"version": 1, "work_dir": str(work), "binding_file": str(binding), "native_session_id": native_id}
    if upstream_session_id is not None:
        if not _session_uuid(upstream_session_id):
            raise ValueError("临时会话的上游 UUID 无效")
        atomic_json(binding.with_suffix(".pool.json"), {"version": 1, "native_session_id": native_id,
            "upstream_session_id": upstream_session_id, "history_session_ids": [native_id, upstream_session_id]})
        launch["upstream_session_id"] = upstream_session_id
    return launch


def _read_binding(stack: ExitStack, scope, session: str, key: str, path: Path) -> tuple[str, Path]:
    parent = _owned_dir(stack, path.parent)
    with _owned_file(parent, path.name) as stream:
        record = json.load(stream)
    native_id = record["native_session_id"]
    if record["session_key"] != key or str(UUID(native_id)) != native_id or UUID(native_id).version != 4:
        raise ValueError("V2 原生会话身份不匹配")
    client = record["client_path"]
    project = _key((scope, "project", client) if client is not None else (scope, "session", session))
    return native_id, path.parent / project


def _history_ids(record: dict) -> set[str]:
    # 旧条目只用于选择可恢复的档案，单条损坏不应阻断其它历史或本次启动。
    return {value.lower() for value in record["history_session_ids"] if _session_uuid(value)}


def _pool_record(stack: ExitStack, binding: Path, native_id: str) -> dict:
    path = binding.with_suffix(".pool.json")
    directory = _owned_dir(stack, path.parent)
    try:
        with _owned_file(directory, path.name) as stream:
            record = json.load(stream)
    except FileNotFoundError:
        return {"upstream_session_id": None, "history_session_ids": [native_id]}
    if (not isinstance(record, dict)
            or not {"version", "native_session_id", "upstream_session_id"}.issubset(record)
            or type(record["version"]) is not int or record["version"] != 1
            or not _session_uuid(record["native_session_id"])
            or record["native_session_id"].lower() != native_id.lower()):
        raise ValueError("V2 上游会话绑定无效")
    upstream = record["upstream_session_id"]
    if upstream is not None and not _session_uuid(upstream):
        raise ValueError("V2 上游会话绑定与私有历史不符")
    # 旧档索引缺失或损坏时，当前目录与运行身份仍可单独核对。
    if not isinstance(record.get("history_session_ids"), list):
        record["history_session_ids"] = []
    return record


def bound_upstream_session(reservation: dict, storage: Path) -> str | None:
    """读取已恢复原轮的持久上游身份。@param reservation 已鉴权执行键。@param storage 账号卷。
    @return 已绑定的池 ID，旧格式或尚未建立工作区时为空。
    """
    with ExitStack() as stack:
        scope, session, key, path = _binding_path(reservation, storage)
        try:
            native_id, _ = _read_binding(stack, scope, session, key, path)
        except FileNotFoundError:
            return None
        return _pool_record(stack, path, native_id)["upstream_session_id"]


def read_bound_history(
    reservation: dict, storage: Path, read: Callable[[Iterator[dict]], _ReadResult],
) -> Iterator[_ReadResult]:
    """在准备阶段逐档查验原生主档和同绑定已发布的分叉。
    @param reservation 同一受信 socket 的准备身份。@param storage 账号卷。
    @param read 消费一份完整主链并读取所需事实。@return 每份有效档案独立读回的事实。
    """
    try:
        with ExitStack() as stack:
            fields = _binding_path(reservation, storage)
            native_id, work = _read_binding(stack, *fields)
            pool = _pool_record(stack, fields[-1], native_id)
            history_ids = _history_ids(pool) | {native_id.lower()}
            if pool["upstream_session_id"] is not None:
                history_ids.add(pool["upstream_session_id"].lower())
            config = storage / "tui-sessions" / native_id / "home" / ".claude"
            project = _owned_dir(stack, _project_history_dir(config, work))
            names = set(os.listdir(project))
            branches = {}
            for name in sorted(names):
                archived = _POOL_ARCHIVE.fullmatch(name)
                candidate = name.removesuffix(".jsonl")
                if archived is None and candidate == name:
                    continue
                try:
                    runtime_id = archived["session"] if archived is not None else candidate
                    if (not _session_uuid(runtime_id)
                            or archived is not None and (runtime_id.lower() not in history_ids
                                                         or not _session_uuid(archived["revision"]))):
                        continue
                    with _owned_file(project, name) as stream:
                        if (archived is not None and (digest := archived["digest"]) is not None
                                and _fixed_archive_exchanged(project, runtime_id, stream, digest) is not True):
                            continue
                        rows = _main_history(stream, work, runtime_id)
                        first = next(rows)
                        if archived is None and candidate.lower() not in history_ids:
                            boundary = first.get(IMPORT_BOUNDARY)
                            if not isinstance(boundary, str) or not re.fullmatch(r"[0-9a-f]{64}", boundary):
                                continue
                            if boundary not in branches:
                                # 用发布时相同的规则从当前绑定派生，单有相同工作目录的档案不能提供来源。
                                siblings = set()
                                for revision in count():
                                    derived = _branch_id(native_id, boundary, revision)
                                    if derived + ".jsonl" not in names:
                                        break
                                    siblings.add(derived)
                                branches[boundary] = siblings
                            if candidate not in branches[boundary]:
                                continue
                        result = read(chain((first,), rows))
                except (KeyError, OSError, TypeError, ValueError):
                    # 一份损坏档案没有可用来源。其它完整档案仍按本绑定独立核对。
                    continue
                yield result
    except (KeyError, OSError, TypeError, ValueError):
        # 来源校验只用于证明已发生的响应。未取得证据的输入沿既有能力边界收口。
        return


def _resume_path(stack: ExitStack, config: Path, work: Path, native_id: str, required: bool,
                 *, replay_dir: Path | None = None):
    # 只对确实不存在的记录允许初次启动。链接、损坏记录和错误归属必须由原检查明确拒绝。
    project = replay_dir if replay_dir is not None else _project_history_dir(config, work)
    name = native_id + ".jsonl"
    try:
        if replay_dir is None:
            directory = directory_fd(project)
            stack.callback(os.close, directory)
        else:
            directory = _owned_dir(stack, project)
        stream = _owned_file(directory, name)
    except FileNotFoundError:
        if required:
            raise
        return None
    with stream:
        for _ in _main_history(stream, work, native_id):
            pass
    return project / name


def _history_digest(stream: BinaryIO) -> str:
    stream.seek(0)
    digest = file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return digest


def _fixed_archive_exchanged(directory: int, native_id: str, stream: BinaryIO, digest: str) -> bool | None:
    # 文件级恢复会改变 inode。只按已核验旧主档的内容判断交换阶段。
    try:
        with _owned_file(directory, native_id + ".jsonl") as primary:
            if _history_digest(primary) == digest:
                # 即使草稿恰好等于原档，主档仍已保存这份历史，可安全收走草稿。
                return False
    except (OSError, ValueError):
        pass
    return True if _history_digest(stream) == digest else None


def _finish_fixed_archive(directory: int, pending: str, archive: str, digest: str) -> None:
    # 先同步交换，再把原主档移到旧内核也认识的归档名。
    os.fsync(directory)
    try:
        _rename_without_replace(directory, pending, archive)
    except OSError as error:
        # 交换已落盘。旧档仍可经暂存名和原摘要读取时，改名可以留给下一次归档。
        try:
            with _owned_file(directory, pending) as stream:
                preserved = _history_digest(stream) == digest
        except (OSError, ValueError):
            preserved = False
        if not preserved:
            raise
        _LOG.warning("固定池会话旧档已保留，归档改名待重试 errno=%s", error.errno)
        return
    os.fsync(directory)


def _recover_fixed_archives(directory: int, native_id: str) -> None:
    for name in os.listdir(directory):
        match = _POOL_ARCHIVE.fullmatch(name)
        if (match is None or match["session"] != native_id or (digest := match["digest"]) is None
                or not _session_uuid(match["revision"])):
            continue
        try:
            with _owned_file(directory, name) as stream:
                exchanged = _fixed_archive_exchanged(directory, native_id, stream, digest)
        except (OSError, ValueError):
            continue
        if exchanged is True:
            _finish_fixed_archive(directory, name, match["archive"], digest)
        elif exchanged is False:
            os.unlink(name, dir_fd=directory)


def _replace_fixed_history(
    directory: int, native_id: str, archive: str, original: BinaryIO, value: str | Iterable[str],
) -> None:
    """在已锁定的私有目录中交换两个完整档案。
    @param directory 已核验并锁定的目录描述符。@param native_id 固定的原生运行 ID。
    @param archive 本次归档名。@param original 已核验的原主档。
    @param value 待发布的 JSONL 文本。@return 无。
    """
    digest = _history_digest(original)
    pending = f"{archive}.swap-{digest}"
    try:
        _write_text_at(directory, pending, value, 0o600)
        os.fsync(original.fileno())
        os.fsync(directory)
        _exchange_files(directory, pending, native_id + ".jsonl")
    except BaseException:
        # 系统调用返回至 Python 之前也可能中断。只清理原主档仍完整留存的草稿。
        try:
            with _owned_file(directory, pending) as stream:
                if _fixed_archive_exchanged(directory, native_id, stream, digest) is False:
                    os.unlink(pending, dir_fd=directory)
        except (OSError, ValueError):
            pass
        raise
    _finish_fixed_archive(directory, pending, archive, digest)


def publish_workspace_history(
    config: Path, work: Path, native_id: str,
    matches: Callable[[Iterator[dict]], bool],
    render: Callable[[str], str | Iterable[str]] | None,
    *, boundary: str, replay: Callable[[Iterator[dict], str], Path | None] | None = None,
    observation: WorkspaceLaunchObservation | None = None,
    fixed_session: bool = False,
) -> str | HistoryReplay:
    """按工作区绑定选择新会话或发布已核对的历史。

    @param config 账号内原生会话的私有配置目录。
    @param work 启动器已核验的工作目录。
    @param native_id 发送器工作区绑定中的会话 UUID。
    @param matches 比较已有全部主链与本次确认边界。
    @param render 以选中的原生 UUID 生成完整 JSONL 或有序文本片段。纯新轮传 None，CLI 自行创建记录。
    @param boundary 规范化确认历史和生效设置的摘要。
    @param replay 可选，在已推进的同一分叉上为本次启动保存确认前缀。
    @param observation 可选，同一 CLI 启动的外部历史发布记录。
    @param fixed_session 原生池固定运行 ID，历史分支归档到同一私有目录。
    @return 本次会话 UUID，或带临时确认前缀的同一分叉。
    """
    # 回滚到旧会话内核时，宿主仍从可信绑定施加运行 ID，旧导入函数继续使用原签名。
    fixed_session = fixed_session or _FIXED_SESSION.get() == native_id
    if not _session_uuid(native_id) or not fixed_session and UUID(native_id).version != 4:
        raise ValueError("冷导入需要已绑定的原生会话 UUID")
    project = _project_history_dir(config, work)
    private_directory(project.parent)
    private_directory(project)
    with ExitStack() as stack:
        directory = _owned_dir(stack, project)
        # 所有导入者在同一个目录内完成比较和原子发布。原有会话记录可能仍是恢复或分支的依据。
        flock(directory, LOCK_EX)
        if fixed_session:
            name = native_id + ".jsonl"
            try:
                stream = stack.enter_context(_owned_file(directory, name))
            except FileNotFoundError:
                stream = None
            matched = False
            if stream is not None:
                try:
                    matched = matches(_main_history(stream, work, native_id))
                except _MissingMainHistory:
                    pass
            try:
                _recover_fixed_archives(directory, native_id)
            except OSError as error:
                # 与输入吻合的主档可直接恢复。补齐旧归档的写入失败由下一次尝试处理。
                if not matched:
                    raise
                _LOG.warning("固定池会话沿原主档恢复，待补归档 errno=%s", error.errno)
            if matched:
                return native_id
            if stream is None:
                if render is None:
                    return native_id
                atomic_text(project / name, render(native_id), replace=False)
            else:
                archive = f"pool-{native_id}-{uuid4()}.jsonl"
                if render is None:
                    os.rename(name, archive, src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                    return native_id
                _replace_fixed_history(directory, native_id, archive, stream, render(native_id))
            if observation is not None:
                observation.history_published = True
            return native_id
        candidate = native_id
        for revision in count():
            name = candidate + ".jsonl"
            try:
                stream = _owned_file(directory, name)
            except FileNotFoundError:
                if render is not None:
                    atomic_text(project / name, render(candidate), replace=False)
                    if observation is not None:
                        observation.history_published = True
                return candidate
            with stream:
                try:
                    if matches(_main_history(stream, work, candidate)):
                        return candidate
                    if replay is not None and candidate != native_id:
                        stream.seek(0)
                        if prefix := replay(_main_history(stream, work, candidate), candidate):
                            return HistoryReplay(candidate, prefix)
                except _MissingMainHistory:
                    if render is None:
                        raise
                    # 完整确认历史可在独立分叉导入。占用原 UUID 的元数据档案继续保留。
            if render is None:
                return str(uuid4())
            # 分叉按登记会话和确认边界定位。一份记录已推进时，保留它并继续查找同一边界的后续记录。
            candidate = _branch_id(native_id, boundary, revision)


def launch_workspace_cli(
    reservation: dict,
    command: dict,
    *,
    program: Path,
    arguments: list[str],
    config_dir: Path,
    environment: dict[str, str],
    resume: bool | None,
    terminal_fd: int,
    storage: Path = Path("/native"),
    program_fd: int | None = None,
    inherited_fds: tuple[int, ...] = (),
    initialize_profile: Callable[[Path], None] | None = None,
    prepare_history: Callable[[Path, Path, str], str | HistoryReplay] | None = None,
    recover_incomplete_history: bool = False,
    observation: WorkspaceLaunchObservation | None = None,
) -> Popen:
    """在该账号发送器绑定的目录启动交互 CLI，继承事件源已分配的 PTY。

    @param reservation 同一受信 socket 的 prepare 身份。
    @param command 同一预留的 send 指令，由事件源单次认领。
    @param program 账号角色已核对的官方 CLI 可执行文件。
    @param arguments 受信事件源提供的交互参数，启动和恢复选项由本函数追加。
    @param config_dir 账号在本角色中使用的官方配置目录。
    @param environment 账号角色已准备的环境。
    @param resume True 要求已登记历史，False 首次启动，None 在同一绑定已有历史时恢复。
    @param terminal_fd 事件源持有的 PTY 从端。
    @param storage sender 与事件源共用的受控账号卷。
    @param program_fd 可选的已核验程序描述符，由同容器隔离入口在执行时关闭。
    @param inherited_fds 受信启动器额外传入的同会话描述符。
    @param initialize_profile 可选，新会话由受信控制端为已核验目录初始化独立配置。
    @param prepare_history 可选，在已核验工作区选会话及临时确认前缀。恢复要求合法历史，纯新轮要求所选 UUID 尚无历史。
    @param recover_incomplete_history 仅已核对的旧工具回执可在原档缺少主轮时另开 CLI。
    @param observation 可选，写入实际启动所用的会话来源。
    @return 由事件源负责监督与回收的官方进程。
    """
    if (
        command.get("action") != "send"
        or command.get("reservation_id") != reservation["reservation_id"]
    ):
        raise ValueError("V2 提交与已准备预留不匹配")
    launch = command["workspace"]
    scope, session, key, path = _binding_path(reservation, storage)
    if launch["version"] != 1 or str(path) != launch["binding_file"]:
        raise ValueError("V2 提交绑定属于其他会话")
    with ExitStack() as stack:
        native_id, work = _read_binding(stack, scope, session, key, path)
        if native_id != launch["native_session_id"]:
            raise ValueError("V2 原生会话身份不匹配")
        if str(work) != launch["work_dir"]:
            raise ValueError("V2 提交工作目录不属于当前绑定")
        cwd = _owned_dir(stack, work)
        pool = _pool_record(stack, path, native_id)
        upstream = pool["upstream_session_id"]
        if (upstream is not None and "upstream_session_id" not in launch
                and not reservation.get("continuation_only", False)):
            # 旧发送器启动新的普通 actor 时恢复原行为；有效工具回执仍保留原池身份。
            history = pool["history_session_ids"]
            if upstream.lower() not in _history_ids(pool):
                history = [*history, upstream]
            pool = {**pool, "upstream_session_id": None, "history_session_ids": history}
            atomic_json(path.with_suffix(".pool.json"), pool)
            upstream = None
        if "upstream_session_id" in launch:
            submitted = launch["upstream_session_id"]
            if ((submitted is None) != (upstream is None)
                    or submitted is not None and (not _session_uuid(submitted)
                                                   or submitted.lower() != upstream.lower())):
                raise ValueError("V2 提交上游身份与持久绑定不符")
        if upstream is not None:
            native_id = upstream
        replay = None
        if prepare_history is not None:
            fixed = _FIXED_SESSION.set(upstream)
            try:
                selected = prepare_history(config_dir, work, native_id)
            finally:
                _FIXED_SESSION.reset(fixed)
            if isinstance(selected, HistoryReplay):
                native_id, replay = selected.native_id, selected.path
            else:
                native_id = selected
            if not _session_uuid(native_id) or upstream is None and UUID(native_id).version != 4:
                raise ValueError("V2 导入历史未返回原生会话 UUID")
            if upstream is not None:
                if native_id.lower() != upstream.lower():
                    raise ValueError("V2 导入历史改变了已固定的上游身份")
                native_id = upstream
            if resume is None:
                resume = True
        session_args = ["--session-id", native_id]
        history = None
        if resume is not False or prepare_history is not None:
            try:
                history = _resume_path(stack, config_dir, work, native_id, required=resume is True)
            except _MissingMainHistory:
                if not recover_incomplete_history or prepare_history is not None or resume is not None:
                    raise
                # 旧回执的正文已由账本核对。写主轮前退出的原档不参与恢复，另开会话保留原档和绑定。
                if upstream is not None:
                    publish_workspace_history(config_dir, work, upstream, lambda rows: False, None,
                                              boundary="", fixed_session=True)
                session_args = ["--session-id", upstream or str(uuid4())]
        if history is not None:
            if resume is False:
                raise ValueError("V2 新会话 UUID 已有历史记录")
            if replay is not None:
                if replay.parent.parent != config_dir or replay.name != history.name:
                    raise ValueError("V2 临时恢复记录不属于当前会话配置")
                history = _resume_path(stack, config_dir, work, native_id, required=True, replay_dir=replay.parent)
            session_args = ["--resume", str(history)]
        if initialize_profile is not None:
            # 节点迁移只复制对话；首次在目标恢复时按同一私有 cwd 重建本机信任配置。
            initialize_profile(work)
        # 真实 cwd 由已核验的目录描述符确定，Windows 和远程路径始终留在原始 Messages 正文中。
        descriptors = (cwd,) if program_fd is None else (cwd, program_fd)
        process = Popen(
            ["/usr/bin/setsid", "--ctty", program, *arguments, *session_args],
            cwd=f"/proc/self/fd/{cwd}",
            pass_fds=(*descriptors, *inherited_fds),
            stdin=terminal_fd,
            stdout=terminal_fd,
            stderr=terminal_fd,
            env={**environment, "CLAUDE_CONFIG_DIR": str(config_dir)},
        )
        if observation is not None:
            if history is None:
                observation.origin = "new_session"
            elif observation.history_published:
                observation.origin = "external_import"
            else:
                observation.origin = "disk_resume"
        return process
