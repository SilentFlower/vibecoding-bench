"""为固定 AGY 1.5.20 构造只含已结束用户及模型步骤的会话。"""
from contextlib import closing
import sqlite3
import time
from uuid import UUID, uuid4

from .contract import InputError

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


def _steps(steps, session, trajectory, start):
    turn = -1
    for index, (role, text) in enumerate(steps):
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
