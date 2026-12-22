"""题库、任务批次、抓取与运行记录 `/api/tasks*`、`/api/runs*` 路由模块。"""
from __future__ import annotations

from account_runtime import RuntimeBusy
from capture_artifacts import capture_summary
from cluster_store import NodeRemoved
from continue_pty import open_continue_pty
from fastapi import HTTPException
from fastapi import WebSocket
from fastapi import WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.responses import PlainTextResponse
from fastapi.responses import StreamingResponse
from pathlib import Path
from project_iteration import PROJECT_RUN_KINDS
from project_library import safe_relative
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import StrictStr
from pydantic import ValidationError
from run_artifacts import list_workspace_files
from run_usage import run_usage
from sse_starlette.sse import EventSourceResponse
from starlette.websockets import WebSocketState
from stat import S_ISREG
from topic_library import decode_followup_timing
from topic_library import decode_followups
from topic_library import encode_followups
from typing import Optional
import asyncio
import base64
import hashlib
import hmac
import json
import os
import random
import secrets
import sqlite3
import threading
import uuid
from main_prompts_and_quota import CapturePermissionMode
from main_prompts_and_quota import TopicPromptMode
from fastapi import FastAPI
from main_runtime_bridge import main_module as _m


# ---------- topics ----------
class TopicIn(BaseModel):
    """创建或更新题目，缺省补充字段保留旧客户端语义。

    :param no: 稳定题号。
    :param title: 题目标题。
    :param description: 初始需求。
    :param category: 分类。
    :param enabled: 是否可用于新任务。
    :param followups: 可选的零至两条英文业务补充，None 表示不修改。
    """

    no: int
    title: str
    description: str = ""
    category: str = ""
    enabled: bool = True
    followups: Optional[list[StrictStr]] = None


def list_topics():
    """列出未删除 topic。"""
    return _m().list_topic_rows()


def create_topic(body: TopicIn):
    """新增一个 topic，持久化到 SQLite。"""
    try:
        followups_json = encode_followups(body.followups) if body.followups is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO topics(no, title, description, category, enabled, followups_json) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        body.no,
                        body.title.strip(),
                        body.description.strip(),
                        body.category.strip(),
                        int(body.enabled),
                        followups_json or "[]",
                    ),
                )
                return {"id": cur.lastrowid}
        except sqlite3.IntegrityError as e:
            raise HTTPException(400, f"topic exists: {e}")
        finally:
            conn.close()


def update_topic(topic_id: int, body: TopicIn):
    """更新 topic 基本信息。"""
    try:
        followups_json = encode_followups(body.followups) if body.followups is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE topics SET no=?, title=?, description=?, category=?, enabled=?, "
                    "followups_json=COALESCE(?,followups_json), "
                    "updated_at=julianday('now') WHERE id=? AND deleted_at IS NULL",
                    (
                        body.no,
                        body.title.strip(),
                        body.description.strip(),
                        body.category.strip(),
                        int(body.enabled),
                        followups_json,
                        topic_id,
                    ),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "topic not found")
        finally:
            conn.close()
    return {"ok": True}


def delete_topic(topic_id: int):
    """软删除 topic，保留历史 task/run 引用。"""
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE topics SET deleted_at=?, enabled=0, updated_at=julianday('now') "
                    "WHERE id=? AND deleted_at IS NULL",
                    (_m().time.time(), topic_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "topic not found")
        finally:
            conn.close()
    return {"ok": True}


class TaskIn(BaseModel):
    """
    创建单个 topic 任务的请求体。

    :param topic_no: topic 编号
    :param account_id: 执行账号 ID
    :param prompt: 可选完整 prompt 覆盖
    :param prompt_mode: 默认 prompt 的表达模式
    :param timeout_sec: 单次运行超时秒数
    :param repeat_n: 运行次数
    """

    topic_no: int
    account_id: int
    prompt: Optional[str] = None
    prompt_mode: TopicPromptMode = "natural"
    timeout_sec: int = 1800
    repeat_n: int = 1


class BatchIn(BaseModel):
    """
    按账号批量调度 topic 的请求体。

    :param account_id: 执行账号 ID
    :param topic_ids: 需要运行的 topic ID 列表
    :param prompt: 可选批次统一 prompt 覆盖
    :param prompt_mode: 默认 prompt 的表达模式
    :param concurrency: 批次并发数
    :param interval_min_sec: 相邻投放的最小间隔秒数
    :param interval_max_sec: 相邻投放的最大间隔秒数
    :param timeout_sec: 单项运行超时秒数
    """

    account_id: int
    topic_ids: list[int]
    prompt: Optional[str] = None
    prompt_mode: TopicPromptMode = "natural"
    concurrency: int = 2
    interval_min_sec: int = 0
    interval_max_sec: int = 0
    timeout_sec: int = 1800


class CaptureRunIn(BaseModel):
    """
    启动单次完整 HTTP 抓包 run 的请求体。

    :param account_id: 账号 ID
    :param topic_id: topic ID
    :param prompt: 可选 prompt 覆盖
    :param prompt_mode: 默认 prompt 的表达模式
    :param timeout_sec: 本次 run 超时时间
    :param model_override: 本次抓包 run 的 Claude Code `--model` 覆盖
    :param effort_level: 本次抓包 run 的思考预算；空值回退 `.env`
    :param claude_code_version: 本次精确版本；空值继承账号及全局配置
    :param permission_mode: 本次抓包 run 的 Claude Code 权限模式
    """

    model_config = ConfigDict(protected_namespaces=())

    account_id: int
    topic_id: int
    prompt: Optional[str] = None
    prompt_mode: TopicPromptMode = "canonical"
    timeout_sec: int = 1800
    model_override: Optional[str] = None
    effort_level: Optional[str] = None
    claude_code_version: Optional[StrictStr] = None
    permission_mode: CapturePermissionMode = "bypassPermissions"


def create_task(body: TaskIn):
    """
    创建单个 topic 任务定义并返回任务 ID。

    :param body: 单任务创建参数
    :return: 包含新任务 ID 的响应字典
    """
    conn = _m().get_db()
    try:
        topic_row = conn.execute(
            "SELECT * FROM topics WHERE no=? AND deleted_at IS NULL",
            (body.topic_no,),
        ).fetchone()
        if not topic_row:
            raise HTTPException(404, f"topic {body.topic_no} not found")
        topic = dict(topic_row)
        recent_fingerprints = (
            _m()._load_recent_topic_prompt_fingerprints(conn)
            if _m()._should_load_topic_prompt_history(body.prompt, body.prompt_mode)
            else None
        )
    finally:
        conn.close()
    prompt = _m()._resolve_topic_prompt(
        topic,
        body.prompt,
        body.prompt_mode,
        recent_fingerprints,
    )
    candidates = _m()._topic_followup_candidates(topic, body.prompt, body.prompt_mode)
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                account_row = _m()._get_available_account(conn, body.account_id)
                if not account_row:
                    raise HTTPException(404, "account not found or disabled")
                cur = conn.execute(
                    "INSERT INTO tasks(topic_no, title, prompt, account_id, topic_id, timeout_sec, repeat_n, followup_candidates_json) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        body.topic_no,
                        topic["title"],
                        prompt,
                        body.account_id,
                        topic["id"],
                        body.timeout_sec,
                        body.repeat_n,
                        candidates,
                    ),
                )
                return {"id": cur.lastrowid}
        finally:
            conn.close()


def list_tasks():
    conn = _m().get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE deleted_at IS NULL ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_task(tid: int):
    """软删除旧 task 定义，历史 runs 保留。"""
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE tasks SET deleted_at=?, status='deleted' WHERE id=? AND deleted_at IS NULL",
                    (_m().time.time(), tid),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "task not found")
        finally:
            conn.close()
    return {"ok": True}


