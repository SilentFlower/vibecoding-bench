"""为固定 AGY 1.5.20 构造只含已结束用户及模型步骤的会话。"""
from contextlib import closing
import hashlib
import os
import sqlite3
import time
from uuid import UUID, uuid4

from .contract import InputError
from .headless_search import FRAME_LIMIT, _fields, _only
from .tui_caller_tools import _native_call, is_internal_call

DONE = 3
USER_INPUT = 14
PLANNER_RESPONSE = 15


def _varint(value):
    encoded = bytearray()
    while value >= 128:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return encoded


def _message(*fields):
    encoded = bytearray()
    for number, value in fields:
        if isinstance(value, int):
            encoded.extend(_varint(number << 3))
            encoded.extend(_varint(value))
        else:
            data = value.encode() if isinstance(value, str) else value
            encoded.extend(_varint((number << 3) | 2))
            encoded.extend(_varint(len(data)))
            encoded.extend(data)
    return encoded


def _timestamp(nanoseconds):
    seconds, nanos = divmod(nanoseconds, 10**9)
    return _message((1, seconds), (2, nanos))


def _steps(steps, session, trajectory, start, *, offset=0, turn=-1):
    for index, (role, text) in enumerate(steps, offset):
        user = role == 'user'
        if user:
            turn += 1
        coordinate = _message((1, trajectory), (2, index), (3, max(turn, 0)), (4, session))
        meta = _message((1, _timestamp(start + index * 10**6)), (3, 4 if user else 2),
                        (12, str(uuid4())), (20, coordinate), (35, uuid4().hex))
        kind = USER_INPUT if user else PLANNER_RESPONSE
        # 只产生已完成的文字步骤。历史里的函数名和参数只是正文，原生执行器不会重跑。
        body = ((19, _message((2, text), (3, _message((1, text))), (4, ''))) if user else
                (20, _message((1, text), (8, text))))
        payload = _message((1, kind), (4, DONE), (5, meta), body)
        yield index, kind, DONE, meta, payload


def _is_completed_internal_step(metadata):
    """核对已结束工具步是否确属内置工具（如 read_resource/manage_task），避免误放行已交付的外部调用。
    @param metadata 原生步骤 metadata protobuf 字节。@return 确属内置工具时为真。
    """
    if not isinstance(metadata, bytes) or len(metadata) > FRAME_LIMIT:
        return False
    try:
        call = _native_call(_only(_fields(metadata), 4))
    except (KeyError, TypeError, ValueError):
        return False
    return is_internal_call(call)


