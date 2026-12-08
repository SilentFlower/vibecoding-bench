"""保存账号事件源亲自观察到的工具续轮依据。"""

from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Lock
import time
from uuid import uuid4

from runtime_files import private_directory
from tui_input_policy import InputRejection


# 宿主换核和事件源读历史必须采用同一判断。调用方只传固定 SQLite 模式名。
TOOL_STARTED_FOR_HISTORY = """r.state='tool_started' AND r.request IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM {schema}.interrupted_tool_receipts i
                    WHERE i.actor=r.actor AND i.revision=r.revision)
    AND NOT EXISTS (SELECT 1 FROM {schema}.receipt_recovery_attempts t
                    WHERE t.actor=r.actor AND t.revision=r.revision
                    AND t.state NOT IN ('released','failed'))"""


def digest(value):
    """计算有序 JSON 的摘要。@param value 私有比较对象。@return 十六进制摘要。"""
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


class ReceiptCheckpoints:
    """按账号内的实际进程身份保存恢复依据。"""

    def __init__(self, storage):
        """选择账号私有目录。@param storage 账号卷，测试可使用内存。@return 无。"""
        self.directory = Path(storage) / "tui-reconnect" if storage is not None else None
        self.db = None
        self.lock = Lock()

    def _connect(self):
        if self.db is None:
            if self.directory is not None:
                private_directory(self.directory)
            path = self.directory / "receipts.db" if self.directory is not None else ":memory:"
            db = sqlite3.connect(path, check_same_thread=False)
            db.execute("""CREATE TABLE IF NOT EXISTS receipt_cli_versions (
                actor TEXT PRIMARY KEY, revision TEXT NOT NULL, version TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                actor TEXT PRIMARY KEY, session TEXT NOT NULL, history TEXT NOT NULL,
                blocks TEXT NOT NULL, expires REAL NOT NULL, request TEXT, state TEXT NOT NULL, revision TEXT NOT NULL)""")
            # 旧版事件源仍按原表布局写入。原生边界仅与同一修订相关，旧写者不会继承本轮策略。
            db.execute("""CREATE TABLE IF NOT EXISTS native_receipt_inputs (
                actor TEXT PRIMARY KEY, revision TEXT NOT NULL, context TEXT NOT NULL)""")
            # 完整 CC 的根轮选项只供分叉核对。旧版同样可以读取普通恢复记录。
            db.execute("""CREATE TABLE IF NOT EXISTS cc_receipt_fork_scopes (
                actor TEXT PRIMARY KEY, revision TEXT NOT NULL, scope TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_tool_history (
                scope TEXT NOT NULL, history TEXT NOT NULL, tools TEXT NOT NULL, actor_key TEXT NOT NULL,
                blocks TEXT NOT NULL, revision TEXT NOT NULL, expires REAL NOT NULL,
                PRIMARY KEY(scope,history,tools))""")
            db.execute("CREATE INDEX IF NOT EXISTS agent_tool_history_expiry ON agent_tool_history(expires)")
            db.execute("""CREATE TABLE IF NOT EXISTS parked_receipts (
                actor TEXT PRIMARY KEY, revision TEXT NOT NULL, scope TEXT NOT NULL, tools TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS interrupted_tool_receipts (
                actor TEXT PRIMARY KEY, revision TEXT NOT NULL, native_limit TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS consumed_receipt_recoveries (
                actor TEXT NOT NULL, revision TEXT NOT NULL, request TEXT NOT NULL,
                native_limit TEXT, expires REAL NOT NULL, PRIMARY KEY(actor,revision))""")
            db.execute("""CREATE TABLE IF NOT EXISTS receipt_recovery_attempts (
                actor TEXT NOT NULL, revision TEXT NOT NULL, attempt TEXT NOT NULL,
                request TEXT NOT NULL, state TEXT NOT NULL, prior_state TEXT NOT NULL,
                expires REAL NOT NULL, PRIMARY KEY(actor,revision,attempt))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS receipt_recovery_active
                ON receipt_recovery_attempts(actor,revision)
                WHERE state IN ('prepared','submitted','unknown')""")
            self.db = db
        return self.db

    def offer(self, key, session, history, blocks, lifetime, *, native=None, cc_fork_scope=None, agent_scope=None, cli_version=None):
        """记录已完成的新工具组。@param key 完整身份。@param session 私有工作区。
        @param history 原历史摘要。@param blocks 声明摘要。@param lifetime 有效秒数。
        @param cli_version 产生本组回执的 CLI 版本。
        @param native 当前原生根轮的策略与摘要，供原进程丢失时核对。
        @param cc_fork_scope 完整 CC 根轮选项摘要。@param agent_scope 子代理公开会话归属。
        @return 此次声明的独有修订。
        """
        now = time.time()
        revision = uuid4().hex
        with self.lock, self._connect() as db:
            identity = digest(key)
            db.execute("DELETE FROM receipts WHERE expires <= ?", (now,))
            db.execute("DELETE FROM consumed_receipt_recoveries WHERE expires <= ?", (now,))
            db.execute("DELETE FROM receipt_recovery_attempts WHERE expires <= ?", (now,))
            db.execute("DELETE FROM native_receipt_inputs WHERE actor NOT IN (SELECT actor FROM receipts)")
            db.execute("DELETE FROM cc_receipt_fork_scopes WHERE actor NOT IN (SELECT actor FROM receipts)")
            db.execute("DELETE FROM parked_receipts WHERE actor NOT IN (SELECT actor FROM receipts)")
            db.execute("DELETE FROM receipt_cli_versions WHERE actor NOT IN (SELECT actor FROM receipts)")
            db.execute("DELETE FROM interrupted_tool_receipts WHERE actor=? OR actor NOT IN (SELECT actor FROM receipts)",
                       (identity,))
            if cli_version is not None:
                db.execute("INSERT OR REPLACE INTO receipt_cli_versions VALUES (?,?,?)", (digest(key), revision, cli_version))
            db.execute("DELETE FROM parked_receipts WHERE actor=?", (digest(key),))
            db.execute("INSERT OR REPLACE INTO receipts VALUES (?,?,?,?,?,NULL,'open',?)",
                       (digest(key), session, history, json.dumps(blocks), now + lifetime, revision))
            if agent_scope is not None:
                # 子轮进入下一个工具后，之前发出的组仍可被同一子代理用于独立追问。
                ids = sorted(b["id"] for b in blocks if b["type"] == "tool_use")
                db.execute("DELETE FROM agent_tool_history WHERE expires <= ?", (now,))
                db.execute("INSERT OR REPLACE INTO agent_tool_history VALUES (?,?,?,?,?,?,?)",
                           (digest(agent_scope), history, digest(ids), json.dumps(key), json.dumps(blocks),
                            revision, now + lifetime))
            if native is not None:
                db.execute("INSERT OR REPLACE INTO native_receipt_inputs VALUES (?,?,?)",
                           (digest(key), revision, json.dumps(native)))
            if cc_fork_scope is not None:
                db.execute("INSERT OR REPLACE INTO cc_receipt_fork_scopes VALUES (?,?,?)",
                           (digest(key), revision, cc_fork_scope))
        return revision

    def cli_version(self, key, revision):
        """取得当前回执修订记录的实际 CLI 版本。@param key 原会话。@param revision 回执修订。@return 版本或空。"""
        with self.lock, self._connect() as db:
            row = db.execute("SELECT version FROM receipt_cli_versions WHERE actor=? AND revision=?", (digest(key), revision)).fetchone()
            return row[0] if row else None

    def find(self, key, *, for_fork=False):
        """读取未过期的声明。@param key 完整身份。@param for_fork 只核对分叉归属。
        @return 私有会话、回执摘要和本修订的原生边界。
        """
        with self.lock:
            row = self._connect().execute(
                """SELECT r.session,r.history,r.blocks,r.request,r.state,r.revision,n.context,i.revision FROM receipts r
                LEFT JOIN native_receipt_inputs n ON r.actor=n.actor AND r.revision=n.revision
                LEFT JOIN interrupted_tool_receipts i ON r.actor=i.actor AND r.revision=i.revision
                WHERE r.actor=? AND r.expires>?""",
                (digest(key), time.time())).fetchone()
        if row:
            if not for_fork and row[4] == "tool_started" and row[7] is None:
                raise InputRejection("outstanding_tool")
            if not for_fork and row[4] in ("recovered", "recovery_prepared"):
                raise InputRejection("recovery_used")
            return row[0], row[1], json.loads(row[2]), row[3], row[5], json.loads(row[6]) if row[6] else None
        return None

    def agent_tool(self, scope, history, ids, *, fork=False):
        """按原子代理、历史和工具组查回真正发出工具的分支。
        @param scope 账号、主体、会话和子代理。@param history 原输入摘要。@param ids 回执 ID。
        @param fork 另起对话允许使用客户端重排的历史。@return 原 actor、已发块摘要和修订，或空值。
        """
        with self.lock:
            db = self._connect()
            identity, tools, now = digest(scope), digest(sorted(ids)), time.time()
            row = db.execute(
                "SELECT actor_key,blocks,revision FROM agent_tool_history "
                "WHERE scope=? AND history=? AND tools=? AND expires>?",
                (identity, history, tools, now)).fetchone()
            if row is None and fork:
                # compact 或客户端重组前文后，只按同一子代理已发的唯一原组取声明，再核对实参。
                candidates = db.execute(
                    "SELECT actor_key,blocks,revision FROM agent_tool_history "
                    "WHERE scope=? AND tools=? AND expires>? LIMIT 2", (identity, tools, now)).fetchall()
                if len(candidates) > 1:
                    return None
                if len(candidates) == 1:
                    row = candidates[0]
        if row:
            return tuple(json.loads(row[0])), json.loads(row[1]), row[2]
        # 升级前产生的当前工具组已经保存在原恢复表，无需重跑工具生成新记录。
        current = self.find(scope, for_fork=True)
        if current and (fork or current[1] == history) and sorted(ids) == sorted(
                b["id"] for b in current[2] if b["type"] == "tool_use"):
            return scope, current[2], current[4]
        return None

    def tool_started_history(self, key, revision):
        """读取指定旧修订的历史证明。@param key 原 actor。@param revision 已定位的修订。
        @return 前缀、原工具声明和提交摘要，或空值。
        """
        eligible = TOOL_STARTED_FOR_HISTORY.format(schema="main")
        with self.lock:
            row = self._connect().execute(f"""SELECT r.history,r.blocks,r.request FROM receipts r
                WHERE r.actor=? AND r.revision=? AND r.expires>? AND {eligible}""",
                (digest(key), revision, time.time())).fetchone()
        return (row[0], json.loads(row[1]), row[2]) if row else None

    def cc_fork_scope(self, key, revision):
        """读取同一回执修订的 CC 根轮选项。@param key 完整身份。@param revision 回执修订。
        @return 仍有效的摘要或空值。
        """
        with self.lock:
            row = self._connect().execute(
                """SELECT f.scope FROM cc_receipt_fork_scopes f
                JOIN receipts r ON r.actor=f.actor AND r.revision=f.revision
                WHERE f.actor=? AND f.revision=? AND r.expires>?""",
                (digest(key), revision, time.time())).fetchone()
        return row[0] if row else None

    def park(self, key, revision, scope, group):
        """固定仍可冷恢复的回执，避免对账先结束它。@param key 原 actor。@param revision 原修订。
        @param scope 公开归属。@param group 原工具组摘要。@return 回执仍可从检查点接续。
        """
        with self.lock, self._connect() as db:
            return db.execute("""INSERT OR REPLACE INTO parked_receipts
                SELECT actor,revision,?,? FROM receipts WHERE actor=? AND revision=? AND expires>?
                AND state='open' AND request IS NULL""",
                (digest(scope), group, digest(key), revision, time.time())).rowcount == 1

    def waiting_revision(self, key, revision):
        """核对原修订仍待首次回填。@param key 原身份。@param revision 原修订。@return 是否仍有效。"""
        with self.lock:
            row = self._connect().execute("""SELECT 1 FROM receipts WHERE actor=? AND revision=?
                AND expires>? AND state='open' AND request IS NULL""",
                (digest(key), revision, time.time())).fetchone()
        return row is not None

    def parked(self, scope, group):
        """对账时保留仍待真实回执的精确工具组。@param scope 公开归属。@param group 工具摘要。@return 是否仍待回执。"""
        with self.lock:
            row = self._connect().execute("""SELECT 1 FROM parked_receipts p JOIN receipts r
                ON r.actor=p.actor AND r.revision=p.revision WHERE scope=? AND tools=? AND r.expires>?
                AND r.state='open' LIMIT 1""",
                (digest(scope), group, time.time())).fetchone()
        return row is not None

    def install_waiting(self, scope, group):
        """只读核对已停止旧代次的回执。@param scope 原身份。@param group 原组摘要。@return 是否仍可接回。"""
        with self.lock:
            db = self._connect()
            rows = db.execute("""SELECT r.blocks FROM receipts r WHERE r.actor=? AND r.expires>?
                AND r.state='open' AND r.request IS NULL
                UNION ALL SELECT r.blocks FROM receipts r JOIN agent_tool_history a ON r.revision=a.revision
                WHERE a.scope=? AND a.tools=? AND r.expires>? AND r.state='open' AND r.request IS NULL""",
                (digest(scope), time.time(), digest(scope), group, time.time())).fetchall()
        return any(digest(sorted(block["id"] for block in json.loads(blocks) if block["type"] == "tool_use")) == group
                   for (blocks,) in rows)

    def move_install_waiting(self, source, target, revision, old_scope, scope, group):
        """原子移交已核对的未认领原组。@param source 原 actor。@param target 新 actor。
        @param revision 原修订。@param old_scope 原会话范围。@param scope 新会话范围。
        @param group 原工具组摘要。@return 同一原回执已归属目标。
        """
        before, after = digest(source), digest(target)
        with self.lock, self._connect() as db:
            changed = db.execute("""UPDATE receipts SET actor=? WHERE actor=? AND revision=? AND expires>?
                AND state='open' AND request IS NULL AND NOT EXISTS (SELECT 1 FROM receipts WHERE actor=?)""",
                (after, before, revision, time.time(), after)).rowcount
            if changed != 1:
                return False
            # 只移动当前原修订，旧消费账本和其防重记录继续留在原代次。
            for table in ("receipt_cli_versions", "native_receipt_inputs", "cc_receipt_fork_scopes"):
                db.execute(f"UPDATE {table} SET actor=? WHERE actor=? AND revision=?", (after, before, revision))
            db.execute("DELETE FROM parked_receipts WHERE actor=? AND revision=?", (before, revision))
            db.execute("INSERT INTO parked_receipts VALUES (?,?,?,?)", (after, revision, digest(scope[:5]), group))
            db.execute("""UPDATE agent_tool_history SET scope=?,actor_key=?
                WHERE scope=? AND tools=? AND revision=? AND actor_key=?""",
                (digest(scope), json.dumps(target), digest(old_scope), group, revision, json.dumps(source)))
            return True

    def mark_interrupted_tool(self, key, revision, request, native_limit):
        """保留已退场续轮的半截工具证据。@param key 原 actor。@param revision 原回执。
        @param request 原续轮摘要。@param native_limit 允许原生非流式回退时的原输出上限。@return 是否写入。
        """
        with self.lock, self._connect() as db:
            return db.execute("""INSERT OR IGNORE INTO interrupted_tool_receipts
                SELECT actor,revision,? FROM receipts WHERE actor=? AND revision=? AND expires>?
                AND state='tool_started' AND request=?""",
                (str(native_limit) if native_limit is not None else None, digest(key), revision,
                 time.time(), request)).rowcount == 1

    def interrupted_tool_limit(self, key, revision):
        """读取当前半截工具证据的原生降额上限。@param key 原 actor。@param revision 原回执。@return 上限或空。"""
        with self.lock:
            row = self._connect().execute("""SELECT i.native_limit FROM interrupted_tool_receipts i
                JOIN receipts r ON r.actor=i.actor AND r.revision=i.revision
                WHERE i.actor=? AND i.revision=? AND r.expires>? AND r.state IN ('tool_started','recovery_ready')""",
                (digest(key), revision, time.time())).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def submit(self, key, revision, request, recovered, *, recovery_preflight=False, attempt_id=None):
        """冻结实际回执参数并消费单次恢复许可。@param key 身份。@param revision 原声明修订。@param request 参数摘要。
        @param recovered 是否消费已确认的恢复许可。@param recovery_preflight 是否预检恢复。
        @param attempt_id 当前预留身份，旧调用使用原请求摘要。@return 条件写入是否成功。
        """
        with self.lock, self._connect() as db:
            identity, now = digest(key), time.time()
            if recovered or recovery_preflight:
                attempt = attempt_id or request
                row = db.execute("SELECT state,expires FROM receipts WHERE actor=? AND revision=? AND expires>?",
                                 (identity, revision, now)).fetchone()
                if row is None:
                    return False
                active = db.execute("""SELECT attempt,request,state FROM receipt_recovery_attempts
                    WHERE actor=? AND revision=? AND state IN ('prepared','submitted','unknown')""",
                    (identity, revision)).fetchone()
                if active is not None:
                    if active != (attempt, request, 'prepared'):
                        return False
                    if recovery_preflight:
                        return True
                prior = row[0]
                recorded = db.execute("""UPDATE receipts SET request=?,state=?
                    WHERE actor=? AND revision=? AND expires>? AND (request IS NULL OR request=?) AND state=?
                    AND (state='open' OR (state='tool_started' AND EXISTS (
                        SELECT 1 FROM interrupted_tool_receipts i WHERE i.actor=receipts.actor AND i.revision=receipts.revision
                    )) OR (state='recovery_ready' AND EXISTS (
                        SELECT 1 FROM receipt_recovery_attempts a WHERE a.actor=receipts.actor AND a.revision=receipts.revision
                        AND a.state='failed'
                    )) OR (state='recovery_prepared' AND EXISTS (
                        SELECT 1 FROM receipt_recovery_attempts a WHERE a.actor=receipts.actor AND a.revision=receipts.revision
                        AND a.attempt=? AND a.request=? AND a.state='prepared'
                    )))""", (request, 'recovered' if recovered else 'recovery_prepared', identity, revision,
                             now, request, prior, attempt, request)).rowcount == 1
                if not recorded:
                    return False
                if active is None:
                    db.execute("INSERT INTO receipt_recovery_attempts VALUES (?,?,?,?,?,?,?)",
                               (identity, revision, attempt, request,
                                'submitted' if recovered else 'prepared', prior, row[1]))
                else:
                    db.execute("UPDATE receipt_recovery_attempts SET state='submitted' "
                               "WHERE actor=? AND revision=? AND attempt=?", (identity, revision, attempt))
                if recovered:
                    # 原修订的提交事实继续保留，每次尝试另外保存自己的收口结果。
                    db.execute("""INSERT OR IGNORE INTO consumed_receipt_recoveries
                        SELECT r.actor,r.revision,r.request,i.native_limit,r.expires FROM receipts r
                        LEFT JOIN interrupted_tool_receipts i ON i.actor=r.actor AND i.revision=r.revision
                        WHERE r.actor=? AND r.revision=?""", (identity, revision))
                return True
            return db.execute("""UPDATE receipts SET request=? WHERE actor=? AND revision=? AND expires>?
                AND (request IS NULL OR request=?) AND state='open'""",
                (request, identity, revision, now, request)).rowcount == 1

    def recovery_available(self, key, revision):
        """核对前次已确认失败的恢复是否已归还提交权。@param key 原身份。
        @param revision 原工具修订。@return 是否允许新的恢复尝试。
        """
        with self.lock:
            row = self._connect().execute("""SELECT 1 FROM receipts r WHERE actor=? AND revision=?
                AND expires>? AND state='recovery_ready' AND EXISTS (
                    SELECT 1 FROM receipt_recovery_attempts a WHERE a.actor=r.actor AND a.revision=r.revision AND a.state='failed'
                ) AND NOT EXISTS (
                    SELECT 1 FROM receipt_recovery_attempts a WHERE a.actor=r.actor AND a.revision=r.revision
                    AND a.state IN ('prepared','submitted','unknown')
                )""", (digest(key), revision, time.time())).fetchone()
        return row is not None

    def recovery_can_fork(self, key, revision):
        """核对中断后能否独立导入历史。@param key 原 actor。@param revision 原工具修订。
        @return 是否已收口且允许启动独立生成。
        """
        now = time.time()
        with self.lock:
            row = self._connect().execute("""SELECT 1 FROM receipt_recovery_attempts a
                WHERE a.actor=? AND a.revision=? AND a.expires>? AND a.state IN ('unknown','tool_delivered')
                AND NOT EXISTS (SELECT 1 FROM receipt_recovery_attempts live
                    WHERE live.actor=a.actor AND live.revision=a.revision
                    AND live.state IN ('prepared','submitted','complete'))
                AND (a.state='tool_delivered' OR NOT EXISTS (SELECT 1 FROM receipts next
                    WHERE next.actor=a.actor AND next.revision<>a.revision AND next.expires>?))""",
                (digest(key), revision, now, now)).fetchone()
        return row is not None

    def finish_recovery(self, key, revision, attempt, request, *, unsubmitted=False, retryable=False,
                        completed=False, tool_delivered=False):
        """按原进程退出证明收口指定恢复。@param key 原身份。@param revision 原修订。
        @param attempt 原预留。@param request 原请求摘要。@param unsubmitted 是否确定未提交。
        @param retryable 是否已确认中断且工具边界可恢复。@param completed 是否成功完成。
        @param tool_delivered 是否已经发布可执行的新工具。@return 是否记录。
        """
        with self.lock, self._connect() as db:
            identity = digest(key)
            row = db.execute("SELECT state,prior_state FROM receipt_recovery_attempts "
                             "WHERE actor=? AND revision=? AND attempt=? AND request=?",
                             (identity, revision, attempt, request)).fetchone()
            if row is None or row[0] not in ('prepared','submitted'):
                return False
            released = row[0] == 'prepared' and unsubmitted
            failed = row[0] == 'submitted' and retryable and not completed and not tool_delivered
            if completed:
                state = 'complete'
            elif tool_delivered:
                state = 'tool_delivered'
            else:
                state = 'released' if released else 'failed' if failed else 'unknown'
            if db.execute("UPDATE receipt_recovery_attempts SET state=? "
                          "WHERE actor=? AND revision=? AND attempt=? AND state=?",
                          (state, identity, revision, attempt, row[0])).rowcount != 1:
                return False
            if released or failed:
                # 条件写入只恢复原修订；迟到终态不能覆盖下一工具组。
                db.execute("""UPDATE receipts SET state=? WHERE actor=? AND revision=? AND request=? AND state=?""",
                           (row[1] if released else 'recovery_ready', identity, revision, request,
                            'recovery_prepared' if released else 'recovered'))
            return True

    def consumed_recovery(self, key, revision):
        """读取已消费原修订的请求。@param key 原 actor。@param revision 原工具组修订。
        @return 原摘要、允许的回退上限，或空值。
        """
        with self.lock:
            row = self._connect().execute("""SELECT request,native_limit FROM consumed_receipt_recoveries
                WHERE actor=? AND revision=? AND expires>?""", (digest(key), revision, time.time())).fetchone()
        return (row[0], int(row[1]) if row[1] is not None else None) if row else None

    def new_tool(self, key, revision):
        """登记新工具已开始输出。@param key 身份。@param revision 原声明修订。@return 无。"""
        with self.lock, self._connect() as db:
            db.execute("UPDATE receipts SET state='tool_started' WHERE actor=? AND revision=? AND state='open'",
                       (digest(key), revision))

    def discard(self, key):
        """撤销已推进或已开始输出新工具的恢复依据。@param key 身份。@return 无。"""
        with self.lock, self._connect() as db:
            db.execute("DELETE FROM receipts WHERE actor=?", (digest(key),))
            db.execute("DELETE FROM native_receipt_inputs WHERE actor=?", (digest(key),))
            db.execute("DELETE FROM cc_receipt_fork_scopes WHERE actor=?", (digest(key),))
            db.execute("DELETE FROM parked_receipts WHERE actor=?", (digest(key),))
            db.execute("DELETE FROM interrupted_tool_receipts WHERE actor=?", (digest(key),))

    def close(self):
        """释放本地连接。@return 无。"""
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None