def create_task_batch(body: BatchIn):
    """
    创建账号维度 topic 批次，并启动后台随机间隔调度。

    :param body: 批次创建参数
    :return: 包含新批次 ID 的响应字典
    """
    if not _m().scheduler:
        raise HTTPException(500, "scheduler not ready")
    topic_ids = [int(tid) for tid in body.topic_ids if int(tid) > 0]
    if not topic_ids:
        raise HTTPException(400, "topic_ids required")
    concurrency = max(1, min(2, int(body.concurrency or 2)))
    if "concurrency" not in body.model_fields_set:
        concurrency = min(concurrency, _m().PER_ACCOUNT_CONCURRENCY)
    elif concurrency > _m().PER_ACCOUNT_CONCURRENCY:
        raise HTTPException(400, "并发超过账号 CLI 上限 " + str(_m().PER_ACCOUNT_CONCURRENCY))
    interval_min = max(0, int(body.interval_min_sec or 0))
    interval_max = max(0, int(body.interval_max_sec or 0))
    if interval_max < interval_min:
        raise HTTPException(400, "interval_max_sec must be >= interval_min_sec")
    conn = _m().get_db()
    try:
        account = _m()._get_available_account(conn, body.account_id)
        if not account:
            raise HTTPException(404, "account not found or disabled")
        placeholders = ",".join("?" for _ in topic_ids)
        topics = conn.execute(
            f"SELECT * FROM topics WHERE id IN ({placeholders}) AND deleted_at IS NULL",
            topic_ids,
        ).fetchall()
        if len(topics) != len(set(topic_ids)):
            raise HTTPException(404, "one or more topics not found")
        topics = [dict(topic) for topic in topics]
        recent_fingerprints = (
            _m()._load_recent_topic_prompt_fingerprints(conn)
            if _m()._should_load_topic_prompt_history(body.prompt, body.prompt_mode)
            else None
        )
    finally:
        conn.close()
    # 相似度计算是纯 CPU 工作，提前在写锁外完成，避免阻塞其他任务落库。
    random.shuffle(topics)
    prepared_items: list[tuple[dict, str, str]] = []
    for topic in topics:
        prompt = _m()._resolve_topic_prompt(
            topic,
            body.prompt,
            body.prompt_mode,
            recent_fingerprints,
        )
        prepared_items.append((topic, prompt, _m()._topic_followup_candidates(topic, body.prompt, body.prompt_mode)))
        if recent_fingerprints is not None:
            recent_fingerprints.append(_m()._topic_prompt_fingerprint(prompt, topic))
    name = f"batch acc#{body.account_id} · {len(topic_ids)} topics"
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                account_row = _m()._get_available_account(conn, body.account_id)
                if not account_row:
                    raise HTTPException(404, "account not found or disabled")
                cur = conn.execute(
                    "INSERT INTO task_batches(account_id, name, concurrency, interval_min_sec, "
                    "interval_max_sec, timeout_sec) VALUES(?,?,?,?,?,?)",
                    (
                        body.account_id,
                        name,
                        concurrency,
                        interval_min,
                        interval_max,
                        max(60, int(body.timeout_sec or 1800)),
                    ),
                )
                batch_id = int(cur.lastrowid)
                # prepared_items 的随机顺序由 item id 固化，便于运行追踪和恢复。
                for topic, prompt, candidates in prepared_items:
                    conn.execute(
                        "INSERT INTO task_batch_items(batch_id, topic_id, prompt, followup_candidates_json) VALUES(?,?,?,?)",
                        (batch_id, topic["id"], prompt, candidates),
                    )
        finally:
            conn.close()
    _m().scheduler.submit_batch(batch_id)
    return {"id": batch_id}


def list_task_batches():
    """列出未删除批次及其 item 统计。"""
    conn = _m().get_db()
    try:
        rows = conn.execute(
            "SELECT b.*, "
            "(SELECT COUNT(*) FROM task_batch_items i WHERE i.batch_id=b.id) AS item_count, "
            "(SELECT COUNT(*) FROM task_batch_items i WHERE i.batch_id=b.id AND i.status IN ('success','failed','timeout','auth_failed')) AS done_count "
            "FROM task_batches b WHERE b.deleted_at IS NULL ORDER BY b.id DESC"
        ).fetchall()
        items = [dict(r) for r in rows]
        for item in items:
            item["account_concurrency_limit"] = min(2, _m().PER_ACCOUNT_CONCURRENCY)
            item["effective_concurrency"] = min(int(item["concurrency"] or 2), item["account_concurrency_limit"])
            account = conn.execute("SELECT * FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
            item["passive_quota"] = _m()._public_quota(dict(account)) if account else {}
            item["run_window"] = _m()._account_run_window(dict(account)) if account else {}
            item["quota_policy"] = _m()._public_quota_policy(dict(account)) if account else {}
        return items
    finally:
        conn.close()


def delete_task_batch(batch_id: int):
    """软删除批次；已产生的 run 和磁盘产物保留。"""
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE task_batches SET deleted_at=?, status='deleted', "
                    "updated_at=julianday('now') WHERE id=? AND deleted_at IS NULL",
                    (_m().time.time(), batch_id),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "batch not found")
        finally:
            conn.close()
    return {"ok": True}


def pause_task_batch(batch_id: int):
    """暂停批次调度，并停止已生成的 queued/running runs 以便后续重新投放。"""
    if not _m().runner:
        raise HTTPException(500, "runner not ready")
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT id, status FROM task_batches WHERE id=? AND deleted_at IS NULL",
                    (batch_id,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "batch not found")
                if row["status"] in ("done", "deleted"):
                    return {"ok": True, "paused_runs": 0}
                if row["status"] == "paused":
                    return {"ok": True, "paused_runs": 0}
                conn.execute(
                    "UPDATE task_batches SET status='paused', next_launch_at=NULL, "
                    "updated_at=julianday('now') WHERE id=?",
                    (batch_id,),
                )
                conn.execute(
                    "UPDATE task_batch_items SET status='paused', updated_at=julianday('now') "
                    "WHERE batch_id=? AND status IN ('queued','running','quota_wait') AND run_id IS NOT NULL",
                    (batch_id,),
                )
        finally:
            conn.close()
    conn = _m().get_db()
    try:
        runs = conn.execute(
            "SELECT * FROM runs WHERE batch_id=? AND deleted_at IS NULL "
            "AND status IN ('queued','running','quota_wait')",
            (batch_id,),
        ).fetchall()
        run_rows = [dict(r) for r in runs]
    finally:
        conn.close()
    now = _m().time.time()
    for run in run_rows:
        _m().runner.persist_worker_profile(run.get("worker_container"))
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute(
                        "UPDATE runs SET status='stopping', stop_requested_at=? WHERE id=? "
                        "AND status IN ('queued','running','quota_wait')",
                        (now, run["id"]),
                    )
            finally:
                conn.close()
        _m().runner.cleanup(run.get("sidecar_container"), run.get("worker_container"))
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT status FROM runs WHERE id=?",
                        (run["id"],),
                    ).fetchone()
                    if row and row["status"] == "stopping":
                        conn.execute(
                            "UPDATE runs SET status='stopped', ended_at=? WHERE id=?",
                            (_m().time.time(), run["id"]),
                        )
                    conn.execute(
                        "UPDATE task_batch_items SET status='paused', updated_at=julianday('now') "
                        "WHERE run_id=?",
                        (run["id"],),
                    )
            finally:
                conn.close()
    return {"ok": True, "paused_runs": len(run_rows)}


def resume_task_batch(batch_id: int):
    """继续已暂停的批次，把暂停项重新排队并启动后台调度。"""
    if not _m().scheduler:
        raise HTTPException(500, "scheduler not ready")
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT id, status, account_id FROM task_batches WHERE id=? AND deleted_at IS NULL",
                    (batch_id,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "batch not found")
                if row["status"] in ("done", "deleted"):
                    return {"ok": True, "resumed": False}
                if not _m()._get_available_account(conn, int(row["account_id"])):
                    raise HTTPException(404, "account not found or disabled")
                conn.execute(
                    "UPDATE task_batch_items SET task_id=NULL, run_id=NULL, status='pending', "
                    "updated_at=julianday('now') "
                    "WHERE batch_id=? AND status IN ('paused','stopped')",
                    (batch_id,),
                )
                conn.execute(
                    "UPDATE task_batches SET status='active', next_launch_at=NULL, "
                    "updated_at=julianday('now') WHERE id=?",
                    (batch_id,),
                )
        finally:
            conn.close()
    _m().scheduler.submit_batch(batch_id)
    return {"ok": True, "resumed": True}