def resume_copy(source, target, session, step, tail, planner_sha256=None, *, reject_external_media=False):
    """复制已关闭的同版原生会话。仅在新副本中把待回填批次改成已确认的历史文字。
    @param source 已停止写入的本机库。@param target 新工作区的空目标路径。
    @param session 原生会话标识。@param step 已核验的模型步骤。@param tail 已配对的模型调用和用户结果，普通续问为空。
    @param planner_sha256 首次绑定工具时冻结的原生计划摘要。
    @param reject_external_media 升级交接时拒绝含已清理外存媒体路径的会话库，改走历史重导入。
    @return 恢复后最后一个已完成的步骤编号。校验失败时由调用方走原历史导入。
    """
    if (not source.is_file() or source.is_symlink() or source.resolve() != source
            or str(UUID(session)) != session or type(step) is not int or step < 0):
        raise ValueError('原对话库身份不符')
    for ext in ('-wal', '-shm', '-journal'):
        side = source.with_name(source.name + ext)
        if side.is_symlink() or side.exists() and not side.is_file():
            raise ValueError('原对话库附属文件异常')
    # 原进程已退出。先取得只读快照，遇锁或代次漂移直接放弃此次优化。
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=0)) as src:
        src.execute('BEGIN')
        if src.execute('PRAGMA user_version').fetchone() != (1,):
            raise ValueError('原对话库版本不符')
        (trajectory, cascade), = src.execute('SELECT trajectory_id, cascade_id FROM trajectory_meta')
        if cascade != session or str(UUID(trajectory)) != trajectory:
            raise ValueError('原对话轨迹不符')
        if src.execute('SELECT step_type,status,step_format FROM steps WHERE idx=?', (step,)).fetchone() != (
                PLANNER_RESPONSE, DONE, 0):
            raise ValueError('模型步骤未完成')
        if tail:
            row = src.execute('SELECT step_payload FROM steps WHERE idx=? AND length(step_payload)<=?',
                              (step, FRAME_LIMIT)).fetchone()
            if not row or not isinstance(row[0], bytes) or hashlib.sha256(row[0]).hexdigest() != planner_sha256:
                raise ValueError('原工具计划发生变化')
        # 停放后允许尚未完成的外部 MCP 占位，以及同批已完成的内置工具（read_resource/manage_task）；
        # 若已有外部工具结果或新模型步，仍拒绝复用以防重复执行。
        if not tail:
            if src.execute('SELECT 1 FROM steps WHERE idx>? LIMIT 1', (step,)).fetchone():
                raise ValueError('原会话已推进')
        else:
            for step_type, status, metadata in src.execute(
                    'SELECT step_type, status, metadata FROM steps WHERE idx>?', (step,)):
                if step_type != 132 or status is None:
                    raise ValueError('原会话已推进')
                if status in (3, 4, 7) and not _is_completed_internal_step(metadata):
                    raise ValueError('原会话已推进')
        if reject_external_media:
            # 1.5.32+ 将用户上传媒体外存于原 HOME 的 .user_uploaded 目录并在 step_payload 写入绝对路径；
            # 升级交接时旧 HOME 已清理，保留步骤若含外存路径标记则放弃复用 upgrade.db，改走历史重导入防丢图。
            kept_limit = step - 1 if tail else step
            for (payload,) in src.execute('SELECT step_payload FROM steps WHERE idx<=?', (kept_limit,)):
                if isinstance(payload, bytes) and b'/.user_uploaded/' in payload:
                    raise ValueError('原生会话含已清理外存媒体')
        with target.open('xb') as stream:
            os.fchmod(stream.fileno(), 0o600)
        with closing(sqlite3.connect(target.as_uri() + '?mode=rw', uri=True, timeout=0)) as dst, dst:
            src.backup(dst)
            if not tail:
                return step
            if len(tail) < 2 or tail[0][0] != 'model' or tail[-1][0] != 'user':
                raise ValueError('停放批次缺少完整模型调用和结果')
            # 保留包括原生压缩步骤在内的已完成前缀。替换原始调用计划，禁止 CLI 恢复时再次执行。
            dst.execute('DELETE FROM steps WHERE idx>=?', (step,))
            turn = dst.execute('SELECT count(*) FROM steps WHERE step_type=?', (USER_INPUT,)).fetchone()[0] - 1
            start = time.time_ns() - (step + len(tail)) * 10**6
            dst.executemany('INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, ?, ?, ?, ?)',
                            _steps(tail, session, trajectory, start, offset=step, turn=turn))
            return step + len(tail) - 1


def seed(home, steps):
    """写入原厂刚创建并关闭的空白会话。@param home 本次私有 HOME。
    @param steps 已校验的原角色及有序正文。@return 新会话 UUID 与最后一个原生步骤。
    """
    directory = home / '.gemini/antigravity-cli/conversations'
    try:
        database, = directory.glob('*.db')
        session = database.stem
        if not database.is_file() or database.resolve() != database or str(UUID(session)) != session:
            raise ValueError
        # 保留 CLI 冻结的 Agent、权限和工作区元数据。缺少这些字段时恢复会选用默认 Agent。
        with closing(sqlite3.connect(database.as_uri() + '?mode=rw', uri=True, timeout=0)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('PRAGMA user_version').fetchone() != (1,) or db.execute('SELECT 1 FROM steps LIMIT 1').fetchone():
                raise ValueError
            (trajectory,), = db.execute('SELECT trajectory_id FROM trajectory_meta WHERE cascade_id=?', (session,))
            if not isinstance(trajectory, str) or str(UUID(trajectory)) != trajectory:
                raise ValueError
            start = time.time_ns() - len(steps) * 10**6
            db.executemany('INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, ?, ?, ?, ?)',
                           _steps(steps, session, trajectory, start))
    except (OSError, ValueError, sqlite3.Error):
        raise InputError('agy_tui_history_unverified', field='/body/contents') from None
    return session, len(steps) - 1