# ---------- captures ----------
def start_capture_run(body: CaptureRunIn):
    """
    选择一个账号和 topic，启动完整 HTTP 抓包分析 run。

    :param body: 抓包 run 创建参数
    :return: run id、task id、抓包模式、权限模式和运行身份快照
    """
    if not _m().scheduler:
        raise HTTPException(500, "scheduler not ready")
    timeout_sec = max(60, int(body.timeout_sec or 1800))
    model_override = _m().normalize_claude_model_override(body.model_override)
    permission_mode = _m()._resolve_capture_permission_mode(body.permission_mode)
    try:
        claude_effort_level = _m()._resolve_run_claude_effort_level(body.effort_level)
    except ValueError as e:
        raise HTTPException(400, str(e))
    conn = _m().get_db()
    try:
        account_row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL",
            (body.account_id,),
        ).fetchone()
        if not account_row:
            raise HTTPException(404, "account not found or disabled")
        topic_row = conn.execute(
            "SELECT * FROM topics WHERE id=? AND deleted_at IS NULL",
            (body.topic_id,),
        ).fetchone()
        if not topic_row:
            raise HTTPException(404, "topic not found")
        account = dict(account_row)
        try:
            claude_code_version, version_source = _m()._resolve_account_cli_version(account, body.claude_code_version)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        topic = dict(topic_row)
        recent_fingerprints = (
            _m()._load_recent_topic_prompt_fingerprints(conn)
            if _m()._should_load_topic_prompt_history(body.prompt, body.prompt_mode)
            else None
        )
    finally:
        conn.close()

    prompt = _m()._resolve_topic_prompt(
        topic,
        body.prompt,
        body.prompt_mode,
        recent_fingerprints,
    )
    run_id = uuid.uuid4().hex[:12]
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO tasks(topic_no, title, prompt, account_id, topic_id, "
                    "timeout_sec, repeat_n) VALUES(?,?,?,?,?,?,?)",
                    (
                        topic["no"],
                        f"[capture] {topic['title']}",
                        prompt,
                        account["id"],
                        topic["id"],
                        timeout_sec,
                        1,
                    ),
                )
                task_id = int(cur.lastrowid)
                flows_path = _m().FLOWS_DIR / account["name"] / str(task_id) / run_id
                conn.execute(
                    "INSERT INTO runs(id, task_id, account_id, topic_id, status, "
                    "run_kind, capture_mode, capture_summary_path, capture_model_override, "
                    "capture_permission_mode, claude_code_version, claude_code_version_source, claude_effort_level) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        task_id,
                        account["id"],
                        topic["id"],
                        "queued",
                        "capture",
                        "full_http",
                        str(flows_path / "capture_index.json"),
                        model_override,
                        permission_mode,
                        claude_code_version,
                        version_source,
                        claude_effort_level,
                    ),
                )
        finally:
            conn.close()

    task = {
        "id": task_id,
        "prompt": prompt,
        "timeout_sec": timeout_sec,
        "topic_id": topic["id"],
        "capture_full_http": True,
        "capture_mode": "full_http",
        "model_override": model_override,
        "capture_permission_mode": permission_mode,
        "claude_code_version": claude_code_version,
        "claude_code_version_source": version_source,
        "claude_effort_level": claude_effort_level,
    }
    _m().scheduler.submit(run_id, account, task)
    return {
        "run_id": run_id,
        "task_id": task_id,
        "capture_mode": "full_http",
        "model_override": model_override,
        "permission_mode": permission_mode,
        "claude_code_version": claude_code_version,
        "claude_code_version_source": version_source,
        "claude_effort_level": claude_effort_level,
    }



# ---------- runs ----------
def run_task(tid: int):
    """
    按任务配置创建并调度一个或多个新 run。

    :param tid: tasks.id
    :return: 新建 run id 列表
    """
    conn = _m().get_db()
    try:
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND deleted_at IS NULL",
            (tid,),
        ).fetchone()
        if not task_row:
            raise HTTPException(404, "task not found")
        task = dict(task_row)
        if (conn.execute("SELECT a.id FROM project_step_attempts a JOIN runs r ON r.id=a.run_id WHERE r.task_id=?", (tid,)).fetchone()
                or conn.execute('SELECT e.id FROM project_task_executions e JOIN runs r ON r.id=e.run_id WHERE r.task_id=?',(tid,)).fetchone()):
            raise HTTPException(409, "项目迭代任务请通过项目批次推进，不能单独再次运行")
        account_row = _m()._get_available_account(conn, int(task["account_id"]))
        if not account_row:
            raise HTTPException(404, "account not found or disabled")
        account = dict(account_row)
    finally:
        conn.close()

    run_ids: list[str] = []
    for _ in range(int(task.get("repeat_n", 1))):
        rid = uuid.uuid4().hex[:12]
        plan = encode_followups(_m().sample_followups(decode_followups(task.get("followup_candidates_json"))))
        timing = _m().sample_followup_timing(decode_followups(plan), task["timeout_sec"], _m().TIMEOUT_WRAPUP_SEC)
        claude_code_version, version_source = _m()._resolve_account_cli_version(account)
        claude_effort_level = _m().effective_runtime_effort()
        with _m()._db_lock:
            conn = _m().get_db()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO runs(id, task_id, account_id, batch_id, topic_id, status, "
                        "claude_code_version, claude_code_version_source, claude_effort_level, followup_plan_json, followup_timing_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            rid,
                            tid,
                            account["id"],
                            task.get("batch_id"),
                            task.get("topic_id"),
                            "queued",
                            claude_code_version,
                            version_source,
                            claude_effort_level,
                            plan,
                            timing,
                        ),
                    )
            finally:
                conn.close()
        if not _m().scheduler:
            raise HTTPException(500, "scheduler not ready")
        run_task_payload = dict(task)
        run_task_payload["claude_code_version"] = claude_code_version
        run_task_payload["claude_effort_level"] = claude_effort_level
        run_task_payload["followup_plan_json"] = plan
        run_task_payload["followup_timing_json"] = timing
        _m().scheduler.submit(rid, account, run_task_payload)
        run_ids.append(rid)
    return {"run_ids": run_ids}



def runtime_summary() -> dict:
    """读取导航使用的有界聚合摘要。

    :return: 当前排队、执行、停止中及额度等待的运行总数。
    """
    conn = _m().get_db()
    try:
        active = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE deleted_at IS NULL "
            "AND status IN ('queued','running','stopping','quota_wait')"
        ).fetchone()[0]
        return {"active_runs": active}
    finally:
        conn.close()


def list_runs(limit: int = 200):
    """读取运行列表，并明确标记旧 Projects 的只读记录。

    :param limit: 最多返回的运行数量。
    :return: 运行与账号门禁的公开摘要。
    """
    conn = _m().get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM runs WHERE deleted_at IS NULL "
            "ORDER BY (started_at IS NULL), started_at DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        items = [dict(r) for r in rows]
        for item in items:
            if _m().PROJECTS_AGENT_ENABLED and item['run_kind'] in PROJECT_RUN_KINDS:
                item['read_only'] = True
            account = conn.execute("SELECT * FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
            item["passive_quota"] = _m()._public_quota(dict(account)) if account else {}
            item["run_window"] = _m()._account_run_window(dict(account)) if account else {}
            item["quota_policy"] = _m()._public_quota_policy(dict(account), "warmup" if item["run_kind"] == "warmup" else "normal") if account else {}
        return items
    finally:
        conn.close()


def _public_followup_progress(run: dict) -> dict:
    """返回冻结消息与受限阶段摘要，不从文件读取任意正文或凭据。

    :param run: 当前运行的数据库快照。
    :return: 计划次数、正文、已完成数及可核对状态。
    """
    try:
        messages = decode_followups(run.get("followup_plan_json"))
        timing = decode_followup_timing(run.get("followup_timing_json"), len(messages))
    except ValueError:
        return {"planned": None, "completed": None, "phase": "invalid", "messages": []}
    result = {"planned": len(messages), "completed": 0 if not messages else None,
        "phase": "single" if not messages else "not_started", "messages": messages}
    if timing is not None:
        result.update(mode="timed", offsets_sec=timing["offsets_sec"], started_at=None,
            delivered=0, consumed=0, items=["scheduled"] * len(messages))
    if not messages:
        return result
    descriptor = None
    try:
        if _m().cluster_runner and _m().cluster_runner.for_run(run['id']) is not None:
            raw_state = _m().cluster_runner.artifact(run['id'], 'followups.json')
            if raw_state is None:
                raise FileNotFoundError('原节点阶段文件尚未生成')
            state = json.loads(raw_state)
        else:
            path = _m().account_runtime.run_artifact_path(run["id"], "followups.json") if _m().account_runtime else (
                _m().WORKSPACES_DIR / run["id"] / ".bench-followups.json")
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536 or info.st_mode & 0o077:
                raise ValueError("阶段文件无效")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                state = json.loads(stream.read(65537))
        raw = json.dumps({"run_id": run["id"], "followups": messages}, ensure_ascii=False,
            sort_keys=True, separators=(",", ":")).encode()
        if timing is not None:
            timing_raw = json.dumps(timing, sort_keys=True, separators=(",", ":")).encode()
            items = state.get("items") if isinstance(state, dict) else None
            if not isinstance(state, dict) or type(state.get("schema")) is not int or state["schema"] != 2 \
                    or state.get("run_id") != run["id"] or state.get("plan_digest") != hashlib.sha256(raw).hexdigest() \
                    or state.get("timing_digest") != hashlib.sha256(timing_raw).hexdigest() \
                    or state.get("phase") not in ("awaiting", "pending", "complete") \
                    or type(state.get("completed_stages")) is not int \
                    or not 0 <= state["completed_stages"] <= len(messages) + 1 \
                    or not isinstance(items, list) or len(items) != len(messages):
                raise ValueError("定时阶段归属无效")
            statuses = []
            for item in items:
                status = item.get("status") if isinstance(item, dict) else None
                if status not in ("scheduled", "pending", "queued", "consumed", "completed") \
                        or any(not isinstance(item.get(key), str) or not item[key].strip()
                            for key, required in (("queue_entry", status == "queued"),
                                ("input_entry", status in ("consumed", "completed")),
                                ("reply_entry", status == "completed")) if required):
                    raise ValueError("定时阶段计数无效")
                statuses.append(status)
            started = state.get("started_at")
            if started is not None and (type(started) not in (int, float) or not 0 < started < float("inf")) \
                    or started is None and any(x != "scheduled" for x in statuses) \
                    or state["phase"] == "complete" and (any(x != "completed" for x in statuses)
                        or state["completed_stages"] != len(messages) + 1):
                raise ValueError("定时时钟或完成状态无效")
            result.update(completed=statuses.count("completed"),
                delivered=sum(x in ("queued", "consumed", "completed") for x in statuses),
                consumed=sum(x in ("consumed", "completed") for x in statuses),
                items=statuses, started_at=started, phase=state["phase"])
            return result
        count = state.get("completed_stages") if isinstance(state, dict) else None
        if not isinstance(state, dict) or type(state.get("schema")) is not int or state["schema"] != 1 \
                or state.get("run_id") != run["id"] or state.get("plan_digest") != hashlib.sha256(raw).hexdigest() \
                or type(count) is not int or not 0 <= count <= len(messages) + 1 \
                or state.get("phase") not in ("awaiting", "pending", "complete") \
                or (state["phase"] == "complete") != (count == len(messages) + 1):
            raise ValueError("阶段归属或进度无效")
        result.update(completed=max(0, count - 1), phase=state["phase"], stage=count)
    except (FileNotFoundError, NodeRemoved):
        if run.get("status") not in ("queued",):
            result["phase"] = "unknown"
    except (OSError, ValueError, TypeError):
        result["phase"] = "invalid"
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if timing is not None and result["phase"] in ("unknown", "invalid"):
        # 缺失和损坏都没有可用的执行证据，不能把默认零值伪装成确定的进度。
        result.update(completed=None, delivered=None, consumed=None, items=["unknown"] * len(messages))
    return result


def _public_run_node(rid: str) -> dict | None:
    """从原执行账本投影本次运行的冻结位置。

    :param rid: 原运行ID。
    :return: 公开节点及环境定位；未登记执行位置时为None。
    """
    original = _m().cluster_runner.for_run(rid) if _m().cluster_runner else None
    if original is None:
        return None
    scope = original['record']['scope']
    node = _m().cluster_runner.sessions.service.store.history_identity(original['node_id'])
    return {'id': original['node_id'], 'key': scope['node_key'], 'name': node['name'],
        'environment_id': scope['environment_id'], 'assignment_revision': scope['assignment_revision'],
        'generation': scope['generation']}


def get_run(rid: str):
    """读取一条运行的原始记录与公开进度。

    :param rid: 运行 ID。
    :return: 详情及旧项目记录的只读标记。
    """
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND deleted_at IS NULL",
            (rid,),
        ).fetchone()
        if not row:
            raise HTTPException(404)
        result = dict(row)
        if _m().PROJECTS_AGENT_ENABLED and result['run_kind'] in PROJECT_RUN_KINDS:
            result['read_only'] = True
        task = conn.execute("SELECT prompt FROM tasks WHERE id=?", (result["task_id"],)).fetchone()
        result["prompt"] = task["prompt"] if task else None
        result["execution_node"] = _m()._public_run_node(rid)
        result["followups"] = _m()._public_followup_progress(result)
        account = conn.execute("SELECT * FROM accounts WHERE id=?", (result["account_id"],)).fetchone()
        result["passive_quota"] = _m()._public_quota(dict(account)) if account else {}
        result["run_window"] = _m()._account_run_window(dict(account)) if account else {}
        result["quota_policy"] = _m()._public_quota_policy(dict(account), "warmup" if result["run_kind"] == "warmup" else "normal") if account else {}
        return result
    finally:
        conn.close()


def get_transcript(rid: str, tail_bytes: Optional[int] = None):
    """
    返回 run workspace 中当前可读的 transcript 文本。

    :param rid: runs.id
    :param tail_bytes: 可选的尾部读取字节上限，1024～1048576；省略沿用完整文件响应
    :return: 当前运行 transcript 文本响应
    """
    _m()._require_visible_run(rid)
    if _m().cluster_runner:
        remote = _m().cluster_runner.for_run(rid)
        if remote is not None:
            if tail_bytes is not None and not 1024 <= tail_bytes <= 1048576:
                raise HTTPException(400, '日志读取范围无效')
            try:
                chunk = _m().cluster_runner.artifact_chunk(remote, 'transcript.log')
            except NodeRemoved as error:
                raise HTTPException(410, str(error)) from None
            if chunk.file_identity is None:
                raise HTTPException(404, 'transcript not yet available')
            if tail_bytes is None:
                return StreamingResponse(_m().cluster_runner.iter_artifact(remote, 'transcript.log', first=chunk), media_type='text/plain')
            offset = max(0, chunk.size - tail_bytes)
            content = b''.join(_m().cluster_runner.iter_artifact(remote, 'transcript.log', first=chunk, offset=offset))
            if offset and b'\n' in content:
                content = content.split(b'\n', 1)[1]
            return PlainTextResponse(content.decode(errors='replace'), headers={'X-Log-Truncated': str(offset > 0).lower()})
    p = _m().account_runtime.run_artifact_path(rid, "transcript.log") if _m().account_runtime else (
        _m().WORKSPACES_DIR / rid / ".bench-transcript.log"
    )
    if not p.exists():
        raise HTTPException(404, "transcript not yet available")
    if tail_bytes is not None:
        if not 1024 <= tail_bytes <= 1048576:
            raise HTTPException(400, "日志读取范围无效")
        # 轮询仅读取有界尾部，避免长时间任务重复下载完整日志。
        with p.open("rb") as source:
            source.seek(0, os.SEEK_END)
            offset = max(0, source.tell() - tail_bytes)
            source.seek(offset)
            data = source.read(tail_bytes)
        if offset and b"\n" in data:
            data = data.split(b"\n", 1)[1]
        return PlainTextResponse(data.decode("utf-8", errors="replace"), headers={"X-Log-Truncated": str(offset > 0).lower()})
    return FileResponse(p, media_type="text/plain")


def list_workspace(rid: str):
    """
    列出 run workspace 中的产物文件树。

    :param rid: runs.id
    :return: 文件/目录条目列表
    """
    _m()._require_visible_run(rid)
    connection = _m().get_db()
    try:
        visible_run = dict(connection.execute("SELECT run_kind FROM runs WHERE id=?", (rid,)).fetchone())
    finally:
        connection.close()
    if visible_run["run_kind"] in PROJECT_RUN_KINDS:
        if not _m().project_iterations:
            raise HTTPException(503, "项目历史成果读取器未就绪")
        context = _m().project_iterations.run_context(rid)
        if context and context.get('scenario_execution'):
            job = _m().project_iterations._one('SELECT j.id FROM project_evaluation_jobs j JOIN project_execution_sources x ON x.id=j.source_id '
                'JOIN project_task_executions e ON e.id=x.execution_id WHERE e.run_id=? ORDER BY j.id DESC LIMIT 1',(rid,))
            artifact = _m().project_iterations.scenarios.artifacts(context['id'],context['scenario_task_id'],job['id']) if job else {'files':[]}
        else:
            artifact = _m().project_iterations.artifacts(context["attempt_id"]) if context else {"files": []}
        return [{"path": item["path"], "size": item["size"], "type": "file"} for item in artifact["files"]]
    try:
        if _m().cluster_runner and _m().cluster_runner.for_run(rid) is not None:
            return _m().cluster_runner.files(rid)
        base = _m().account_runtime.run_workspace_path(rid) if _m().account_runtime else _m().WORKSPACES_DIR / rid
        return list_workspace_files(base)
    except NodeRemoved as error:
        raise HTTPException(410, str(error)) from None
    except FileNotFoundError:
        raise HTTPException(404, "运行产物目录尚未提供") from None
    except (OSError, ValueError, RuntimeBusy):
        raise HTTPException(409, "运行产物目录暂时不可读取或超过读取上限") from None


def preview_run_file(rid: str, path: str) -> dict:
    """预览运行产物，工程记录始终读取该轮冻结版本。

    :param rid: 已存在且可见的运行标识。
    :param path: 文件列表内的相对路径。
    :return: 有界文本及截断状态。
    """
    _m()._require_visible_run(rid)
    connection = _m().get_db()
    try:
        row = connection.execute("SELECT run_kind FROM runs WHERE id=?", (rid,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise HTTPException(404, "运行记录不存在")
    try:
        relative = safe_relative(path)
        if row["run_kind"] in PROJECT_RUN_KINDS:
            if not _m().project_iterations:
                raise HTTPException(503, "项目历史成果读取器未就绪")
            context = _m().project_iterations.run_context(rid)
            if not context:
                raise HTTPException(404, "运行的冻结产物尚未提供")
            if context.get('scenario_execution'):
                job = _m().project_iterations._one('SELECT j.id FROM project_evaluation_jobs j JOIN project_execution_sources x ON x.id=j.source_id '
                    'JOIN project_task_executions e ON e.id=x.execution_id WHERE e.run_id=? ORDER BY j.id DESC LIMIT 1', (rid,))
                if not job:
                    raise HTTPException(404, "运行的冻结产物尚未提供")
                return _m().project_iterations.scenarios.artifact_file(context['id'], context['scenario_task_id'], relative, job['id'])
            return _m().project_iterations.artifact_file(context['attempt_id'], relative)
        if _m().cluster_runner and _m().cluster_runner.for_run(rid) is not None:
            try:
                return _m().cluster_runner.file(rid, relative)
            except NodeRemoved as error:
                raise HTTPException(410, str(error)) from None
            except FileNotFoundError:
                raise HTTPException(404, "原节点产物文件已移除或尚未提供") from None
            except (OSError, ValueError, RuntimeBusy):
                raise HTTPException(503, "原节点产物文件读取失败，请稍后查询") from None
        workspace = _m().account_runtime.run_workspace_path(rid) if _m().account_runtime else _m().WORKSPACES_DIR / rid
        return _m().read_workspace_file(workspace.parent, workspace.name, relative)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except OSError:
        raise HTTPException(404, "产物文件已移除或暂时不可读取") from None


def get_stats(rid: str):
    """
    聚合 run 的 token、请求数和采集可用性。

    :param rid: runs.id
    :return: token / request 聚合结果及 available / usage_available 状态
    """
    _m()._require_visible_run(rid)
    if _m().cluster_runner and _m().cluster_runner.for_run(rid) is not None:
        try:
            return _m().cluster_runner.stats(rid)
        except NodeRemoved as error:
            raise HTTPException(410, str(error)) from None
        except (OSError, ValueError, RuntimeBusy):
            raise HTTPException(503, "原节点用量统计读取失败，请稍后查询") from None
    base = _m().FLOWS_DIR
    # flows 目录按 account/task/run 分层，扫描所有匹配
    matches = list(base.rglob(f"{rid}/stats.jsonl"))
    # 兼容入口是固定链接；按 run 目录列出分代文件，排除续聊/API，避免扫描账号 HOME。
    for directory in base.glob(f"*/*/{rid}"):
        if (directory / "stats.jsonl").is_file():
            matches.append(directory / "stats.jsonl")
        matches.extend(sorted((directory / "executions").glob("*/stats.jsonl")))
    matches = list({path.resolve(): path for path in matches}.values())
    return run_usage([path.resolve() for path in matches], lambda: _m()._aggregate_claude_session_usage(rid))


def get_capture(rid: str, path: Optional[str] = None):
    """
    返回抓包 run 的索引、文件列表或白名单文件预览。

    :param rid: runs.id
    :param path: 可选的公开清单相对路径。
    :return: 脱敏后的抓包索引与文件元信息
    """
    _m()._require_visible_run(rid)
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND deleted_at IS NULL",
            (rid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "run not found")
        run = dict(row)
    finally:
        conn.close()
    if (run.get("run_kind") or "normal") != "capture":
        raise HTTPException(404, "capture data not available for this run")

    if path is not None and not 1 <= len(path) <= 512:
        raise HTTPException(400, "抓包文件路径无效")
    if path is not None:
        try:
            safe_relative(path)
            if Path(path).name not in ('capture_index.json', 'capture-status.json', 'tls_clienthello.jsonl'):
                raise ValueError('抓包公开预览路径无效')
        except ValueError:
            raise HTTPException(404, "文件不存在或不支持公开预览") from None
    if _m().cluster_runner and (execution := _m().cluster_runner.for_run(rid)) is not None:
        try:
            summary = _m().cluster_runner.capture(rid, running=run.get('status') in ('running', 'stopping'), relative=path)
        except NodeRemoved as error:
            raise HTTPException(410, str(error)) from None
        except (OSError, ValueError, RuntimeBusy):
            raise HTTPException(503, "原节点抓包读取失败，请核对公开路径或稍后查询") from None
        if path is not None:
            return summary
        location = f"node:{execution['node_key']}/run:{rid}"
        return {**summary, 'run_id': rid, 'mode': run.get('capture_mode') or 'full_http',
            'model_override': run.get('capture_model_override'),
            'permission_mode': _m()._resolve_capture_permission_mode(run.get('capture_permission_mode')),
            'claude_code_version': run.get('claude_code_version'),
            'claude_code_version_source': run.get('claude_code_version_source'),
            'claude_effort_level': run.get('claude_effort_level'), 'flows_dir': location,
            'index_path': location + '/capture_index.json'}

    try:
        capture_dirs = _m()._resolve_capture_flows_dirs(run)
    except ValueError:
        capture_dirs = None
    flows_dir = capture_dirs[0] if capture_dirs else _m().FLOWS_DIR / "_missing" / rid
    if path is not None:
        if not 1 <= len(path) <= 512:
            raise HTTPException(400, "抓包文件路径无效")
        try:
            return _m().capture_file_preview(flows_dir, path)
        except (ValueError, OSError):
            raise HTTPException(404, "文件不存在或不支持公开预览") from None
    index_path = Path(run["capture_summary_path"]) if run.get("capture_summary_path") else flows_dir / "capture_index.json"
    summary = capture_summary(flows_dir, running=run.get("status") in ("running", "stopping"))
    return {
        **summary,
        "run_id": rid,
        "mode": run.get("capture_mode") or "full_http",
        "model_override": run.get("capture_model_override"),
        "permission_mode": _m()._resolve_capture_permission_mode(
            run.get("capture_permission_mode")
        ),
        "claude_code_version": run.get("claude_code_version"),
        "claude_code_version_source": run.get("claude_code_version_source"),
        "claude_effort_level": run.get("claude_effort_level"),
        "flows_dir": str(flows_dir),
        "index_path": str(index_path),
    }


def stop_run(rid: str) -> dict:
    """停止用户指定的运行。@param rid 运行标识。@return 成功标记；初始终态仍拒绝。"""
    return _m()._request_run_stop(rid, allow_terminal=False)


def _stop_project_run(rid: str, *, recover_stopping: bool = False) -> dict:
    """按项目收口意图幂等停止。@param rid 运行标识。@param recover_stopping 是否接续原停止。@return 实际停止或原终态标记。"""
    return _m()._request_run_stop(rid, allow_terminal=True, recover_stopping=recover_stopping)


def _request_run_stop(rid: str, *, allow_terminal: bool, recover_stopping: bool = False) -> dict:
    """串行停止同一运行，防止恢复与原清理同时处理执行。

    :param rid: 原运行。
    :param allow_terminal: 是否接受已完成运行。
    :param recover_stopping: 整体停用是否接续原停止意图。
    :return: 原执行收口结果。
    """
    with _m()._run_stop_locks_lock:
        # 原清理回调可以重复停止同一运行；同线程重入后由 stopping 状态幂等收口。
        lock = _m()._run_stop_locks.setdefault(rid, threading.RLock())
    with lock:
        return _m()._request_run_stop_locked(rid, allow_terminal=allow_terminal, recover_stopping=recover_stopping)


def _reconcile_stopping_run(run: dict) -> None:
    """在整体停用中核对本机隔离现场，原维护协议继续保护 API 收尾。

    :param run: 已冻结原代次与执行 token 的运行。
    :return: None，未知停止结果继续抛错保留原意图。
    """
    token = run.get('worker_container') or run.get('sidecar_container')
    if not _m().account_runtime or not token or _m().cluster_runner and _m().cluster_runner.handles(token):
        return
    # 与环境重建共用生命周期锁，使代次核验和维护收口属于同一个现场。
    with _m().account_runtime.environment_lock(run.get('environment_id')):
        connection = _m().get_db()
        try:
            row = connection.execute('SELECT e.environment_id,e.generation,e.state,a.enabled FROM account_environments e '
                'JOIN accounts a ON a.id=e.account_id WHERE e.account_id=?', (run['account_id'],)).fetchone()
        finally:
            connection.close()
        if row is None or row['enabled']:
            raise RuntimeBusy('原运行环境或整体停用状态需要核对')
        if row['environment_id'] != run.get('environment_id') or row['generation'] != run.get('environment_generation'):
            raise RuntimeBusy('原运行环境代次已变化，请核对原停止回执')
        if row['state'] in ('reconcile', 'cli_reconcile', 'profile_reauth_reconcile'):
            # 原 cleanup 失败会撤出内存作业并隔离现场；空作业不能作为停止证明。
            _m().account_runtime.maintenance(row['environment_id'], 'reconcile')
        elif row['state'] not in ('ready', 'stopped'):
            raise RuntimeBusy('原运行环境仍待核对，请继续整体停用')


def _request_run_stop_locked(rid: str, *, allow_terminal: bool, recover_stopping: bool) -> dict:
    """按当前执行代次认领停止，长IO留在数据库锁外。

    :param rid: 运行标识。
    :param allow_terminal: 内部收口是否接受已确定终态或已认领停止。
    :param recover_stopping: 是否持有同运行停止锁接续原停止意图。
    :return: 成功标记；归属、状态或执行代次不符时拒绝。
    """
    if not _m().runner:
        raise HTTPException(500, "运行器尚未就绪")
    warmup_binding_id: Optional[int] = None
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND deleted_at IS NULL",
            (rid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "运行记录不存在")
        run = dict(row)
        if run.get("run_kind") == "warmup":
            account_row = conn.execute(
                "SELECT cc2api_account_id FROM accounts WHERE id=?",
                (run["account_id"],),
            ).fetchone()
            if account_row:
                warmup_binding_id = account_row["cc2api_account_id"]
    finally:
        conn.close()
    recovering = recover_stopping and run['status'] == 'stopping'
    if allow_terminal and (run["status"] in _m()._TERMINAL_RUN_STATUSES or run['status'] == 'stopping' and not recovering):
        return {"ok": True}
    if _m().PROJECTS_AGENT_ENABLED and run['run_kind'] in PROJECT_RUN_KINDS:
        raise HTTPException(409, '旧 Projects 执行记录为只读历史')
    if run["status"] not in ("queued", "running", "quota_wait") and not recovering:
        raise HTTPException(400, f"运行 {rid} 当前不是 queued/running 状态")
    _m().runner.persist_worker_profile(run.get("worker_container"))
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                current = conn.execute("SELECT * FROM runs WHERE id=? AND deleted_at IS NULL", (rid,)).fetchone()
                if not current:
                    raise HTTPException(404, "运行记录不存在")
                if current["status"] in _m()._TERMINAL_RUN_STATUSES or current['status'] == 'stopping' and not recovering:
                    # 另一个执行已完成或认领停止，旧快照不能把自然终态覆盖成stopped。
                    return {"ok": True}
                if current["quota_attempt"] != run["quota_attempt"]:
                    raise HTTPException(409, "运行执行代次已变化，请重试停止")
                if current["status"] not in ("queued", "running", "quota_wait") and not (recovering and current['status'] == 'stopping'):
                    raise HTTPException(400, f"运行 {rid} 当前不可停止")
                run = dict(current)
                claimed = conn.execute(
                    "UPDATE runs SET status='stopping', stop_requested_at=COALESCE(stop_requested_at,?) WHERE id=? AND quota_attempt=? "
                    "AND (status IN ('queued','running','quota_wait') OR (status='stopping' AND ?=1))",
                    (_m().time.time(), rid, run["quota_attempt"], int(recovering)),
                )
                if claimed.rowcount != 1:
                    # 数据库状态条件同时保护其他连接刚写入的终态，未认领者不执行清理。
                    latest = conn.execute("SELECT status FROM runs WHERE id=? AND deleted_at IS NULL", (rid,)).fetchone()
                    if not latest:
                        raise HTTPException(404, "运行记录不存在")
                    if latest["status"] in _m()._TERMINAL_RUN_STATUSES | {"stopping"}:
                        return {"ok": True}
                    raise HTTPException(409, "运行状态或执行代次已变化，请重试停止")
        finally:
            conn.close()
    _m().runner.cleanup(run.get("sidecar_container"), run.get("worker_container"))
    if recovering:
        _m()._reconcile_stopping_run(run)
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()
                if row and row["status"] == "stopping":
                    conn.execute(
                        "UPDATE runs SET status='stopped', ended_at=? WHERE id=? AND quota_attempt=? AND status='stopping'",
                        (_m().time.time(), rid, run["quota_attempt"]),
                    )
        finally:
            conn.close()
    if _m().warmup_scheduler:
        _m().warmup_scheduler.handle_run_terminal(rid, warmup_binding_id)
    return {"ok": True}


def delete_run(rid: str):
    """
    软删除终态 run；workspace、flow 和 transcript 保留。

    :param rid: runs.id
    :return: 删除成功标记
    """
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT status,run_kind FROM runs WHERE id=? AND deleted_at IS NULL",
                    (rid,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "运行记录不存在")
                if _m().PROJECTS_AGENT_ENABLED and row['run_kind'] in PROJECT_RUN_KINDS:
                    raise HTTPException(409, '旧 Projects 执行记录为只读历史')
                if row["status"] in ("queued", "running", "stopping", "quota_wait"):
                    raise HTTPException(409, f"运行 {rid} 仍处于 {row['status']} 状态，请先停止并收口")
                cur = conn.execute(
                    "UPDATE runs SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                    (_m().time.time(), rid),
                )
                if cur.rowcount == 0:
                    raise HTTPException(404, "运行记录不存在")
        finally:
            conn.close()
    return {"ok": True}


def continue_run_start(rid: str):
    """
    启动 run 继续对话会话，前端随后连接返回的 WebSocket。

    :param rid: runs.id
    :return: 继续会话 ID、Claude session ID 和 WebSocket 路径
    """
    if not _m().continue_manager:
        raise HTTPException(500, "继续对话管理器尚未就绪")
    conn = _m().get_db()
    try:
        run_row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND deleted_at IS NULL",
            (rid,),
        ).fetchone()
        if not run_row:
            raise HTTPException(404, "运行记录不存在")
        run = dict(run_row)
        if run["run_kind"] in PROJECT_RUN_KINDS:
            raise HTTPException(409, "项目迭代通过项目批次自动推进，首版不提供人工续聊")
        if run["status"] not in _m()._TERMINAL_RUN_STATUSES:
            raise HTTPException(400, f"运行 {rid} 尚未结束")
        account_row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND enabled=1 AND deleted_at IS NULL",
            (run["account_id"],),
        ).fetchone()
        if not account_row:
            raise HTTPException(404, "账号不存在或已停用")
        account = dict(account_row)
    finally:
        conn.close()
    try:
        _m()._ensure_run_claude_code_version(run)
        _m()._ensure_run_claude_effort_level(run)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with _m()._oauth_owner_lock(str(account["name"])):
        conn = _m().get_db()
        try:
            current_account_row = _m()._get_available_account(conn, int(account["id"]))
            if not current_account_row:
                raise HTTPException(404, "账号不存在或已停用")
            account = dict(current_account_row)
        finally:
            conn.close()
        policy = _m()._account_run_window(account)
        if not policy["allowed"]:
            raise HTTPException(409, _m()._window_message(policy))
        remote_continue = False
        try:
            remote_continue = bool(_m().cluster_continues and _m().cluster_continues.routes(account))
            session = _m().continue_manager.start(run, account)
        except ValidationError:
            raise HTTPException(409, '续聊执行配置需要核对，请查看原运行和节点状态') from None
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            if remote_continue:
                raise HTTPException(503, '所属节点续聊准备失败，请核对连接和原执行状态') from None
            raise HTTPException(500, f"启动继续对话会话失败：{e}")
    return {
        "session_id": session.sid,
        "run_id": session.run_id,
        "claude_session_id": session.session_id,
        "ws_path": f"/api/run-continue/ws/{session.sid}",
        "status": session.status,
        "quota": _m()._public_quota(account),
    }


async def continue_run_ws(websocket: WebSocket, sid: str):
    """
    按原 run 权限模式恢复 Claude 会话，并通过 PTY 双向连接浏览器 xterm。

    :param websocket: 浏览器 WebSocket 连接
    :param sid: continue 会话 ID
    :return: None
    """
    if _m().V3_ENABLED and not _m()._v3_websocket_authorized(websocket):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    if not _m().continue_manager:
        await websocket.close(code=4500)
        return
    session = _m().continue_manager.get(sid)
    if not session:
        await websocket.send_text(json.dumps(
            {"type": "error", "msg": "session not found"}))
        await websocket.close(code=4004)
        return

    api = _m().continue_manager.runner.client.api
    loop = _m().asyncio.get_running_loop()
    closed = _m().asyncio.Event()
    bridge = {"raw": None, "exec_id": None, "generation": -1}
    session.connected = True
    auth_tail = ""
    auth_refresh_task: Optional[asyncio.Task] = None

    def close_bridge() -> None:
        """断开旧 PTY，返回 None；不保留用户输入。"""
        raw = bridge["raw"]
        bridge.update(raw=None, exec_id=None, generation=-1)
        if raw is not None:
            try:
                raw.close()
            except Exception:
                pass

    def open_bridge() -> None:
        """锁内为当前代次连接原PTY；原执行范围保持冻结。:return: None。"""
        with session.guard_lock:
            if session.status != "running" or _m().continue_manager.get(sid) is not session:
                return
            if _m().cluster_continues and _m().cluster_continues.handles(session.worker_id):
                raw = _m().cluster_continues.open(session.worker_id)
                bridge.update(raw=raw, exec_id=session.worker_id, generation=session.generation)
                return
            if _m().account_runtime:
                exec_id, raw = open_continue_pty(_m().account_runtime, session.worker_id, session.session_id,
                    session.permission_mode, session.run.get('execution_model') or session.run.get('capture_model_override') or '')
                bridge.update(raw=raw, exec_id=exec_id, generation=session.generation)
                return
            command = ["sh", "-lc", "if [ -f /workspace/.claude.json ] && [ ! -f \"$HOME/.claude.json\" ]; then "
                 "cp /workspace/.claude.json \"$HOME/.claude.json\"; fi; "
                 "if [ -n \"${CLAUDE_MODEL_OVERRIDE:-}\" ]; then "
                 "claude --permission-mode \"$CLAUDE_PERMISSION_MODE\" --resume \"$CONTINUE_SESSION_ID\" --model \"$CLAUDE_MODEL_OVERRIDE\"; "
                 "else claude --permission-mode \"$CLAUDE_PERMISSION_MODE\" --resume \"$CONTINUE_SESSION_ID\"; fi"]
            environment = {"TERM": "xterm-256color", "COLUMNS": "120", "LINES": "36",
                "CONTINUE_SESSION_ID": session.session_id, "CLAUDE_PERMISSION_MODE": session.permission_mode}
            model = session.run.get("execution_model") or session.run.get("capture_model_override")
            if model:
                environment['CLAUDE_MODEL_OVERRIDE'] = model
            exec_id = api.exec_create(session.worker_id, command, stdin=True, tty=True, user=_m().WORKER_USER,
                environment=_m()._claude_exec_env(True, environment), workdir='/workspace')["Id"]
            sock = api.exec_start(exec_id, detach=False, tty=True, stream=False, socket=True, demux=False)
            raw = getattr(sock, "_sock", None) or sock
            raw.setblocking(False)
            bridge.update(raw=raw, exec_id=exec_id, generation=session.generation)

    async def recover_managed_oauth_once(generation: int) -> None:
        """仅向原代次交互执行回写 cc2api 凭据，等待和关闭时禁止重试。"""
        conn = _m().get_db()
        try:
            row = _m()._get_available_account(conn, session.account_id)
            account = dict(row) if row else None
        finally:
            conn.close()
        if not account or account.get("cc2api_account_id") is None:
            return
        try:
            if session.status != "running" or session.generation != generation:
                return
            if _m().quota_guard and _m().quota_guard.snapshot(account)["blocked"]:
                return
            await _m().asyncio.to_thread(_m()._sync_bound_account_credentials, account, 600, True)
            def sync_worker() -> None:
                """锁内同步原代次凭据，返回 None。"""
                with session.guard_lock:
                    if session.status == "running" and session.generation == generation:
                        _m().continue_manager.runner.sync_managed_credentials_to_worker(session.worker_id)
            if session.status != "running" or session.generation != generation:
                return
            await _m().asyncio.to_thread(sync_worker)
            if bridge["raw"] is not None:
                await _m().asyncio.to_thread(_m().continue_manager.send_input, session, generation, bridge["raw"], b"\x03")
                await _m().asyncio.sleep(1)
                await _m().asyncio.to_thread(_m().continue_manager.send_input, session, generation, bridge["raw"],
                    "检测到认证失败，cc2api 已刷新凭据。请重试刚才失败的请求；若仍失败请停止。\r".encode())
        except Exception as exc:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_text(json.dumps({"type": "error", "msg": _m()._redact_cc2api_error(exc)}))

    async def pump_container_to_ws() -> None:
        """跟随会话代次替换 PTY，等待时保持 WS。返回 None。"""
        nonlocal auth_tail, auth_refresh_task
        last_state = None
        try:
            while not closed.is_set():
                if _m().continue_manager.get(sid) is not session or session.status == "closed":
                    if session.quota.get("message"):
                        await websocket.send_text(json.dumps({"type": "error", "msg": session.quota["message"]}))
                    break
                if session.status == "running" and bridge["generation"] != session.generation:
                    await _m().asyncio.to_thread(close_bridge)
                    auth_tail = ""
                    if auth_refresh_task and not auth_refresh_task.done():
                        auth_refresh_task.cancel()
                    auth_refresh_task = None
                    await _m().asyncio.to_thread(open_bridge)
                event = {"type": "quota_state", "status": session.status,
                         "message": session.quota.get("message", ""),
                         "resume_at": session.quota.get("resume_at"), "generation": session.generation,
                         "run_window": session.run_window}
                signature = json.dumps(event)
                if signature != last_state:
                    await websocket.send_text(signature)
                    last_state = signature
                if session.status == "quota_wait":
                    await _m().asyncio.to_thread(close_bridge)
                    await _m().asyncio.sleep(0.2)
                    continue
                raw = bridge["raw"]
                if raw is None:
                    await _m().asyncio.sleep(0.2)
                    continue
                try:
                    data = await _m().asyncio.wait_for(loop.sock_recv(raw, 4096), timeout=1)
                except _m().asyncio.TimeoutError:
                    continue
                except (OSError, ValueError):
                    if session.status == "quota_wait":
                        continue
                    raise
                if not data:
                    # 额度暂停清理容器可能先于下一次轮询；只在同代次仍运行时结束 WS。
                    if session.status == "quota_wait" or bridge["generation"] != session.generation:
                        continue
                    break
                await websocket.send_bytes(data)
                auth_tail = (auth_tail + data.decode("utf-8", errors="ignore"))[-6000:]
                if (auth_refresh_task is None and "account_on_hold" not in auth_tail and "on hold" not in auth_tail.lower()
                        and any(marker in auth_tail for marker in ("Please run /login", "API Error: 401", "Invalid authentication credentials", "OAuth token has expired"))):
                    auth_refresh_task = _m().asyncio.create_task(recover_managed_oauth_once(session.generation))
        except Exception as exc:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_text(json.dumps({"type": "error", "msg": f"继续会话执行失败：{type(exc).__name__}"}))
        finally:
            closed.set()

    async def pump_ws_to_container() -> None:
        """后端同时拦截文本和二进制输入，等待期没有重放队列。返回 None。"""
        try:
            while not closed.is_set():
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                text = msg.get("text")
                if text:
                    try:
                        event = json.loads(text)
                    except ValueError:
                        event = {"type": "input", "data": text}
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "resize":
                        if bridge["exec_id"] and session.status == "running":
                            try:
                                if _m().cluster_continues and _m().cluster_continues.handles(bridge["exec_id"]):
                                    await _m().asyncio.to_thread(bridge["raw"].resize, int(event.get("rows") or 36), int(event.get("cols") or 120))
                                else:
                                    api.exec_resize(bridge["exec_id"], height=int(event.get("rows") or 36), width=int(event.get("cols") or 120))
                            except Exception:
                                pass
                        continue
                    if event.get("type") == "input":
                        data = str(event.get("data") or "").encode()
                if data and bridge["raw"] is not None:
                    sent = await _m().asyncio.to_thread(_m().continue_manager.send_input, session, bridge["generation"], bridge["raw"], data)
                    if not sent and session.run_window and not session.run_window["allowed"]:
                        await websocket.send_text(json.dumps({"type": "run_window", "run_window": session.run_window,
                            "message": _m()._window_message(session.run_window)}))
        except WebSocketDisconnect:
            pass
        except Exception:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_text(json.dumps({"type": "error", "msg": "续聊输入处理失败，请核对原会话与节点状态"}))
        finally:
            closed.set()

    output = _m().asyncio.create_task(pump_container_to_ws())
    incoming = _m().asyncio.create_task(pump_ws_to_container())
    try:
        await _m().asyncio.wait((output, incoming), return_when=_m().asyncio.FIRST_COMPLETED)
    finally:
        session.connected = False
        closed.set()
        for task in (output, incoming, auth_refresh_task):
            if task and not task.done():
                task.cancel()
        await _m().asyncio.gather(output, incoming, return_exceptions=True)
        await _m().asyncio.to_thread(close_bridge)
        await _m().asyncio.to_thread(_m().continue_manager.cleanup, sid)
        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.close()


def continue_run_cancel(sid: str):
    """关闭继续对话 session，并回写可能刷新的凭据。"""
    if _m().continue_manager:
        _m().continue_manager.cleanup(sid)
    return {"ok": True}


def _require_visible_run(rid: str) -> None:
    """
    确保 run 未被软删。

    :param rid: runs.id
    :return: None
    """
    conn = _m().get_db()
    try:
        row = conn.execute(
            "SELECT id FROM runs WHERE id=? AND deleted_at IS NULL",
            (rid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "run not found")
    finally:
        conn.close()


# ---------- SSE：推送 runs 列表 ----------
async def stream_runs():
    async def gen():
        last_payload = ""
        while True:
            rows = await _m().asyncio.to_thread(_m().list_runs, 100)
            payload = json.dumps(rows, default=str, ensure_ascii=False)
            if payload != last_payload:
                last_payload = payload
                yield {"event": "runs", "data": payload}
            await _m().asyncio.sleep(1)
    return EventSourceResponse(gen())


def _v3_websocket_authorized(websocket: WebSocket) -> bool:
    """同时验证服务来源、浏览器会话及短期路径票据。"""
    secret = os.environ.get("V3_INTERNAL_TOKEN", "")
    actual = websocket.headers.get("authorization", "").removeprefix("Bearer ")
    if len(secret) < 32 or not secrets.compare_digest(secret, actual):
        return False
    cookie = websocket.cookies.get(_m()._SESSION_COOKIE, "")
    if not _m()._verify_session_token(cookie):
        return False
    try:
        ticket = websocket.query_params.get("ticket", "")
        raw = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4)).decode()
        path, expires, digest, signature = raw.split("|")
        expected = hmac.new(_m()._SESSION_SECRET.encode(), f"{path}|{expires}|{digest}".encode(), hashlib.sha256).hexdigest()
        return (int(expires) >= _m().time.time() and int(expires) <= _m().time.time() + 120
            and path == websocket.url.path
            and digest == hashlib.sha256(cookie.encode()).hexdigest()
            and secrets.compare_digest(signature, expected))
    except (ValueError, UnicodeError):
        return False


def register_routes(app: FastAPI) -> None:
    """将本模块全部 FastAPI 路由按原声明顺序注册到共享 ``app`` 实例。

    :param app: 共享 FastAPI 应用实例。
    :return: None。
    """
    app.get("/api/topics")(list_topics)
    app.post("/api/topics")(create_topic)
    app.put("/api/topics/{topic_id}")(update_topic)
    app.delete("/api/topics/{topic_id}")(delete_topic)
    app.post("/api/tasks")(create_task)
    app.get("/api/tasks")(list_tasks)
    app.delete("/api/tasks/{tid}")(delete_task)
    app.post("/api/task-batches")(create_task_batch)
    app.get("/api/task-batches")(list_task_batches)
    app.delete("/api/task-batches/{batch_id}")(delete_task_batch)
    app.post("/api/task-batches/{batch_id}/stop")(pause_task_batch)
    app.post("/api/task-batches/{batch_id}/pause")(pause_task_batch)
    app.post("/api/task-batches/{batch_id}/resume")(resume_task_batch)
    app.post("/api/captures/run")(start_capture_run)
    app.post("/api/tasks/{tid}/run")(run_task)
    app.get("/api/summary")(runtime_summary)
    app.get("/api/runs")(list_runs)
    app.get("/api/runs/{rid}")(get_run)
    app.get("/api/runs/{rid}/transcript")(get_transcript)
    app.get("/api/runs/{rid}/files")(list_workspace)
    app.get("/api/runs/{rid}/file")(preview_run_file)
    app.get("/api/runs/{rid}/stats")(get_stats)
    app.get("/api/runs/{rid}/capture")(get_capture)
    app.post("/api/runs/{rid}/stop")(stop_run)
    app.delete("/api/runs/{rid}")(delete_run)
    app.post("/api/runs/{rid}/continue/start")(continue_run_start)
    app.websocket("/api/run-continue/ws/{sid}")(continue_run_ws)
    app.delete("/api/run-continue/{sid}")(continue_run_cancel)
    app.get("/api/runs-stream")(stream_runs)
